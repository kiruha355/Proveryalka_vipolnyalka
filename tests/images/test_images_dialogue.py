"""The source attachment and provenance routes are supplied by develop (f78ffa5)."""
import copy
import io
import json
import os
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest
from agents import Agent
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from image_helpers import analyze, upload
from proveryalka.agent import dialogue, verification
from proveryalka.agent.clarification import DialogueDraft, QuestionDraft, build_state
from proveryalka.api.app import create_app
from proveryalka.checker import TLCChecker
from proveryalka.config import Settings
from proveryalka.contracts import Source
from proveryalka.images.dto import ImageDraft, VisualRequirement
from proveryalka.images.evidence import validate_observations
from proveryalka.images.storage import ImageStore, image_projection
from test_analyst_http import APIChecker, CASE, NarrativeModel, TEXT, post, question, session, wait_explanation
from test_check_api import wait_run


PROPOSAL = "Уточнить, можно ли исполнить заявку после отмены."
UNCERTAINTY = "Не читается подпись на стрелке из согласования."
ANSWER = "Стрелка ведёт к исполнению."
CROP = {"x": 32, "y": 8, "width": 112, "height": 64}


def model_draft(source_id, previous=None, **changes):
    analysis = copy.deepcopy(CASE["draft"])
    for index, fact in enumerate(analysis["requirements"]):
        fact["source_id"] = source_id
        fact["previous_id"] = previous["analysis"]["requirements"][index]["id"] if previous else None
    return DialogueDraft(analysis=analysis, **{"questions": [], "resolutions": [], "corrections": [], **changes})


class DiagramProvider:
    def name(self):
        return "codex"

    async def analyze(self, png):
        with Image.open(io.BytesIO(png)) as image:
            assert image.size == (CROP["width"], CROP["height"])
            assert image.getpixel((0, 0)) == (255, 255, 255)
            assert image.getpixel((48, 16)) == (0, 0, 0)
        visible = [VisualRequirement(text=item["quote"], origin="visible") for item in CASE["draft"]["requirements"]]
        repeated = visible[-1].text
        return ImageDraft(description=repeated,
                          requirements=[VisualRequirement(text=repeated, origin="proposal"), *visible,
                                        VisualRequirement(text=PROPOSAL, origin="proposal")],
                          uncertainties=[UNCERTAINTY])


def diagram_bytes():
    canvas = Image.new("RGB", (160, 80), "white")
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((36, 12, 64, 36), outline="black")
    draw.rectangle((96, 12, 140, 36), outline="black")
    draw.line((64, 24, 96, 24), fill="black")
    draw.line((88, 18, 96, 24, 88, 30), fill="black")
    stream = io.BytesIO()
    canvas.save(stream, "PNG")
    return stream.getvalue()


@asynccontextmanager
async def local_client():
    yield None


def test_ambiguous_image_cannot_create_model_without_clarification():
    visible = [item["quote"] for item in CASE["draft"]["requirements"]]
    source = Source(id="src_image", session_id="session", text="\n".join(visible))
    observations = {source.id: {"visible": visible, "proposals": [], "uncertainties": [UNCERTAINTY]}}
    with pytest.raises(ValueError, match="уточняющий вопрос"):
        validate_observations(model_draft(source.id), [source], observations, source.id)
    with pytest.raises(ValueError, match="Факт или элемент"):
        invalid = model_draft(source.id, questions=[question("Куда ведёт стрелка?")])
        invalid.analysis.events[0].quote = UNCERTAINTY
        validate_observations(invalid, [source], observations, source.id)


def test_existing_question_does_not_resolve_new_image_ambiguity():
    plain = Source(id="existing", session_id="session", text=TEXT)
    previous = build_state([plain], model_draft(plain.id, questions=[question("Какой часовой пояс?")]), None, None, 5)
    visible = [item["quote"] for item in CASE["draft"]["requirements"]]
    text, ranges = image_projection({
        "description": "Схема", "requirements": [{"origin": "visible", "text": item} for item in visible],
        "uncertainties": [UNCERTAINTY],
    })
    image = Source(id="image", session_id="session", text=text)
    text_turn = Source(id="text-with-image", session_id="session", text="Прилагаю схему.")
    sources = [plain, image, text_turn]
    observations = {image.id: {"visible": visible, "proposals": [], "uncertainties": [UNCERTAINTY]}}
    unrelated = model_draft(image.id, previous.model_dump(), questions=[question("Какая дата?")])
    with pytest.raises(ValueError, match="новый уточняющий вопрос"):
        validate_observations(unrelated, sources, observations, image.id)

    attached = model_draft(image.id, previous.model_dump(),
                           questions=[{**question("Куда ведёт стрелка?"), "reason": UNCERTAINTY}])
    scoped = validate_observations(attached, sources, observations, image.id)
    assert scoped == image.id
    state = build_state(sources, attached, previous, None, 5, {image.id: ranges}, scoped)
    old, new = state.pending_questions
    answer = Source(id="other-answer", session_id="session", text="Москва.")
    turn = model_draft(image.id, state.model_dump(), resolutions=[{
        "question_id": old.id, "decision": "answered", "quote": answer.text,
    }])
    updated = build_state([*sources, answer], turn, state, old.id, 5, {image.id: ranges})
    assert updated.status == "needs_clarification"
    assert [question.id for question in updated.pending_questions] == [new.id]


def test_retained_requirement_moves_inherited_image_citation_to_visible_evidence():
    visible = [item["quote"] for item in CASE["draft"]["requirements"]]
    text, ranges = image_projection({
        "description": visible[0], "requirements": [{"origin": "visible", "text": item} for item in visible],
        "uncertainties": [],
    })
    image = Source(id="image", session_id="session", text=text)
    previous = build_state([image], model_draft(image.id), None, None, 5)
    old_ref = previous.analysis.requirements[0].source_refs[0]
    assert old_ref.start < ranges[0][0]
    answer = Source(id="text", session_id="session", text=TEXT)
    turn = model_draft(answer.id, previous.model_dump())
    updated = build_state([image, answer], turn, previous, None, 5, {image.id: ranges})
    refs = updated.analysis.requirements[0].source_refs
    assert [item.start for item in refs if item.source_id == image.id] == [ranges[0][0]]
    assert any(item.source_id == answer.id for item in refs)
    assert previous.analysis.requirements[0].source_refs[0] == old_ref


@pytest.mark.skipif(not hasattr(ImageStore, "attach"), reason="Source attachment and provenance require develop f78ffa5")
@pytest.mark.parametrize("started", [False, True], ids=["new-chat", "existing-chat"])
def test_crop_provenance_survives_dialogue_model_check_and_reload(tmp_path, monkeypatch, started):
    settings = replace(Settings.from_env(), database_path=tmp_path / "db", artifacts_path=tmp_path / "artifacts", check_cache_path=None)
    narrator = NarrativeModel()
    run_tlc = os.getenv("PROVERYALKA_REQUIRE_TLC") == "1"
    checker = TLCChecker(settings) if run_tlc else APIChecker()
    inputs = []

    async def analyst_output(agent, *, input, **kwargs):
        payload = json.loads(input)
        inputs.append(payload)
        observations = payload.get("image_observations", {})
        previous = payload["previous"]
        if not observations:
            candidate = model_draft(payload["sources"][0]["id"])
        else:
            source_id = next(iter(observations))
            assert observations[source_id]["image_ref"]["region"] == CROP
            assert observations[source_id]["uncertainties"] == [UNCERTAINTY]
            assert observations[source_id]["proposals"] == [CASE["draft"]["requirements"][-1]["quote"], PROPOSAL]
            if payload.get("turn_kind") == "attachment":
                assert payload["new_image_source_id"] == source_id
                candidate = model_draft(source_id, previous, questions=[
                    {**question("Куда ведёт стрелка из согласования?"), "reason": UNCERTAINTY},
                ])
                if payload["validation_feedback"] is None:
                    candidate.analysis.requirements[-1].quote = PROPOSAL
                else:
                    assert "допустимы только фрагменты visible" in payload["validation_feedback"]["error"]
            else:
                assert "new_image_source_id" not in payload
                if started:
                    assert payload["attached_source_id"] == source_id
                candidate = model_draft(source_id, previous, resolutions=[{
                    "question_id": payload["answer_to_question_id"], "decision": "answered", "quote": ANSWER,
                }])
                if started:
                    if payload["validation_feedback"] is None:
                        old = previous["questions"][0]
                        candidate.questions.append(QuestionDraft(**{
                            key: old[key] for key in ("text", "reason", "kind", "assumption")
                        }))
                    else:
                        assert "Вопрос уже был задан" in payload["validation_feedback"]["error"]
        return SimpleNamespace(final_output=candidate)

    monkeypatch.setattr(dialogue, "create_client", local_client)
    monkeypatch.setattr(dialogue, "create_agent", lambda client: Agent(name="local analyst"))
    monkeypatch.setattr(dialogue, "run_agent", analyst_output)
    monkeypatch.setattr(verification, "create_client", local_client)
    monkeypatch.setattr(verification, "create_agent", lambda client: Agent(name="local explainer", model=narrator))
    app_options = dict(checker=checker, image_provider=DiagramProvider(), codegen_sandbox=object())

    with TestClient(create_app(settings, **app_options)) as client:
        client.sid = session(client)
        other = session(client, "other-session")
        root = f"/api/sessions/{client.sid}"
        messages = f"{root}/messages"
        if started:
            first = post(client, messages, {"text": TEXT}, "initial").json()
            assert wait_run(client, first["run_id"])["state"] == "completed"
            old_model = client.get(f"{root}/dialogue").json()["model"]
            old_version_url = f"/api/models/{old_model['model_id']}/versions/1"
            old_version = client.get(old_version_url).json()

        image = upload(client, diagram_bytes(), filename="diagram.png").json()
        analysis = analyze(client, image["id"], {"region": CROP}).json()
        analyses = f"{root}/images/{image['id']}/analyses"
        attach = f"{analyses}/{analysis['id']}/source"
        response = client.post(attach)
        assert response.status_code == 201, response.text
        source = response.json()
        assert client.post(attach).json() == source
        assert client.post(attach.replace(client.sid, other)).status_code == 404
        assert "Image observation" not in source["text"]
        assert "[uncertainty]" not in source["text"]
        assert "[proposal]" not in source["text"]
        assert "[visible]" not in source["text"]
        assert UNCERTAINTY in source["text"] and PROPOSAL in source["text"]

        base = {"base_version_id": old_model["version_id"]} if started else {}
        attach_body = {"source_id": source["id"], **base}
        response = post(client, messages, attach_body, "image-turn")
        assert response.status_code == 202, response.text
        run_id = response.json()["run_id"]
        assert wait_run(client, run_id)["state"] == "completed"
        assert post(client, messages, attach_body, "image-turn").json()["run_id"] == run_id
        duplicate = post(client, messages, {"source_id": source["id"]}, "duplicate-turn")
        assert duplicate.json()["error"]["code"] == "SOURCE_ALREADY_ANALYZED"
        pending = client.get(f"{root}/dialogue").json()
        assert pending["status"] == "needs_clarification"
        assert pending["entries"][-2]["source_id"] == source["id"]
        assert pending["entries"][-2]["status"] == "processed"
        assert "Куда ведёт стрелка" in pending["questions"][0]["text"]
        assert len(inputs) == (3 if started else 2)

        evidence_body = {"source_id": source["id"], **base} if started else {}
        answer = post(client, messages, {"text": ANSWER, "question_id": pending["open_question_ids"][0], **evidence_body}, "answer").json()
        assert wait_run(client, answer["run_id"])["state"] == "completed"
        saved = client.get(f"{root}/dialogue").json()
        assert saved["status"] == "ready" and saved["open_question_ids"] == []
        model = saved["model"]
        assert model["number"] == (2 if started else 1)
        version_url = f"/api/models/{model['model_id']}/versions/{model['number']}"
        version = client.get(version_url).json()
        if started:
            assert client.get(old_version_url).json() == old_version
        property_ = version["spec"]["properties"][0]
        rule = next(item for item in version["spec"]["requirements"] if item["id"] in property_["requirement_ids"])
        ref = next(item for item in rule["source_refs"] if item["source_id"] == source["id"])
        assert source["text"][ref["start"]:ref["end"]] == ref["quote"]
        repeated = CASE["draft"]["requirements"][-1]["quote"]
        repeated_rule = next(item for item in version["spec"]["requirements"]
                             if any(ref["quote"] == repeated for ref in item["source_refs"]))
        repeated_ref = next(ref for ref in repeated_rule["source_refs"] if ref["source_id"] == source["id"])
        assert repeated_ref["start"] == source["text"].index(f"На изображении: {repeated}") + len("На изображении: ")
        provenance_url = f"{root}/sources/{ref['source_id']}/provenance?start={ref['start']}&end={ref['end']}"
        provenance = client.get(provenance_url).json()
        assert (provenance["kind"], provenance["image_source_id"], provenance["analysis_id"], provenance["region"]) == (
            "image", image["id"], analysis["id"], CROP,
        )

        check = post(client, f"{version_url}/checks", {"explain": True}, "check").json()
        assert wait_run(client, check["run_id"])["state"] == "completed"
        assert wait_explanation(client, check["run_id"])["state"] == "ready"
        checked = client.get(f"/api/checks/{check['run_id']}").json()
        assert checked["results"][0]["mode"] == ("engine" if run_tlc else "test")
        assert checked["results"][0]["status"] == "PROPERTY_VIOLATED"
        assert rule["id"] in checked["results"][0]["related_requirements"]
        assert checked["explanation"]["narrative"]["properties"][0]["property_id"] == property_["id"]

    with TestClient(create_app(settings, **app_options)) as client:
        assert client.get(f"{root}/dialogue").json() == saved
        assert client.get(version_url).json() == version
        assert client.get(analyses).json()[0]["result"] == analysis
        assert client.get(provenance_url).json() == provenance
        assert client.get(provenance_url.replace(root, f"/api/sessions/{other}")).status_code == 404
        assert client.get(provenance["url"]).content.startswith(b"\x89PNG")


def test_new_chat_accepts_image_source_and_user_text_together(tmp_path, monkeypatch):
    settings = replace(Settings.from_env(), database_path=tmp_path / "db", artifacts_path=tmp_path / "artifacts", check_cache_path=None)
    seen = []

    async def analyst_output(agent, *, input, **kwargs):
        payload = json.loads(input)
        seen.append(payload)
        source_id = next(iter(payload["image_observations"]))
        return SimpleNamespace(final_output=model_draft(source_id, questions=[
            {**question("Куда ведёт стрелка из согласования?"), "reason": UNCERTAINTY},
        ]))

    monkeypatch.setattr(dialogue, "create_client", local_client)
    monkeypatch.setattr(dialogue, "create_agent", lambda client: Agent(name="local analyst"))
    monkeypatch.setattr(dialogue, "run_agent", analyst_output)
    app_options = dict(checker=APIChecker(), image_provider=DiagramProvider(), codegen_sandbox=object())

    with TestClient(create_app(settings, **app_options)) as client:
        client.sid = session(client)
        root = f"/api/sessions/{client.sid}"
        image = upload(client, diagram_bytes(), filename="diagram.png").json()
        analysis = analyze(client, image["id"], {"region": CROP}).json()
        source = client.post(f"{root}/images/{image['id']}/analyses/{analysis['id']}/source").json()

        user_note = "Это схема согласования заявки, проверь отмену."
        response = post(client, f"{root}/messages", {"source_id": source["id"], "text": user_note}, "image-with-text")
        assert response.status_code == 202, response.text
        assert wait_run(client, response.json()["run_id"])["state"] == "completed"

        state = client.get(f"{root}/dialogue").json()
        assert state["entries"][0]["kind"] == "user"
        assert state["entries"][0]["text"] == user_note
        assert state["entries"][0]["attachment_source_id"] == source["id"]
        assert seen[0]["attached_source_id"] == next(item["id"] for item in seen[0]["sources"] if item["text"] == source["text"])
        assert seen[0]["new_image_source_id"] == seen[0]["attached_source_id"]
        assert any(item["text"] == user_note for item in seen[0]["sources"])
