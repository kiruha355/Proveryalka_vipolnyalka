"""Короткий обмен с LLM: метки вместо идентификаторов и только изменения вместо полного разбора."""
import asyncio
import copy
import json

import pytest
from agents import ModelSettings

from proveryalka.agent import dialogue, llm_config
from proveryalka.agent.clarification import DialogueDraft, build_state
from proveryalka.agent.errors import OutputSchema
from proveryalka.agent.protocol import Labels, complete_assumptions, merge
from proveryalka.codegen import application
from proveryalka.contracts import Source
from test_agent_completion import order_case, scripted_analyst


CHANGE = "Исполнить можно только неотменённую заявку."


@pytest.fixture
def turn():
    case = order_case()
    source = Source.model_validate(case["source"])
    previous = build_state([source], DialogueDraft(analysis=case["draft"], questions=[], resolutions=[], corrections=[]), None, None, 5)
    return case["draft"], previous, [source, Source(id="answer_1", session_id=source.session_id, text=CHANGE)]


def changes(**values):
    analysis = {"subject": None, "requirements": [], "entities": [], "participants": [], "variables": [], "initial_state": [],
                "events": [], "properties": [], "assumptions": [], "contradictions": []}
    rest = {key: values.pop(key) for key in ("corrections", "resolutions", "removed") if key in values}
    return DialogueDraft.model_validate({"analysis": {**analysis, **values}, "questions": [], "resolutions": [], "corrections": [], **rest})


def stricter(draft, *links):
    event = copy.deepcopy(next(item for item in draft["events"] if item["id"] == "Execute"))
    event["guard"] = {"kind": "binary", "op": "and", "left": event["guard"],
                      "right": {"kind": "unary", "op": "not", "operand": {"kind": "variable", "name": "cancelled"}}}
    return {**event, "requirement_ids": list(links), "quote": CHANGE}


def requirement(**values):
    return {"id": None, "text": CHANGE, "quote": CHANGE, "source_id": "S2", "previous_id": None, **values}


def apply(previous, sources, draft):
    return build_state(sources, merge(Labels(sources, previous).decode(draft), previous), previous, None, 5)


def test_request_has_no_long_identifiers(turn):
    _, previous, sources = turn
    labels = Labels(sources, previous)
    text = json.dumps(labels.encode({"sources": [item.model_dump() for item in sources],
                                     "previous": previous.model_dump(include={"analysis": {"requirements", "events"}})}), ensure_ascii=False)
    assert "req_" not in text and "answer_1" not in text
    assert labels.encode_text(f"ошибка в {previous.analysis.requirements[3].id}") == "ошибка в R4"


def test_only_changes_are_returned_and_the_rest_is_kept(turn):
    draft, previous, sources = turn
    state = apply(previous, sources, changes(requirements=[requirement(id="R6")], events=[stricter(draft, "R4", "R6")]))
    assert state.status == "ready"
    assert state.analysis.requirements[:5] == previous.analysis.requirements
    assert state.analysis.variables == previous.analysis.variables and state.analysis.properties == previous.analysis.properties
    assert state.analysis.behavior.transitions[:2] == previous.analysis.behavior.transitions[:2]
    assert state.analysis.behavior.transitions[2] != previous.analysis.behavior.transitions[2]


def test_unnumbered_requirement_gets_the_next_number(turn):
    draft, previous, sources = turn
    state = apply(previous, sources, changes(requirements=[requirement()], events=[stricter(draft, "R6")]))
    assert state.analysis.events[2].requirement_ids == [state.analysis.requirements[5].id]


def test_elements_of_a_cancelled_requirement_follow_the_new_message(turn):
    draft, previous, sources = turn
    correction = {"requirement_id": "R4", "reason": "Новое условие", "quote": CHANGE}
    state = apply(previous, sources, changes(requirements=[requirement(id="R6")], events=[stricter(draft, "R4")], corrections=[correction]))
    new = next(item for item in state.analysis.requirements if item.text == CHANGE)
    assert state.analysis.events[2].requirement_ids == [new.id] and len(state.analysis.requirements) == 5


def test_requirement_split_in_two_keeps_both_parts(turn):
    draft, previous, sources = turn
    correction = {"requirement_id": "R4", "reason": "Новое условие", "quote": CHANGE}
    parts = [requirement(previous_id="R4"), requirement(previous_id="R4", text="Отменённую заявку исполнить нельзя.")]
    state = apply(previous, sources, changes(requirements=parts, events=[stricter(draft, "R4")], corrections=[correction]))
    assert [item.text for item in state.analysis.requirements[3:]] == [
        CHANGE, "Запрещено состояние cancelled=true одновременно со status=Executed.", "Отменённую заявку исполнить нельзя."]


def test_recorded_but_unapplied_change_is_returned_once(monkeypatch, turn):
    draft, previous, sources = turn
    unapplied = changes(requirements=[requirement(id="R6")]).model_dump_json()
    applied = changes(requirements=[requirement(id="R6")], events=[stricter(draft, "R6")]).model_dump_json()
    payload = {"sources": [item.model_dump() for item in sources]}
    scripted = scripted_analyst(monkeypatch, [unapplied, applied])
    state = asyncio.run(dialogue.generate_state(payload, sources, previous, None, 5))
    assert "остались прежними" in scripted.calls[1]["validation_feedback"]["error"]
    assert state.analysis.behavior.transitions != previous.analysis.behavior.transitions
    scripted = scripted_analyst(monkeypatch, [unapplied, unapplied])
    assert asyncio.run(dialogue.generate_state(payload, sources, previous, None, 5)).status == "ready"
    assert len(scripted.calls) == 2


def test_unescaped_control_characters_do_not_break_the_answer():
    text = changes(subject="Заказ").model_dump_json().replace("Заказ", "За\tказ\nновый")
    assert OutputSchema(DialogueDraft).validate_json(text).analysis.subject == "За\tказ\nновый"


def test_reasoning_effort_is_optional(monkeypatch):
    monkeypatch.setenv("PROVERYALKA_LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_REASONING_EFFORT", "")
    assert llm_config.reasoning() is None
    monkeypatch.setenv("OPENAI_REASONING_EFFORT", "low")
    assert llm_config.reasoning().effort == "low"
    assert ModelSettings(reasoning=llm_config.reasoning()).reasoning.effort == "low"
    monkeypatch.setenv("PROVERYALKA_LLM_PROVIDER", "codex")
    assert llm_config.reasoning() is None


def test_application_plan_covers_every_transition_whatever_the_agent_returned():
    plan = application.ApplicationPlan(actions=[
        {"name": "pay", "transition_id": "PayOrder"}, {"name": "pay", "transition_id": "Ship"}, {"name": "send", "transition_id": "Unknown"}])
    transitions = [{"id": item} for item in ("PayOrder", "Ship", "cancelOrder")]
    completed = application.complete_plan(plan, transitions)
    assert {item.name: item.transition_id for item in completed.actions} == {
        "pay": "PayOrder", "ship": "Ship", "cancel_order": "cancelOrder"}


def test_question_about_an_assumption_supplies_the_missing_assumption(turn):
    draft, _, _ = turn
    value = changes(requirements=[requirement(id="R6")])
    value.questions = [type(value).model_validate({**value.model_dump(), "questions": [
        {"text": "Верно?", "reason": "Меняет условие", "kind": "missing", "assumption": "Отмена окончательна"}]}).questions[0]]
    complete_assumptions(value)
    assert value.questions[0].kind == "assumption"
    assert [(item.text, item.quote) for item in value.analysis.assumptions] == [("Отмена окончательна", CHANGE)]


def test_question_that_does_not_change_a_complete_model_is_reconsidered_once(monkeypatch):
    case = order_case()
    source = Source.model_validate(case["source"])
    good = DialogueDraft(analysis=case["draft"], questions=[], resolutions=[], corrections=[])
    asking = DialogueDraft.model_validate({**good.model_dump(), "questions": [
        {"text": "Отменять можно в любой момент?", "reason": "Меняет отмену", "kind": "missing", "assumption": None}]})
    payload = {"sources": [source.model_dump()]}
    scripted = scripted_analyst(monkeypatch, [asking.model_dump_json(), good.model_dump_json()])
    assert asyncio.run(dialogue.generate_state(payload, [source], None, None, 5)).status == "ready"
    assert "Отменять можно в любой момент?" in scripted.calls[1]["validation_feedback"]["error"]
    scripted_analyst(monkeypatch, [asking.model_dump_json(), asking.model_dump_json()])
    assert asyncio.run(dialogue.generate_state(payload, [source], None, None, 5)).status == "needs_clarification"
