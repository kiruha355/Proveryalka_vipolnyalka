import asyncio

import pytest
from fastapi.testclient import TestClient
from test_analyst_http import Script
from test_check_api import wait_run
from test_clarification import draft as dialogue_draft
from test_repositories import REMOTE, GitFixture
from test_versions import setup_model

from proveryalka.agent import dialogue
from proveryalka.agent.analysis import ExtractionDraft
from proveryalka.agent.clarification import DialogueDraft, build_state
from proveryalka.agent.review import Finding, ReviewDraft
from proveryalka.api import reviews
from proveryalka.api.app import create_app
from proveryalka.behavior import BehavioralModel
from proveryalka.config import Settings
from proveryalka.contracts import Source
from proveryalka.storage.session import StoredSession


def test_review_quotes_only_file_content_and_keeps_user_selection(tmp_path):
    repo = GitFixture(tmp_path / "git")
    repo.write("app.py", "class TrafficLight:\n    def pause(self): pass\n")
    repo.write("README", "Traffic light simulator\n")
    repo.commit()
    app = create_app(Settings(database_path=tmp_path / "db"), codegen_sandbox=object())
    service = app.state.repositories
    service.transport = repo
    with TestClient(app):
        backend = app.state.backend
        store = backend.store
        session, model, spec = setup_model(store)
        version = store.create_version(model["id"], {"spec": spec}, "version")
        sid = session["id"]
        snapshot = service.import_snapshot(sid, {"remote_url": REMOTE}, "snapshot")["id"]
        selected = service.plan(sid, snapshot, "README")["selection"]
        service.materialize(sid, snapshot, selected, "retry")
        query = "Только app.py. Когда разрешён def pause(self)?"
        request = (sid, snapshot, version["id"], query, "retry")
        context = service.review_context(*request)
        assert service.review_context(*request) == context
        assert service.repositories.latest_context(sid, snapshot)["query"] == "README"
        source = Source.model_validate(context["source"])
        reviewer = reviews.VersionReviews(store, service, backend)

        def locate(quote):
            finding = Finding(kind="impact", text="Добавить паузу", element_id=None, source_id=source.id, quote=quote)
            return asyncio.run(reviewer.finding(sid, finding, "impact", BehavioralModel.model_validate(spec), {source.id: source}))

        assert source.text.count("def pause(self)") == 2  # scope header and file body
        assert locate("\nclass TrafficLight:")["location"]["start_line"] == 1
        location = locate("def pause(self)")["location"]
        assert location["path"] == "app.py" and location["start_line"] == location["end_line"] == 2
        with pytest.raises(ValueError, match="Requested analysis scope"):
            locate("Requested analysis scope")
        ranges = asyncio.run(StoredSession(store, sid).repository_ranges([source]))
        turn = dialogue_draft([{"source_id": source.id, "text": "Метод паузы", "quote": "def pause(self)"}])
        state = build_state([source], turn, None, None, 5, repository_ranges=ranges)
        ref = state.analysis.requirements[0].source_refs[0]
        assert service.locate_reference(sid, source.id, ref.start, ref.end) == location


def test_reviewed_repository_feature_continues_the_selected_version(tmp_path, monkeypatch):
    repo = GitFixture(tmp_path / "git")
    repo.write("app/routes.py", "from app.booking import reserve_slot\n\nreserve_slot('morning')\n")
    repo.write("app/booking.py", "def reserve_slot(slot):\n    return slot\n")
    repo.write("README.md", "A slot can be reserved once.\n")
    repo.commit()

    async def review(payload):
        if payload["mode"] == "review":
            source = payload["model"]["sources"][0]
            requirement = payload["model"]["requirements"][0]
            return ReviewDraft(summary="Review", findings=[Finding(
                kind="domain", text="Check which initial state is intended", element_id=requirement["id"],
                source_id=source["id"], quote=requirement["source_refs"][0]["quote"],
            )])
        source = payload["repository_sources"][0]
        if "validation_feedback" not in payload:
            return ReviewDraft(summary="Выдуманная цитата", findings=[Finding(
                kind="impact", text="Change", element_id=None, source_id=source["id"], quote="def something_else_entirely(value):")])
        assert "something_else_entirely" in payload["validation_feedback"]
        return ReviewDraft(summary="Preserve current booking rules", findings=[Finding(
            kind="impact", text="Add rescheduling next to the existing reservation function", element_id=None,
            source_id=source["id"], quote="def  reserve_slot(slot):",
        )])

    def revised(sources, previous):
        analysis = previous.analysis.model_dump(include=set(ExtractionDraft.model_fields))
        analysis["requirements"] = [
            {"text": rule.text, "previous_id": rule.id, "source_id": rule.source_refs[0].source_id, "quote": rule.source_refs[0].quote}
            for rule in previous.analysis.requirements
        ] + [{"text": sources[-1].text, "quote": sources[-1].text, "source_id": sources[-1].id, "previous_id": None}]
        return DialogueDraft(analysis=analysis, questions=[], resolutions=[], corrections=[])

    script = Script([revised])
    monkeypatch.setattr(dialogue, "generate_state", script)
    monkeypatch.setattr(reviews, "review_model", review)
    app = create_app(Settings(database_path=tmp_path / "db", artifacts_path=tmp_path / "artifacts"), codegen_sandbox=object())
    app.state.repositories.transport = repo
    with TestClient(app) as client:
        store = app.state.backend.store
        session, model, spec = setup_model(store)
        first = store.create_version(model["id"], {"spec": spec}, "v1")
        spec["name"] = "Версия из графа"
        spec["transitions"][0]["guard"]["value"] = False
        edited = store.create_version(model["id"], {"spec": spec}, "v2")
        spec["name"] = "Другая ветвь"
        spec["transitions"][0]["guard"]["value"] = True
        latest = store.create_version(model["id"], {"spec": spec}, "v3")
        base = f"/api/sessions/{session['id']}"

        def post(path, body, key):
            response = client.post(path, json=body, headers={"Idempotency-Key": key})
            assert response.is_success, response.text
            return response.json()

        snapshot = post(base + "/repositories", {"remote_url": REMOTE}, "snapshot")
        plan = post(base + f"/repositories/{snapshot['id']}/selection", {"query": "reserve slot"}, "plan")
        paths = {item["path"] for item in plan["selection"]["files"]}
        assert {"app/routes.py", "app/booking.py"} <= paths
        context = post(base + f"/repositories/{snapshot['id']}/context", plan["selection"], "context")
        assert 'Requested analysis scope: "reserve slot"' in context["source"]["text"]
        endpoint = base + f"/versions/{edited['id']}/reviews"
        semantic = post(endpoint, {}, "review")
        assert semantic["findings"][0]["element_id"] == first["spec"]["requirements"][0]["id"]
        impact = post(endpoint, {"snapshot_id": snapshot["id"], "feature": "Allow rescheduling a reservation."}, "impact")
        assert impact["findings"][0]["location"]["path"] == "app/booking.py"
        assert impact["findings"][0]["source_ref"]["quote"] == "def reserve_slot(slot):" and impact["model_calls"] == 2
        assert [v["id"] for v in store.list_versions(model["id"])] == [first["id"], edited["id"], latest["id"]]
        run = post(endpoint + f"/{impact['id']}/apply", None, "approve-impact")
        result = wait_run(client, run["run_id"])
        assert result["state"] == "completed", result
        child = store.session_version(session["id"], result["version_id"])
        assert child["parent_id"] == edited["id"]
        assert child["spec"]["transitions"] == edited["spec"]["transitions"]
        assert child["spec"]["properties"] == edited["spec"]["properties"]
        assert child["spec"]["name"] == edited["spec"]["name"]
        assert script.payloads[0]["impact_review"]["id"] == impact["id"]
        assert script.payloads[0]["attached_source_id"] == impact["source_id"]
        assert client.get(base + "/dialogue").json()["model"]["version_id"] == child["id"]
        assert client.get(endpoint).json()[0]["id"] == impact["id"]
        assert client.delete(base).status_code == 204
        assert client.get(base).status_code == 404
        with store.transaction() as db:
            tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            left = {name: db.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0] for name in tables}
        assert {name: count for name, count in left.items() if count} == {}
