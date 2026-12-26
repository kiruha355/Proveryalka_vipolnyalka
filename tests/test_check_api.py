import asyncio
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from proveryalka.agent.verification import verification_context
from proveryalka.api.app import create_app
from proveryalka.behavior import BehavioralModel
from proveryalka.config import Settings
from proveryalka.storage.session import StoredSession
from proveryalka.storage.sqlite import SQLiteStore
from proveryalka.verification import check_behavior
from proveryalka.verification.checker import incomplete_report
from test_versions import setup_model


class FakeChecker:
    def __init__(self, status="TIMEOUT"):
        self.calls = []
        self.status = status

    async def run(self, request, run_id=None):
        self.calls.append(request)
        await asyncio.sleep(0.03)
        report = incomplete_report(request, self.status, "Controlled failure", True)
        return SimpleNamespace(report=report, directory=None)

    def cancel(self, run_id):
        return False


def wait_run(client, run_id):
    for _ in range(500):
        response = client.get(f"/api/runs/{run_id}")
        if response.json()["state"] in ("completed", "failed", "cancelled"):
            return response.json()
        time.sleep(0.01)
    pytest.fail("Run did not finish")


@pytest.fixture
def prepared(tmp_path):
    settings = Settings(database_path=tmp_path/"db", artifacts_path=tmp_path/"artifacts", check_cache_path=None)
    store = SQLiteStore(settings.database_path)
    store.initialize()
    session, model, spec = setup_model(store)
    version = store.create_version(model["id"], {"spec": spec}, "v")
    return settings, store, model, version


def test_stored_check_order_and_cancellation_survive_a_missing_chat_entry(prepared):
    _, store, model, version = prepared
    spec = BehavioralModel.model_validate(version["spec"])
    session = StoredSession(store, version["session_id"])
    older, newer, stopped = [store.create_check(model["id"], 1, {}, name)["run_id"]
                             for name in ("older", "newer", "stopped")]
    for key in (newer, older, stopped):
        store.claim_run(key)
        if key == stopped:
            store.request_cancel(key)
        report = asyncio.run(check_behavior(spec, version_id=version["id"]))
        store.finish_check(key, report)
    cancelled = store.get_check(stopped)
    assert cancelled["run"]["state"] == "cancelled" and cancelled["results"]
    context = asyncio.run(verification_context(session, spec, version["id"]))
    assert context["check_id"] == newer
    assert context["completed_check_count"] == 2
    assert not context["previous_results"]


def test_async_checks_preserve_version_limits_and_status(prepared):
    settings, store, model, version = prepared
    checker = FakeChecker("TIMEOUT")
    with TestClient(create_app(settings, checker=checker)) as client:
        url = f'/api/models/{model["id"]}/versions/1/checks'
        headers = {"Idempotency-Key": "check"}
        response = client.post(url, json={"limits": {"timeout_seconds": 5.0}}, headers=headers)
        assert response.status_code == 202, response.text
        run_id = response.json()["run_id"]
        assert client.get("/health").status_code == 200
        assert client.post(url, json={"limits": {"timeout_seconds": 5.0}}, headers=headers).json() == response.json()
        assert client.post(url, json={}, headers=headers).status_code == 409
        assert wait_run(client, run_id)["state"] == "completed"
        result = client.get(f"/api/checks/{run_id}").json()
        assert result["run"]["version_id"] == version["id"]
        assert all(x["status"] == "TIMEOUT" and not x["conclusive"] for x in result["results"])
        assert checker.calls[0].limits.timeout_seconds == 5.0
        assert len(checker.calls) == 1
    assert store.get_check(run_id) == result


def test_invalid_properties_and_missing_versions(prepared):
    settings, _, model, _ = prepared
    with TestClient(create_app(settings, checker=FakeChecker())) as client:
        for ids in [["missing"], ["x", "x"], []]:
            assert client.post(f'/api/models/{model["id"]}/versions/1/checks', json={"property_ids": ids}, headers={"Idempotency-Key":"c"}).status_code == 422
        assert client.post('/api/models/missing/versions/1/checks',json={},headers={"Idempotency-Key":"c"}).status_code == 404
        assert client.get('/api/checks/missing').status_code == 404


def test_parallel_versions_never_mix(prepared):
    settings, store, model, first = prepared
    second = store.create_version(model["id"], {"spec": {**first["spec"], "name": "Second"}}, "second")
    with TestClient(create_app(settings, checker=FakeChecker())) as client:
        ids = [client.post(f'/api/models/{model["id"]}/versions/{n}/checks',json={},headers={"Idempotency-Key":"same"}).json()["run_id"] for n in (1,2)]
        for run_id, version in zip(ids, [first,second]):
            wait_run(client, run_id)
            result = client.get(f'/api/checks/{run_id}').json()
            assert all(x["version_id"] == version["id"] and x["spec_hash"] == version["spec_hash"] for x in result["results"])


def test_restart_marks_unfinished_work_failed(prepared):
    settings, store, model, _ = prepared
    run = store.create_check(model["id"],1,{},"interrupted")
    with TestClient(create_app(settings,checker=FakeChecker())) as client:
        assert client.get(f'/api/runs/{run["run_id"]}').json()["state"] == "failed"
        assert client.get(f'/api/checks/{run["run_id"]}').json()["results"] == []


def test_list_version_checks_chronological_and_404(prepared):
    settings, store, model, first = prepared
    second = store.create_version(model["id"], {"spec": {**first["spec"], "name": "Second"}}, "second")
    with TestClient(create_app(settings, checker=FakeChecker())) as client:
        assert client.get(f'/api/models/{model["id"]}/versions/1/checks').json() == []
        assert client.get(f'/api/models/{model["id"]}/versions/99/checks').status_code == 404
        assert client.get('/api/models/missing/versions/1/checks').status_code == 404

        first_run = client.post(
            f'/api/models/{model["id"]}/versions/1/checks', json={}, headers={"Idempotency-Key": "c1"},
        ).json()["run_id"]
        second_run = client.post(
            f'/api/models/{model["id"]}/versions/1/checks', json={}, headers={"Idempotency-Key": "c2"},
        ).json()["run_id"]
        other_run = client.post(
            f'/api/models/{model["id"]}/versions/2/checks', json={}, headers={"Idempotency-Key": "c3"},
        ).json()["run_id"]
        for run_id in (first_run, second_run, other_run):
            wait_run(client, run_id)

        v1_checks = client.get(f'/api/models/{model["id"]}/versions/1/checks')
        assert v1_checks.status_code == 200
        assert [item["run_id"] for item in v1_checks.json()] == [first_run, second_run]
        assert all(item["version_id"] == first["id"] and item["state"] == "completed" for item in v1_checks.json())

        v2_checks = client.get(f'/api/models/{model["id"]}/versions/2/checks')
        assert v2_checks.status_code == 200
        assert [item["run_id"] for item in v2_checks.json()] == [other_run]
        assert v2_checks.json()[0]["version_id"] == second["id"]
