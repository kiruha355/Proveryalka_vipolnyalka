import json
import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import uuid4

from agents import ModelBehaviorError, ModelSettings, RunConfig, RunContextWrapper, Session, function_tool
from pydantic import Field, StrictInt, ValidationError, model_validator

from ..behavior import BehavioralModel
from ..behavior.expressions import Identifier
from ..contracts import Contract
from ..verification import BehaviorChecker, CheckLimits, VerificationReport, VerificationRequest, check_behavior
from ..verification.contracts import VerificationEvent
from ..verification.checker import (
    InvalidCheckResult, latest_property_results, make_request, spec_hash, usable_property_results, validate_report,
)
from .agent import create_agent
from .prompts import VERIFICATION_INSTRUCTIONS
from .dialogue import load_dialogue, load_pending
from .llm_config import create_client
from .errors import AgentError, check_context, run_agent


class TraceComment(Contract):
    number: StrictInt = Field(ge=0)
    explanation: str = Field(min_length=1)


class PropertyExplanation(Contract):
    property_id: Identifier
    explanation: str = Field(min_length=1)
    steps: list[TraceComment]
    hypotheses: list[str] = Field(default_factory=list)


class VerificationNarrative(Contract):
    summary: str = Field(min_length=1)
    properties: list[PropertyExplanation] = Field(min_length=1)
    question: str | None = None


class VerificationOutcome(Contract):
    request: VerificationRequest
    report: VerificationReport
    explanation: VerificationNarrative | None
    check_id: str | None = None

    @model_validator(mode="after")
    def consistent(self):
        self.report = validate_report(self.request, self.report)
        if self.explanation is not None:
            validate_explanation(self.report, self.explanation)
        return self


@dataclass
class VerificationContext:
    request: VerificationRequest
    checker: BehaviorChecker | None
    report: VerificationReport | None = None
    started: bool = False
    input_chars: int = 0
    check_id: str = ""
    on_event: Callable[[VerificationEvent], Awaitable[None]] | None = None


async def perform_check(context: VerificationContext) -> str:
    if context.started:
        raise ValueError("Проверка в этом запуске уже выполнена")
    context.started = True
    context.check_id = uuid4().hex
    async def emit(event, report=None, error=None):
        if context.on_event is not None:
            await context.on_event(VerificationEvent(
                event=event, check_id=context.check_id, version_id=context.request.version_id,
                spec_hash=spec_hash(context.request.model), property_ids=context.request.property_ids,
                report=report, error=error,
            ))
    await emit("tool_started")
    try:
        context.report = await check_behavior(
            context.request.model, context.checker, context.request.property_ids, context.request.limits,
            version_id=context.request.version_id,
        )
    except InvalidCheckResult as error:
        await emit("tool_failed", error=str(error))
        raise AgentError("INVALID_CHECKER_RESULT", f"Результат проверки не соответствует модели: {error}") from error
    except (Exception, asyncio.CancelledError) as error:
        await emit("tool_failed", error=type(error).__name__ + ": " + str(error))
        raise
    await emit("tool_finished", report=context.report)
    return context.report.model_dump_json()


@function_tool(
    name_override="check_behavior",
    description_override="Проверить выбранные свойства привязанной модели с заданными лимитами. Модель и свойства определены приложением и не изменяются инструментом.",
    failure_error_function=None,
)
async def check_behavior_tool(ctx: RunContextWrapper[VerificationContext]) -> str:
    return check_context(await perform_check(ctx.context), used_chars=ctx.context.input_chars)


def drop_repeated_properties(report, narrative):
    """LLM иногда повторяет элемент того же свойства: остаётся первый, чьи шаги совпадают с трассой."""
    traces = {result.property_id: [step.number for step in result.trace] for result in report.results}
    chosen = {}
    for item in narrative.properties:
        def matches(candidate):
            return [step.number for step in candidate.steps] == traces.get(candidate.property_id)
        current = chosen.get(item.property_id)
        if current is None or matches(item) and not matches(current):
            chosen[item.property_id] = item
    return narrative.model_copy(update={"properties": list(chosen.values())})


def validate_explanation(report, narrative):
    known = {result.property_id: result for result in report.results}
    ids = [item.property_id for item in narrative.properties]
    if len(set(ids)) != len(ids) or set(ids) != set(known):
        raise ValueError(f"Объяснение относится к другим свойствам. Нужен один элемент для каждого из {list(known)}, получены {ids}")
    for item in narrative.properties:
        expected = [step.number for step in known[item.property_id].trace]
        actual = [step.number for step in item.steps]
        if actual != expected:
            raise ValueError("Объяснение содержит неверные или пропущенные шаги трассы. "
                             f"Для {item.property_id} нужны шаги {expected}, получены {actual}")


def model_context(request: VerificationRequest):
    model = request.model
    selected = [prop for prop in model.properties if prop.id in request.property_ids]
    linked = {rid for prop in selected for rid in prop.requirement_ids}
    return {
        "model_name": model.name,
        "spec_hash": spec_hash(model), "version_id": request.version_id,
        "limits": request.limits.model_dump(), "property_ids": request.property_ids,
        "variables": [{"id": item.id, "name": item.name} for item in model.variables],
        "transitions": [item.model_dump() for item in model.transitions],
        "properties": [prop.model_dump() for prop in selected],
        "unchecked_properties": [prop.model_dump(include={"id", "name", "requirement_ids"})
                                 for prop in model.properties if prop.id not in request.property_ids],
        "requirements": [{"id": item.id, "text": item.text} for item in model.requirements],
        "requirements_without_selected_property": [item.id for item in model.requirements if item.id not in linked],
    }


async def explain_report(request: VerificationRequest, report: VerificationReport, error: str | None = None, rejected=None) -> VerificationNarrative:
    payload = {"verification_result": {**model_context(request), "report": report.model_dump(mode="json")}}
    if error is not None:
        payload["validation_feedback"] = {"error": error, "rejected_explanation": rejected}
    async with create_client() as client:
        agent = create_agent(client).clone(instructions=VERIFICATION_INSTRUCTIONS, output_type=VerificationNarrative)
        result = await run_agent(
            agent, input=json.dumps(payload, ensure_ascii=False), max_turns=1,
            run_config=RunConfig(tracing_disabled=True, model_settings=ModelSettings(store=False)),
        )
    narrative = drop_repeated_properties(report, result.final_output)
    validate_explanation(report, narrative)
    return narrative


async def explain_saved_report(request: VerificationRequest, report: VerificationReport, attempts: int = 3) -> VerificationNarrative:
    """Объяснение уже сохранённого отчёта без повторной проверки; неверная структура исправляется до двух раз."""
    report = validate_report(request, report)
    problem = None
    for _ in range(attempts):
        try:
            return await explain_report(request, report, problem)
        except (ModelBehaviorError, ValidationError, ValueError) as error:
            problem = str(error)
    raise AgentError("INVALID_EXPLANATION", "Объяснение не соответствует сохранённому отчёту")


async def verify_and_explain(
    model: BehavioralModel,
    checker: BehaviorChecker | None = None,
    property_ids: list[str] | None = None,
    limits: CheckLimits | None = None,
    session: Session | None = None,
    *,
    version_id: str | None = None,
    on_event: Callable[[VerificationEvent], Awaitable[None]] | None = None,
) -> VerificationOutcome:
    request = make_request(model, property_ids, limits, version_id)
    snapshot = request.model
    if session is not None and any(source.session_id != session.session_id for source in snapshot.sources):
        raise ValueError("Модель относится к другой сессии")
    context = VerificationContext(request=request, checker=checker, on_event=on_event)
    explanation = None
    try:
        if checker is None:
            await perform_check(context)
        else:
            payload = {"verification_request": model_context(request)}
            input_text = check_context(json.dumps(payload, ensure_ascii=False))
            context.input_chars = len(input_text)
            problem = None
            rejected = None
            async with create_client() as client:
                agent = create_agent(client).clone(
                    instructions=VERIFICATION_INSTRUCTIONS, tools=[check_behavior_tool], output_type=VerificationNarrative,
                    model_settings=ModelSettings(store=False, tool_choice="required", parallel_tool_calls=False),
                )
                try:
                    result = await run_agent(
                        agent, input=input_text, context=context,
                        max_turns=2, run_config=RunConfig(tracing_disabled=True),
                    )
                except (ModelBehaviorError, ValidationError) as error:
                    if context.report is None:
                        raise
                    problem = str(error)
                else:
                    if context.report is None:
                        raise ValueError("Агент не вызвал проверяющий инструмент")
                    narrative = drop_repeated_properties(context.report, result.final_output)
                    try:
                        validate_explanation(context.report, narrative)
                    except ValueError as error:
                        problem = str(error)
                        rejected = result.final_output.model_dump(mode="json")
                    else:
                        explanation = narrative
            if problem is not None:
                explanation = await explain_report(request, context.report, problem, rejected)
        return VerificationOutcome(request=request, report=context.report, explanation=explanation, check_id=context.check_id)
    finally:
        if session is not None and context.report is not None:
            saved = VerificationOutcome(request=request, report=context.report, explanation=explanation, check_id=context.check_id)
            await session.add_items([
                {"role": "user", "content": json.dumps({"verification_request": request.model_dump(mode="json")}, ensure_ascii=False)},
                {"role": "assistant", "content": json.dumps({"analyst_verification": saved.model_dump(mode="json")}, ensure_ascii=False)},
            ])


async def verify_dialogue(session: Session, checker: BehaviorChecker | None = None, property_ids=None, limits=None, *, version_id=None, on_event=None):
    # Незавершённый ход может менять модель: проверять прежнюю готовую версию нельзя.
    if await load_pending(session) is not None:
        raise ValueError("Сначала завершите или отмените незавершённое сообщение")
    state = await load_dialogue(session)
    if state is None or state.status != "ready" or state.analysis.behavior is None:
        raise ValueError("Для проверки нужна готовая модель без открытых вопросов")
    if not state.analysis.behavior.properties:
        raise ValueError("В модели нет правил для проверки. Укажите проверяемое ограничение или цель.")
    return await verify_and_explain(state.analysis.behavior, checker, property_ids, limits, session, version_id=version_id, on_event=on_event)


def saved_verifications(items):
    for item in items:
        content = item.get("content")
        if item.get("role") == "assistant" and isinstance(content, str) and content.startswith('{"analyst_verification":'):
            yield json.loads(content)["analyst_verification"]


async def load_verification(session: Session) -> VerificationOutcome | None:
    data = next(saved_verifications(reversed(await session.get_items())), None)
    return VerificationOutcome.model_validate(data) if data is not None else None


async def verification_context(session: Session, model: BehavioralModel, version_id: str | None):
    """Последний запуск текущей версии и отдельные результаты более ранних проверок."""
    from ..storage.session import StoredSession

    digest = spec_hash(model)
    records = None
    if isinstance(session, StoredSession):
        # История сообщений отражает время завершения и может не содержать уже записанный отчёт.
        records = await asyncio.to_thread(session.store.analyst_checks, session.session_id, version_id)
    if records is None:
        records = saved_verifications(await session.get_items())
    runs = {}
    for index, data in enumerate(records):
        if version_id is not None and data["request"].get("version_id") != version_id:
            continue
        if data["report"]["results"][0]["spec_hash"] != digest:
            continue
        # Позднее объяснение дополняет исходный запуск, сохраняя его место в истории.
        runs[data.get("check_id") or index] = VerificationOutcome.model_validate(data)
    if not runs:
        return None
    latest = next(reversed(runs.values()))
    ids = [p.id for p in model.properties]
    reports = [(run, run.report) for run in reversed(runs.values())
               if run.report.version_id == latest.report.version_id]
    selected = latest_property_results(reports, ids)
    if not selected:
        return None
    previous = []
    for prop_id, (run, result) in selected.items():
        if run is latest:
            continue
        entry = {"check_id": run.check_id, "result": result.model_dump(mode="json")}
        if run.explanation:
            detail = next(p for p in run.explanation.properties if p.property_id == prop_id)
            entry["explanation"] = detail.model_dump(mode="json")
        previous.append(entry)
    # При исключении неоднозначных свойств старого компилятора его общая сводка тоже ненадёжна.
    current = [r for _, r in usable_property_results([(latest, latest.report)], ids)]
    explanation = latest.explanation if len(current) == len(latest.report.results) else None
    return {
        "check_id": latest.check_id,
        "completed_check_count": len(reports),
        "report": VerificationReport(results=current).model_dump(mode="json") if current else None,
        "question": explanation.question if explanation else None,
        "explanation": explanation.model_dump(mode="json", exclude={"question"}) if explanation else None,
        "previous_results": previous,
    }


async def resume_explanation(session: Session) -> VerificationOutcome:
    saved = await load_verification(session)
    if saved is None or not saved.report.executed:
        raise ValueError("Нет сохранённого результата проверки для объяснения")
    if any(source.session_id != session.session_id for source in saved.request.model.sources):
        raise ValueError("Результат относится к другой сессии")
    if saved.explanation is not None:
        raise ValueError("Объяснение уже получено")
    explanation = await explain_report(saved.request, saved.report)
    outcome = VerificationOutcome(request=saved.request, report=saved.report, explanation=explanation, check_id=saved.check_id)
    await session.add_items([{"role": "assistant", "content": json.dumps({"analyst_verification": outcome.model_dump(mode="json")}, ensure_ascii=False)}])
    return outcome


STATUS_TEXT = {
    "PROPERTY_HOLDS": "Свойство выполнено в проверенной конечной модели",
    "PROPERTY_VIOLATED": "Свойство нарушено в проверенной конечной модели",
    "MODEL_INVALID": "Модель отклонена проверяющим ядром",
    "TIMEOUT": "Превышено время проверки; вывод о свойстве не получен",
    "STATE_LIMIT_REACHED": "Достигнут лимит состояний; вывод о свойстве не получен",
    "ENGINE_ERROR": "Ошибка проверки; вывод о свойстве не получен",
}


def render_verification(outcome: VerificationOutcome) -> str:
    report = outcome.report
    request = outcome.request
    validate_report(request, report)
    model = request.model
    properties = {item.id: item for item in model.properties}
    transitions = {item.id: item for item in model.transitions}
    requirements = {item.id: item for item in model.requirements}
    lines = [f"Модель: {model.name}. Хеш: {report.spec_hash}."]
    if request.version_id is not None:
        lines.append(f"Версия: {request.version_id}.")
    domains = "; ".join(f"{v.name}: {v.domain.model_dump_json()}" for v in model.variables)
    lines.append(f"Конечные области модели: {domains}.")
    lines.append(f"Лимиты проверки: {request.limits.model_dump_json()}.")
    lines.append("Вывод относится к этой конечной модели и выбранным свойствам; он не гарантирует корректность работающего приложения.")
    if report.mode == "test":
        lines.append("Тестовый адаптер: это проверка интеграции, а не результат TLC.")
    if not report.executed:
        lines.append("Проверяющее ядро не запускалось.")
    if report.engine is not None:
        lines.append(f"Движок: {report.engine.name}, версия {report.engine.version}.")
    explanations = {item.property_id: item for item in outcome.explanation.properties} if outcome.explanation else {}
    for result in report.results:
        label = f"тестовый ответ {result.status}" if report.mode == "test" else STATUS_TEXT[result.status]
        prop = properties[result.property_id]
        lines.append(f"{prop.name} ({result.property_id}): {label}.")
        lines.append(prop.explanation)
        lines.append(result.message)
        for identifier in result.related_requirements:
            requirement = requirements[identifier]
            lines.append(f"Требование {identifier}: {requirement.text}")
        if not result.conclusive:
            lines.append(NEXT_STEPS[result.status])
        stats = result.statistics.model_dump(exclude_none=True)
        if stats:
            lines.append(f"Статистика движка: {json.dumps(stats, ensure_ascii=False)}")
        if result.property_id in explanations:
            lines.append(explanations[result.property_id].explanation)
            for hypothesis in explanations[result.property_id].hypotheses:
                lines.append(f"Гипотеза, не установленный факт: {hypothesis}")
        for item in result.trace:
            transition = transitions[item.transition_id].name if item.transition_id is not None else "начальное состояние"
            lines.append(f"Шаг {item.number}, {transition}: {json.dumps(item.state, ensure_ascii=False)}")
            if item.number:
                before = result.trace[item.number - 1].state
                changes = {key: {"было": before[key], "стало": value} for key, value in item.state.items() if value != before[key]}
                lines.append(f"Изменения: {json.dumps(changes, ensure_ascii=False)}")
            if result.property_id in explanations:
                lines.append(explanations[result.property_id].steps[item.number].explanation)
    if outcome.explanation is not None:
        lines.append(outcome.explanation.summary)
        if outcome.explanation.question:
            lines.append(outcome.explanation.question)
    return "\n".join(lines)


NEXT_STEPS = {
    "MODEL_INVALID": "Исправьте указанные ошибки модели и запустите проверку заново.",
    "TIMEOUT": "Можно увеличить время проверки или согласовать меньшую модель; результат пока неизвестен.",
    "STATE_LIMIT_REACHED": "Можно увеличить лимит состояний или согласовать меньшие области модели; результат пока неизвестен.",
    "ENGINE_ERROR": "Проверьте подключение и диагностику движка, затем запустите проверку заново.",
}
