"""Trusted comparison test source, staged separately from the candidate in Docker."""

HARNESS = '''"""Compare the candidate's HTTP evaluate adapter with the immutable reference cases."""
import importlib
import json
import os
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


ROOT = Path(__file__).resolve().parents[1]
CANDIDATE = ROOT / "candidate"
ADAPTER = json.loads((ROOT / "adapter.json").read_text(encoding="utf-8"))
PREFIX = ADAPTER["api_prefix"]
CASES = json.loads(Path(__file__).with_name("expected.json").read_text(encoding="utf-8"))
PROBE = CASES[0]


def request(client, case):
    return client.post(PREFIX + "/evaluate",
                       json={"state": case["state"], "transition": case["transition"]})


def response_value(response):
    body = response.json()
    if response.status_code == 200:
        return body["state"]
    return body["error"]["code"]


@pytest.fixture(scope="session")
def adapter():
    with ExitStack() as stack:
        try:
            sys.path.insert(0, str(CANDIDATE))
            # Some projects open resources relative to their project directory.
            os.chdir(CANDIDATE)
            # The snapshot is read-only. Each run gets a fresh SQLite database.
            os.environ["SERVICE_STATE_DB"] = "/tmp/candidate-state.sqlite3"
            module = importlib.import_module(ADAPTER["module"])
            if not Path(module.__file__).resolve().is_relative_to(CANDIDATE):
                raise ImportError("Adapter module is outside the snapshot")
            app = module.app
            if not callable(app):
                raise TypeError("The adapter must expose an ASGI application")
        except (ImportError, AttributeError, TypeError, SyntaxError):
            yield None, "INCOMPATIBLE_ADAPTER: export an ASGI app from the selected module"
            return
        except Exception:
            yield None, "EXECUTION_ERROR: candidate module could not be initialized"
            return
        try:
            client = stack.enter_context(TestClient(app, raise_server_exceptions=False))
            state, events = endpoints(client)
            before = read(client) if state else None
            response = request(client, PROBE)
        except pytest.fail.Exception as failure:
            yield None, str(failure)
            return
        except Exception:
            yield None, "EXECUTION_ERROR: candidate app could not start or answer the probe"
            return
        if response.status_code >= 500:
            yield None, "EXECUTION_ERROR: candidate returned a server error during the probe"
            return
        try:
            valid = response.status_code == PROBE["status"] and response_value(response) == PROBE["expected"]
        except (ValueError, KeyError, TypeError):
            valid = False
        if not valid:
            yield None, "INCOMPATIBLE_ADAPTER: evaluate must return 404 UNKNOWN_TRANSITION for an unknown transition"
            return
        yield (client, before, resetter(client) if events else None), None


@contextmanager
def candidate_requests():
    # pytest.fail and pytest.skip use BaseException and retain their verdicts.
    try:
        yield
    except Exception:
        pytest.fail("EXECUTION_ERROR: candidate failed to answer", pytrace=False)


def test_adapter_contract(adapter):
    service, failure = adapter
    if failure:
        pytest.fail(failure, pytrace=False)
    client, before, _ = service
    if before is not None:
        with candidate_requests():
            check_preview(client, before)


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)


def endpoints(client):
    # A standalone fastapi-evaluate-v1 adapter need not expose a state store.
    # FastAPI still describes its routes when publishing /openapi.json is disabled.
    try:
        schema = getattr(client.app, "openapi", None)
        if callable(schema):
            document = schema()
        else:
            response = client.get("/openapi.json")
            document = response.json() if response.status_code == 200 else None
    except (ValueError, TypeError, AttributeError):
        return False, False
    paths = document.get("paths") if isinstance(document, dict) else None

    def exposes(method, route):
        operations = paths.get(PREFIX + route) if isinstance(paths, dict) else None
        return isinstance(operations, dict) and method in operations

    state = exposes("get", "/state")
    return state, state and exposes("post", "/events") and exposes("post", "/reset")


def saved(response, route):
    if response.status_code >= 500:
        pytest.fail(f"EXECUTION_ERROR: HTTP {response.status_code} on {route}", pytrace=False)
    try:
        body = response.json()
        if response.status_code == 200 and type(body["revision"]) is int and isinstance(body["state"], dict):
            canonical(body["state"])  # Reject non-finite numbers before comparing observations.
            return body["state"], body["revision"]
    except (ValueError, KeyError, TypeError):
        pass
    pytest.fail(f"INCOMPATIBLE_ADAPTER: expected state and revision on {route}", pytrace=False)


def read(client):
    return saved(client.get(PREFIX + "/state"), "/state")


def check_preview(client, before):
    after = read(client)
    if canonical(before) != canonical(after):
        pytest.fail(f"/evaluate changed /state: before {canonical(before)[:600]}; "
                    f"after {canonical(after)[:600]}", pytrace=False)


def compare(response, case, route):
    if response.status_code >= 500:
        pytest.fail(f"EXECUTION_ERROR: candidate returned a server error on {route}", pytrace=False)
    try:
        actual = canonical(response_value(response))
    except (ValueError, KeyError, TypeError):
        pytest.fail("INCOMPATIBLE_ADAPTER: expected a JSON state or error.code", pytrace=False)
    expected = canonical(case["expected"])
    if response.status_code != case["status"] or actual != expected:
        pytest.fail(f"{route} {case['transition']}: expected HTTP {case['status']} {expected[:600]}; "
                    f"received HTTP {response.status_code} {actual[:600]}", pytrace=False)


def event(client, step, revision):
    return client.post(PREFIX + "/events",
                       json={"transition": step["transition"], "expected_revision": revision})


def resetter(client):
    # After a broken reset we can still check /evaluate, but cannot replay paths.
    failed = False

    def reset():
        nonlocal failed
        if failed:
            pytest.skip("Не удалось подготовить состояние через /reset")
        failed = True
        current = saved(client.post(PREFIX + "/reset"), "/reset")
        if canonical(current[0]) != canonical(PROBE["state"]) or canonical(read(client)) != canonical(current):
            pytest.fail("RESET_MISMATCH: после /reset ожидалось начальное состояние с ревизией из ответа", pytrace=False)
        failed = False
        return current[1]

    return reset


def check_events(client, case, revision):
    for index in case["setup"]:
        # The setup event has a case of its own. Do not blame an untested
        # transition and its requirements for a failure in a preceding step.
        step = CASES[index]
        response = event(client, step, revision)
        revision += 1
        expected = canonical((step["expected"], revision))
        if response.status_code >= 500:
            pytest.fail("EXECUTION_ERROR: server error during /events setup", pytrace=False)
        if (response.status_code != 200 or canonical(saved(response, "/events")) != expected
                or canonical(read(client)) != expected):
            pytest.skip(f"Не удалось подготовить состояние через {step['scenario_id']}")
    response = event(client, case, revision)
    compare(response, case, "/events")
    success = case["status"] == 200
    expected = canonical((case["expected"] if success else case["state"], revision + int(success)))
    if success and canonical(saved(response, "/events")) != expected:
        pytest.fail(f"/events {case['transition']}: expected revision {revision + 1}", pytrace=False)
    actual = canonical(read(client))
    if actual != expected:
        pytest.fail(f"/state after /events {case['transition']}: expected {expected[:600]}; "
                    f"received {actual[:600]}", pytrace=False)


@pytest.mark.parametrize("case", CASES[1:], ids=[case["key"] for case in CASES[1:]])
def test_transition(case, adapter):
    service, failure = adapter
    if failure:
        pytest.skip("Adapter probe did not complete")
    client, initial, reset = service
    with candidate_requests():
        before = read(client) if initial is not None else None
        response = request(client, case)
        compare(response, case, "/evaluate")
        if before is not None:
            check_preview(client, before)
        if reset and "setup" in case:
            check_events(client, case, reset())
'''
