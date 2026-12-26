import asyncio

import pytest
from agents import SQLiteSession
from fixtures.models.build import (
    BOOL,
    counter,
    lit,
    model,
    op,
    order,
    prop,
    transition,
    var,
    variable,
)
from test_agent_completion import order_case
from test_protocol import changes

from proveryalka.agent.clarification import DialogueDraft, build_state
from proveryalka.agent.protocol import Labels, merge
from proveryalka.agent.verification import verification_context, verify_and_explain
from proveryalka.behavior import BehavioralModel, initial_state, step
from proveryalka.behavior.review import remarks
from proveryalka.contracts import Source


def test_another_property_can_still_reach_an_overflow_after_a_violation():
    data = counter("Выдача", 2)
    data["properties"] = [
        prop("One", "Максимум один", ["R1"], "invariant", op("le", var("n"), lit(1))),
        prop("Three", "Выдано три", ["R2"], "reachable", op("eq", var("n"), lit(3))),
    ]
    report = remarks(BehavioralModel.model_validate(data))
    assert any("Inc" in issue and "domain" in issue for issue in report)


def test_a_safe_step_can_leave_the_state_unchanged():
    data = model(
        "Заявка", {"R1": "Отменённую заявку нельзя исполнить."},
        [variable(name, name, BOOL, False) for name in ("cancelled", "violation")],
        [
            transition("Cancel", "Отменить", ["R1"], lit(True), cancelled=lit(True)),
            transition("Execute", "Исполнить", ["R1"], lit(True), violation=var("cancelled")),
        ],
        [prop("Rule", "Запрет", ["R1"], "forbidden_state", var("violation"))],
    )
    request = BehavioralModel.model_validate(data)
    start = initial_state(request)
    assert step(request, start, "Execute") == start
    assert step(request, step(request, start, "Cancel"), "Execute")["violation"]
    assert not remarks(request)


@pytest.fixture
def open_proposal():
    case = order_case()
    source = Source.model_validate(case["source"])
    rule = case["draft"]["properties"][0]
    rule.update(origin="proposal", assumption=rule["name"])
    case["draft"]["assumptions"] = [{"text": rule["name"], "quote": rule["quote"], "reason": "Выбор правила"}]
    draft = DialogueDraft(analysis=case["draft"], resolutions=[], corrections=[], questions=[
        {"kind": "missing", "text": "Кто согласует заявку?", "reason": "Нужна роль", "assumption": None},
        {"kind": "assumption", "text": "Проверять правило?", "reason": "Выбор правила", "assumption": rule["name"]},
    ])
    return build_state([source], draft, None, None, 5)


def answer_questions(state, text, resolutions, selected=None, *, reply=None, **updates):
    answer = Source(id="reply", session_id=state.sources[0].session_id, text=text)
    sources = [*state.sources, answer]
    draft = changes(resolutions=[{"question_id": q, "decision": decision, "quote": quote}
                                 for q, decision, quote in resolutions], **updates)
    draft.reply = reply
    draft = merge(Labels(sources, state).decode(draft), state)
    return build_state(sources, draft, state, selected, 5)


def test_targeted_answer_does_not_remove_an_unrelated_proposal(open_proposal):
    state = answer_questions(open_proposal, "Нет", [("Q1", "answered", "Нет"), ("Q2", "rejected", "Нет")],
                             open_proposal.questions[0].id)
    assert [q.status for q in state.questions] == ["answered", "open"]
    assert state.analysis.assumptions == open_proposal.analysis.assumptions
    assert state.analysis.properties == open_proposal.analysis.properties


@pytest.mark.parametrize("text,first,second", [
    ("Да", "Да", "Да"),
    ("Согласует менеджер проекта. Проверяем.", "Согласует менеджер", "менеджер проекта. Проверяем."),
])
def test_overlapping_answers_do_not_approve_a_proposal(open_proposal, text, first, second):
    state = answer_questions(open_proposal, text, [("Q1", "answered", first), ("Q2", "confirmed", second)],
                             reply="Оба ответа приняты, модель готова.")
    assert state.pending_questions == open_proposal.pending_questions
    assert not state.property_approvals
    assert not state.reply


def test_approval_needs_its_own_real_quote(open_proposal):
    for answer in ("Не знаю, решим позже.", "Давайте решим позже."):
        with pytest.raises(ValueError, match="Цитата"):
            answer_questions(open_proposal, answer, [("Q2", "confirmed", "Да")])
    state = answer_questions(open_proposal, "Согласует менеджер. да — проверяем.",
                             [("Q1", "answered", "Согласует менеджер."), ("Q2", "confirmed", "Да - проверяем.")])
    assert state.status == "ready"
    assert state.analysis.behavior.properties[0].approved_by.quote == "да — проверяем."


@pytest.mark.parametrize("role,confirmation", [
    ("Давайте согласует менеджер.", "Да"),
    ("Передадим менеджеру.", "ДА"),
    ("Согласует менеджер, если клиент ответил Да.", "ДА"),
])
def test_approval_uses_the_standalone_answer_after_another_word(open_proposal, role, confirmation):
    text = f"{role} {confirmation}"
    state = answer_questions(open_proposal, text, [("Q1", "answered", role), ("Q2", "confirmed", "Да")])
    assert [q.status for q in state.questions] == ["answered", "confirmed"]
    approval = state.analysis.behavior.properties[0].approved_by
    assert (approval.quote, approval.start, approval.end) == (confirmation, len(role) + 1, len(text))


def test_rejecting_a_proposal_can_also_remove_its_only_basis(open_proposal):
    edits = {"removed": ["NoCancelledExecution"],
             "corrections": [{"requirement_id": "R5", "reason": "Правило отменено", "quote": "Отменяю правило."}]}
    with pytest.raises(ValueError):
        answer_questions(open_proposal, "Отменяю правило.", [], **edits)
    with pytest.raises(ValueError, match="Цитата"):
        answer_questions(open_proposal, "Не проверяем.", [("Q2", "rejected", "Не проверяем.")], **edits)
    state = answer_questions(open_proposal, "Не проверяем. Отменяю правило.", [("Q2", "rejected", "Не проверяем.")],
                             **edits)
    assert not state.analysis.properties
    assert state.analysis.requirements == open_proposal.analysis.requirements[:-1]
    assert [q.status for q in state.questions] == ["open", "rejected"]


def test_analyst_keeps_separate_check_attempts_for_the_selected_version():
    async def check():
        spec = BehavioralModel.model_validate(order(False))
        session = SQLiteSession(spec.sources[0].session_id)
        try:
            # Без подключённого ядра каждое обращение даёт собственный сохранённый ENGINE_ERROR.
            first = await verify_and_explain(spec, property_ids=["CanExecute"], session=session, version_id="v2")
            latest = await verify_and_explain(spec, property_ids=["EndsProperly"], session=session, version_id="v2")
            await verify_and_explain(spec, session=session, version_id="v1")
            context = await verification_context(session, spec, "v2")
            assert context["check_id"] == latest.check_id
            assert context["report"] == latest.report.model_dump(mode="json")
            assert context["previous_results"] == [
                {"check_id": first.check_id, "result": first.report.results[0].model_dump(mode="json")}
            ]
            assert await verification_context(session, spec, "v3") is None
            assert await verification_context(session, BehavioralModel.model_validate(order(True)), "v2") is None
        finally:
            session.close()

    asyncio.run(check())
