import asyncio
import json
from types import SimpleNamespace

import pytest

from proveryalka.agent import dialogue, errors
from proveryalka.agent.clarification import DialogueDraft, build_state
from proveryalka.contracts import Source
from proveryalka.storage.session import StoredSession
from proveryalka.storage.sqlite import SQLiteStore


def draft(requirements, questions=(), resolutions=(), corrections=(), assumptions=()):
    return DialogueDraft.model_validate({
        "analysis": {
            "subject": "Запись", "requirements": [
                {"source_id": "source1", "previous_id": None, **item} for item in requirements
            ],
            "entities": [], "participants": [], "variables": [],
            "initial_state": [], "events": [], "properties": [], "assumptions": assumptions,
            "contradictions": [],
        },
        "questions": list(questions), "resolutions": list(resolutions), "corrections": list(corrections),
    })


def question(text="После отмены время освобождается?", assumption=None):
    return {"text": text, "reason": "Определяет результат отмены", "kind": "assumption" if assumption else "missing", "assumption": assumption}


@pytest.fixture
def source():
    return Source(id="source1", session_id="session1", text="Запись можно отменить.")


def test_answer_closes_question_and_keeps_original_evidence(source):
    original = {"text": source.text, "quote": source.text}
    first = build_state([source], draft([original], [question()]), None, None, 5)
    original = {**original, "previous_id": first.analysis.requirements[0].id}
    answer = Source(id="answer1", session_id=source.session_id, text="При отмене время освобождается.")
    updated = draft([original, {"text": answer.text, "quote": answer.text, "source_id": answer.id}], resolutions=[{
        "question_id": first.questions[0].id, "decision": "answered", "quote": answer.text,
    }])
    second = build_state([source, answer], updated, first, first.questions[0].id, 5)
    assert second.status == "model_incomplete"
    assert not second.pending_questions
    assert second.analysis.requirements[0] == first.analysis.requirements[0]
    assert second.analysis.requirements[1].source_refs[0].source_id == answer.id
    assert second.answers[0].question_id == first.questions[0].id
    assert second.questions[0].answer_source_id == answer.id


@pytest.mark.parametrize("decision,answer_text", [("confirmed", "Да, подтверждаю."), ("rejected", "Нет, не надо.")])
def test_assumption_requires_explicit_decision_and_is_not_left_pending(source, decision, answer_text):
    proposal = "При отмене время освобождается"
    first = build_state([source], draft([], [question(assumption=proposal)], assumptions=[{
        "text": proposal, "quote": source.text, "reason": "Предложенная интерпретация",
    }]), None, None, 5)
    answer = Source(id="answer1", session_id=source.session_id, text=answer_text)
    facts = [{"text": proposal, "quote": answer_text, "source_id": answer.id}] if decision == "confirmed" else []
    second = build_state([source, answer], draft(facts, resolutions=[{
        "question_id": first.questions[0].id, "decision": decision, "quote": answer_text,
    }]), first, first.questions[0].id, 5)
    assert second.questions[0].status == decision
    assert not second.analysis.assumptions
    assert bool(second.analysis.requirements) == (decision == "confirmed")


def test_answer_to_one_question_does_not_close_another_and_repeats_are_ignored(source):
    first = build_state([source], draft([], [question(), question("Кто отменяет запись?")]), None, None, 5)
    answer = Source(id="answer1", session_id=source.session_id, text="Да.")
    unrelated = draft([], resolutions=[{"question_id": first.questions[1].id, "decision": "answered", "quote": "Да."}])
    state = build_state([source, answer], unrelated, first, first.questions[0].id, 5)
    assert [item.status for item in state.questions] == ["open", "open"]
    assert build_state([source, answer], draft([], [question()]), first, None, 5).questions == first.questions


def test_one_message_closes_two_questions_only_with_separate_quotes(source):
    first = build_state([source], draft([], [question(), question("Кто отменяет запись?")]), None, None, 5)
    answer = Source(id="answer1", session_id=source.session_id, text="Да, можно. Отменяет клиент.")
    for quotes, expected in ((("Да, можно.", "Отменяет клиент."), "answered"), ((answer.text, "Отменяет клиент."), "open")):
        closing = draft([], resolutions=[{"question_id": item.id, "decision": "answered", "quote": quote}
                                         for item, quote in zip(first.questions, quotes)])
        state = build_state([source, answer], closing, first, first.questions[0].id, 5)
        assert [item.status for item in state.questions] == ["answered", expected]


def test_correction_keeps_old_source_and_new_identity_across_next_turn(source):
    original = {"text": source.text, "quote": source.text}
    first = build_state([source], draft([original]), None, None, 5)
    answer = Source(id="answer1", session_id=source.session_id, text="Исправляю: запись нельзя отменить.")
    correction = {"requirement_id": first.analysis.requirements[0].id, "reason": "Пользователь заменил правило", "quote": answer.text}
    revised = {"text": "Запись нельзя отменить.", "quote": source.text, "previous_id": first.analysis.requirements[0].id}
    second = build_state([source, answer], draft([revised], corrections=[correction]), first, None, 5)
    revised = {**revised, "previous_id": second.analysis.requirements[0].id}
    next_answer = Source(id="answer2", session_id=source.session_id, text="Других изменений нет.")
    third = build_state([source, answer, next_answer], draft([revised]), second, None, 5)
    assert second.analysis.requirements[0].id != first.analysis.requirements[0].id
    assert third.analysis.requirements == second.analysis.requirements
    assert {ref.source_id for ref in third.analysis.requirements[0].source_refs} == {source.id, answer.id}
    assert third.corrections[0].answer_source_id == answer.id
    assert third.sources[0].text == source.text


def test_corrected_limit_does_not_point_into_the_old_number():
    source = Source(id="source1", session_id="s", text="Срок хранения 120 дней.")
    first = build_state([source], draft([{"text": source.text, "quote": source.text}]), None, None, 5)
    original = first.analysis.requirements[0].id
    answer = Source(id="answer1", session_id="s", text="Срок 120 дней — ошибка. Храним только 12.")
    change = {"requirement_id": original, "reason": "Исправление", "quote": "12"}
    limit = {"text": "Срок хранения 12 дней.", "source_id": answer.id, "previous_id": original, "quote": "12"}
    revised = build_state([source, answer], draft([limit], corrections=[change]), first, None, 5)
    limit["previous_id"] = revised.analysis.requirements[0].id
    followup = Source(id="answer2", session_id="s", text="Других изменений нет.")
    later = build_state([source, answer, followup], draft([limit]), revised, None, 5)
    for state in (revised, later):
        refs = state.analysis.requirements[0].source_refs
        assert [ref.start for ref in refs if ref.source_id == answer.id] == [answer.text.rindex("12")]


def test_original_requirement_cannot_disappear_without_correction(source):
    first = build_state([source], draft([{"text": source.text, "quote": source.text}]), None, None, 5)
    answer = Source(id="answer1", session_id=source.session_id, text="Привет.")
    with pytest.raises(ValueError, match="удалено"):
        build_state([source, answer], draft([]), first, None, 5)


def test_correction_cannot_reuse_old_identity_without_previous_id(source):
    first = build_state([source], draft([{"text": source.text, "quote": source.text}]), None, None, 5)
    answer = Source(id="answer1", session_id=source.session_id, text="Исправляю: запись нельзя отменить.")
    replacement = draft([{"text": "Запись нельзя отменить.", "quote": source.text}], corrections=[{
        "requirement_id": first.analysis.requirements[0].id,
        "reason": "Пользователь заменил правило", "quote": answer.text,
    }])
    with pytest.raises(ValueError, match="previous_id"):
        build_state([source, answer], replacement, first, None, 5)


def test_llm_links_requirement_by_id_with_another_supporting_quote():
    source = Source(id="source1", session_id="session1", text="Запись можно отменить. Доступна отмена записи.")
    first = build_state([source], draft([{
        "text": "Запись можно отменить", "quote": "Запись можно отменить.",
    }]), None, None, 5)
    answer = Source(id="answer1", session_id=source.session_id, text="Да, это то же самое правило.")
    second = build_state([source, answer], draft([{
        "text": "Запись можно отменить", "quote": "Доступна отмена записи.",
        "previous_id": first.analysis.requirements[0].id,
    }]), first, None, 5)
    assert second.analysis.requirements[0].id == first.analysis.requirements[0].id
    assert second.analysis.requirements[0].text == "Запись можно отменить"
    assert len(second.analysis.requirements[0].source_refs) == 2
    assert not second.corrections


@pytest.mark.parametrize("link", [
    {"source_id": "unknown"},
    {"previous_id": "unknown"},
])
def test_unknown_links_are_rejected_without_searching_for_a_replacement(source, link):
    with pytest.raises(ValueError, match="неизвестный источник|Неизвестное прежнее"):
        build_state([source], draft([{"text": source.text, "quote": source.text, **link}]), None, None, 5)


def test_requirement_text_cannot_change_without_explicit_correction(source):
    first = build_state([source], draft([{"text": source.text, "quote": source.text}]), None, None, 5)
    answer = Source(id="answer1", session_id=source.session_id, text="Других изменений нет.")
    revised = draft([{
        "text": "Запись нельзя отменить.", "quote": source.text,
        "previous_id": first.analysis.requirements[0].id,
    }])
    with pytest.raises(ValueError, match="Изменение требования"):
        build_state([source, answer], revised, first, None, 5)


@pytest.mark.parametrize("field,value", [
    ("assumptions", [{"text": "При отмене время освобождается", "quote": "Запись можно отменить.", "reason": "Нужно подтвердить"}]),
    ("contradictions", [{"description": "Правила несовместимы", "quotes": ["Запись можно отменить.", "Запись можно отменить."]}]),
])
def test_unresolved_information_cannot_be_ready_without_a_question(source, field, value):
    result = draft([])
    result.analysis = result.analysis.model_validate({**result.analysis.model_dump(), field: value})
    with pytest.raises(ValueError, match="Неразрешённые сведения"):
        build_state([source], result, None, None, 5)


def test_identical_short_answers_to_different_questions_keep_separate_sources(source):
    first = build_state([source], draft([], [question(), question("Сохранять историю отмен?")]), None, None, 5)
    answer1 = Source(id="answer1", session_id=source.session_id, text="Да.")
    rule1 = {"text": "При отмене время освобождается.", "quote": "Да.", "source_id": answer1.id}
    second = build_state([source, answer1], draft([rule1], resolutions=[{
        "question_id": first.questions[0].id, "decision": "answered", "quote": "Да.",
    }]), first, first.questions[0].id, 5)
    rule1 = {**rule1, "previous_id": second.analysis.requirements[0].id}
    answer2 = Source(id="answer2", session_id=source.session_id, text="Да.")
    rule2 = {"text": "История отмен сохраняется.", "quote": "Да.", "source_id": answer2.id}
    third = build_state([source, answer1, answer2], draft([rule1, rule2], resolutions=[{
        "question_id": first.questions[1].id, "decision": "answered", "quote": "Да.",
    }]), second, first.questions[1].id, 5)
    assert third.status == "model_incomplete"
    assert [item.source_refs[0].source_id for item in third.analysis.requirements] == [answer1.id, answer2.id]
    assert len({item.id for item in third.analysis.requirements}) == 2


def test_sqlite_resume_answer_and_round_limit_without_duplicate_history(tmp_path, monkeypatch):
    store = SQLiteStore(tmp_path / "dialogue.sqlite3")
    store.initialize()
    session_id = store.create_session({"title": "Запись"}, "session")["id"]
    source = Source(id="source1", session_id=session_id, text="Запись можно отменить.")
    outputs = [draft([], [question()]), draft([])]
    calls = []

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    async def run(agent, **kwargs):
        calls.append(json.loads(kwargs["input"]))
        result = outputs.pop(0)
        return SimpleNamespace(final_output=result)

    monkeypatch.setattr(dialogue, "create_client", Client)
    monkeypatch.setattr(dialogue, "create_agent", lambda client: SimpleNamespace(clone=lambda **kwargs: object()))
    monkeypatch.setattr(errors.Runner, "run", run)

    async def scenario():
        session = StoredSession(store, session_id)
        first = await dialogue.start_dialogue(source, session, max_rounds=1)
        restarted = SQLiteStore(store.path)
        restarted.initialize()
        resumed = StoredSession(restarted, session_id)
        assert await dialogue.load_dialogue(resumed) == first
        second = await dialogue.reply_dialogue(resumed, "Пока не знаю.", first.pending_questions[0].id)
        assert second.status == "limit_reached"
        assert second.questions[0].status == "open"
        assert len(await resumed.get_items()) == 6
        with pytest.raises(ValueError, match="лимит"):
            await dialogue.reply_dialogue(resumed, "Да.")
        assert len(await resumed.get_items()) == 6
        assert len(calls) == 2
        other_id = store.create_session({"title": "Другой"}, "other")["id"]
        assert await dialogue.load_dialogue(StoredSession(store, other_id)) is None

    asyncio.run(scenario())


def test_filling_unknown_initial_value_does_not_require_new_requirement():
    from proveryalka.agent.analysis import Variable
    from proveryalka.agent.formalization import validate_revision

    req = SimpleNamespace(id="req_1")
    old_var = Variable(id="approved", name="Согласована", requirement_ids=["req_1"],
                       domain={"kind": "boolean"}, initial_value=None, quote="Заявка согласована")
    filled_var = old_var.model_copy(update={"initial_value": False})
    overwritten = filled_var.model_copy(update={"initial_value": True})

    # While no complete model version exists yet (behavior is None), refining draft expressions is allowed.
    draft_previous = SimpleNamespace(behavior=None, requirements=[req], variables=[filled_var], events=[], properties=[])
    validate_revision({"variables": [overwritten], "events": [], "properties": []}, draft_previous, [req], ())

    # Once a model exists, filling a previously unknown (None) field is still allowed.
    built_with_none = SimpleNamespace(behavior=object(), requirements=[req], variables=[old_var], events=[], properties=[])
    validate_revision({"variables": [filled_var], "events": [], "properties": []}, built_with_none, [req], ())

    # Silently overwriting an already-defined field of a built model without changing requirements is rejected.
    built_defined = SimpleNamespace(behavior=object(), requirements=[req], variables=[filled_var], events=[], properties=[])
    with pytest.raises(ValueError, match="Выражения изменены без изменения требования: approved"):
        validate_revision({"variables": [overwritten], "events": [], "properties": []}, built_defined, [req], ())
