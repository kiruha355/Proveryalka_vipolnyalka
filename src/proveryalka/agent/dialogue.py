import asyncio
import json
from uuid import uuid4

from agents import ModelBehaviorError, ModelSettings, RunConfig, Session
from pydantic import ValidationError

from ..contracts import Contract, Source
from ..behavior import BehavioralModel
from ..behavior.review import remarks, shared_conditions
from .agent import create_agent
from .clarification import DialogueDraft, DialogueState, build_state
from .llm_config import create_client
from .errors import check_context, run_agent
from .activity import activity
from .formalization import semantics
from .protocol import Labels, complete_assumptions, merge
from .quotes import align_quotes, missing_message


def find_dialogue(items) -> DialogueState | None:
    version_id = None
    for item in reversed(items):
        content = item.get("content")
        if item.get("role") != "assistant" or not isinstance(content, str):
            continue
        if content.startswith('{"analyst_version":'):
            version_id = json.loads(content)["analyst_version"]
        if content.startswith('{"analyst_dialogue":'):
            state = json.loads(content)["analyst_dialogue"]
            if state.get("schema_version") != "2.0":
                raise ValueError("Диалог использует прежний текстовый формат модели. Начните новую сессию; история сохранена.")
            return DialogueState.model_validate({**state, **({"base_version_id": version_id} if version_id else {})})
    return None


async def load_dialogue(session: Session) -> DialogueState | None:
    return find_dialogue(await session.get_items())


class GenerationError(Exception):
    code = "MODEL_OUTPUT_INVALID"

    def __init__(self, attempts: int, diagnostics: str):
        self.attempts = attempts
        self.diagnostics = diagnostics
        super().__init__(f"Модель не прошла валидацию за {attempts} попытки: {diagnostics}")


class PendingTurn(Contract):
    source: Source
    question_id: str | None
    max_rounds: int
    run_id: str | None = None
    attached: bool = False
    attachment: Source | None = None
    base_version_id: str | None = None
    base_model: BehavioralModel | None = None
    impact: dict | None = None

    def messages(self, *, retry=False):
        if retry:
            # Keep the original marker with its attachment and model snapshot once.
            ref = {"run_id": self.run_id, "source_id": self.source.id}
            return [{"role": "assistant", "content": json.dumps({"analyst_retry": ref})}]
        return [
            {"role": "user", "content": self.source.text},
            {"role": "assistant", "content": json.dumps({"analyst_pending": self.model_dump(mode="json")}, ensure_ascii=False)},
        ]


def find_pending(items) -> PendingTurn | None:
    retry_id = None
    for item in reversed(items):
        content = item.get("content")
        if item.get("role") != "assistant" or not isinstance(content, str):
            continue
        if content.startswith('{"analyst_dialogue":') or content.startswith('{"analyst_pending_cancelled":'):
            return None
        if retry_id is None and content.startswith('{"analyst_retry":'):
            retry_id = json.loads(content)["analyst_retry"]["run_id"]
        if content.startswith('{"analyst_pending":'):
            turn = json.loads(content)["analyst_pending"]
            if retry_id:
                turn["run_id"] = retry_id
            return PendingTurn.model_validate(turn)
    return None


async def load_pending(session: Session) -> PendingTurn | None:
    return find_pending(await session.get_items())


FIELDS = (".domain", ".initial_value", ".guard", ".effects", ".predicate")


def uncheckable_requirements(draft: DialogueDraft, state: DialogueState) -> set[str]:
    """Метки целей, для которых нет доступной проверки, относятся к требованиям этого разбора."""
    if not draft.uncheckable_requirement_ids:
        return set()
    links = {key: item.id for fact, item in zip(draft.analysis.requirements, state.analysis.requirements, strict=True)
             for key in (fact.id, fact.previous_id) if key is not None}
    if set(draft.uncheckable_requirement_ids) - links.keys():
        raise ValueError("Для uncheckable_requirement_ids укажи номера требований из разбора")
    return {links[key] for key in draft.uncheckable_requirement_ids}


def unfinished(state: DialogueState, previous: DialogueState | None, unclear_image: bool = False,
               uncheckable=()) -> tuple[str | None, list[str]]:
    """Обязательная доработка и отдельные замечания, которые автор может принять или отклонить."""
    if state.pending_questions:
        known = {question.id for question in previous.questions} if previous else set()
        asked = [question.text for question in state.pending_questions if question.id not in known]
        if unclear_image or not asked or len(asked) < len(state.pending_questions) or state.analysis.model_issues or state.analysis.contradictions:
            return None, []
        return None, [(f"Модель заполнена полностью и без ответа на вопросы: {' '.join(asked)} Оставь вопрос, только если источник "
                       "допускает другую модель и выбрать по нему нельзя. Вопрос о неупомянутом ограничении или о том, что и так "
                       "следует из сказанного, убери вместе с его assumption")]
    if state.analysis.behavior is None:
        fields = [issue.path for issue in state.analysis.model_issues if issue.path.endswith(FIELDS)]
        problem = f"пустые поля {', '.join(fields)}" if fields else "; ".join(issue.message for issue in state.analysis.model_issues)
        return (f"Модель не собрана: {problem}, а вопросов пользователю нет. Запиши строгими выражениями всё, что следует "
                "из источников. Если сведений в источниках нет, оставь null и задай вопрос в questions."), []
    problems = []
    required = None
    checked_before = previous is None or previous.analysis.behavior is None or previous.analysis.properties
    if not state.analysis.properties and checked_before and not state.proposal_declined and not uncheckable:
        required = ("В модели нет ни одного правила для проверки. Запиши в properties проверяемые запреты, пределы и цели. "
                    "Если запрошены только недоступные виды проверки, укажи их в uncheckable_requirement_ids и поясни это в reply. "
                    "Если критерий не задан, предложи одно правило origin=proposal и вопрос kind=assumption о нём.")
    model, old = state.analysis.behavior, previous.analysis.behavior if previous else None
    if model == old:
        return required, problems

    def checkable_requirements(version):
        return [r for r in version.requirements if r.id not in uncheckable]

    if old is not None and checkable_requirements(model) != checkable_requirements(old) and all(
            [semantics(item) for item in getattr(model, section)] == [semantics(item) for item in getattr(old, section)]
            for section in ("variables", "transitions", "properties")):
        problems.append("Требования изменились, а переменные, действия и правила остались прежними. Измени те из них, "
                        "на которые влияет новое требование")
    # Замечание, с которым прежняя модель уже принята, не повторяется.
    accepted = remarks(old) if old is not None else []
    problems.extend(remark for remark in remarks(model) if remark not in accepted)
    return required, problems


async def generate_state(payload, sources, previous, question_id, max_rounds, max_attempts=3):
    if not 1 <= max_attempts <= 3:
        raise ValueError("Допустимо от одной до трёх попыток генерации")
    labels = Labels(sources, previous)
    request = labels.encode({key: value for key, value in payload.items() if key != "repository_ranges"})
    prior = previous.analysis.behavior if previous else None
    prior_notices = set(await asyncio.to_thread(shared_conditions, prior)) if prior else set()
    if prior_notices and not payload.get("impact_review") and payload.get("turn_kind") != "attachment":
        request["previous_model_review"] = ("\n".join(sorted(prior_notices)) +
                                            "\nНе меняй свойства без явной просьбы пользователя.")
    observations = payload.get("image_observations", {})
    image_visible = {key: observation["visible"] for key, observation in observations.items()}
    image_ranges = {key: observation["visible_ranges"] for key, observation in observations.items()}
    repository_ranges = payload.get("repository_ranges", {})
    visible = dict(image_visible)
    for source in sources:
        if source.id in repository_ranges:
            visible[source.id] = [source.text[left:right] for left, right in repository_ranges[source.id]]
    repair = None
    incomplete = None
    incomplete_required = True
    seen_problems = set()
    open_ids = {q.id for q in previous.pending_questions} if previous else set()
    async with create_client() as client:
        agent = create_agent(client).clone(output_type=DialogueDraft)
        for attempt in range(1, max_attempts + 1):
            written = None
            data = {**request, "validation_feedback": repair}
            if attempt > 1:
                await activity("retry", attempt=attempt, purpose="analysis")
            try:
                await activity("model_request", attempt=attempt, purpose="analysis")
                result = await run_agent(
                    agent, input=json.dumps(data, ensure_ascii=False), max_turns=1,
                    run_config=RunConfig(tracing_disabled=True, model_settings=ModelSettings(store=False)),
                )
                await activity("model_response", attempt=attempt, purpose="analysis")
                written = result.final_output
            except (ModelBehaviorError, ValidationError) as error:
                diagnostic = str(error)
            else:
                try:
                    candidate = complete_assumptions(merge(labels.decode(written), previous))
                    missing = align_quotes(candidate.analysis, sources, visible)
                    if missing:
                        message = missing_message(missing, image_visible)
                        if repository_ranges:
                            message += ". В репозитории цитируй только содержимое одного файла без его заголовка и описания задачи."
                        raise ValueError(message)
                    if payload.get("turn_kind") == "attachment" and (candidate.corrections or candidate.resolutions):
                        raise ValueError("Источник не может подтверждать ответы и изменения за пользователя")
                    if payload.get("impact_review") and previous:
                        if candidate.corrections:
                            raise ValueError("Получите отдельное подтверждение для изменения действующего правила")
                        properties = {prop.id: semantics(prop) for prop in candidate.analysis.properties}
                        for old in previous.analysis.properties:
                            if properties.get(old.id) != semantics(old):
                                raise ValueError(f"Сохраните действующее свойство {old.id} до согласования его изменения")
                    image_question_source = None
                    if observations:
                        from ..images.evidence import validate_observations
                        image_question_source = validate_observations(candidate, sources, observations,
                                                                      payload.get("new_image_source_id"))
                    proposed = sum(r.question_id in open_ids for r in candidate.resolutions)
                    state = build_state(sources, candidate, previous, question_id, max_rounds,
                                        image_ranges, image_question_source, repository_ranges)
                    uncheckable = uncheckable_requirements(candidate, state)
                    required, problems = await asyncio.to_thread(
                        unfinished, state, previous, image_question_source is not None, uncheckable,
                    )
                    model = state.analysis.behavior
                    if model and (notices := await asyncio.to_thread(shared_conditions, model)):
                        warning = "\n".join(notices)
                        state.reply = f"Обратите внимание. {warning}\n\n{state.reply or ''}".strip()
                        for notice in notices:
                            if notice not in prior_notices:
                                problems.append(notice + " Сверь с источником порядок и допустимость повторов. "
                                                "Совпадение допустимо, если так заданы требования")
                    if proposed > len(candidate.resolutions):
                        required = ("Не все решения приняты. Проверь адресата и непересекающиеся цитаты ответов. "
                                    "Без отдельного ответа оставь вопрос открытым и отрази это в reply.")
                    fresh = [message for message in problems if message not in seen_problems]
                    if required or (fresh and attempt < max_attempts):
                        # Не теряем собранную модель из-за неудачной попытки учесть совет.
                        if not required or incomplete_required:
                            incomplete = state
                            incomplete_required = bool(required)
                        seen_problems.update(fresh)
                        if required:
                            if not state.pending_questions:
                                state.reply = ("Модель пока неполная. Уточните недостающие условия."
                                               if state.analysis.behavior is None else
                                               "В модели пока нет правил для проверки. Укажите ограничение или цель.")
                            raise ValueError(" ".join([required, *fresh]))
                        raise ValueError("Проверь запись модели: " + "; ".join(fresh) +
                                         ". Исправь то, что записано не по источнику. Описанный в источнике "
                                         "дефект не исправляй. Если всё верно, верни прежний ответ.")
                    await activity("validation", attempt=attempt, outcome="passed")
                    return state
                except ValueError as error:
                    diagnostic = str(error)
            await activity("validation", attempt=attempt, outcome="failed")
            repair = {"error": labels.encode_text(diagnostic), "rejected_draft": written.model_dump(mode="json") if written else None}
        # Незаконченный разбор прошёл остальные проверки: он полезнее ошибки, если доработать его не удалось.
        if incomplete is not None:
            return incomplete
        raise GenerationError(attempt, diagnostic)


async def advance(
    source: Source,
    session: Session,
    question_id: str | None,
    max_rounds: int,
    run_id: str | None = None,
    *,
    attached: bool = False,
    attachment: Source | None = None,
    base: tuple[str, BehavioralModel] | None = None,
    impact: dict | None = None,
) -> DialogueState:
    check_context(source.text)
    pending = PendingTurn(source=source, question_id=question_id, max_rounds=max_rounds, run_id=run_id,
                          attached=attached, attachment=attachment, base_version_id=base[0] if base else None,
                          base_model=base[1] if base else None, impact=impact)
    await session.add_items(pending.messages())
    return await resume_pending(session)


async def resume_pending(session: Session) -> DialogueState:
    state = await analyze_pending(session)
    await session.add_items([dialogue_message(state)])
    return state


def dialogue_message(state):
    return {"role": "assistant", "content": json.dumps({"analyst_dialogue": state.model_dump(mode="json")}, ensure_ascii=False)}


async def analyze_pending(session: Session) -> DialogueState:
    """Prepare an answer without publishing it before the API can commit the full turn."""
    pending = await load_pending(session)
    if pending is None:
        raise ValueError("Нет незавершённого сообщения")
    previous = await load_dialogue(session)
    if pending.base_model is not None:
        if previous is None or (previous.base_version_id != pending.base_version_id
                                and previous.analysis.behavior != pending.base_model):
            from .baseline import version_state
            previous = version_state(pending.base_model, pending.base_version_id, pending.max_rounds)
        elif previous.base_version_id != pending.base_version_id:
            previous = previous.model_copy(update={"base_version_id": pending.base_version_id})
    source = pending.source
    sources = list(previous.sources) if previous else []
    if pending.attachment and all(item.id != pending.attachment.id for item in sources):
        sources.append(pending.attachment)
    sources.append(source)
    payload = {
        "sources": [item.model_dump() for item in sources],
        "previous": previous.model_dump(
            include={"analysis", "questions"},
            exclude={"analysis": {"behavior", "model_issues", "missing_information", "source"}},
        ) if previous else None,
        "answer_to_question_id": pending.question_id,
    }
    if pending.attached:
        payload["turn_kind"] = "attachment"
    if pending.attachment:
        payload["attached_source_id"] = pending.attachment.id
    if pending.impact:
        payload["impact_review"] = pending.impact
    if previous is not None and previous.analysis.behavior is not None:
        from .verification import verification_context

        context = await verification_context(session, previous.analysis.behavior, previous.base_version_id)
        if context:
            payload["verification_context"] = context
    from ..storage.session import StoredSession
    if isinstance(session, StoredSession):
        observations = await session.image_observations(sources)
        if observations:
            payload["image_observations"] = observations
            attached_id = pending.attachment.id if pending.attachment else source.id
            if attached_id in observations and not (previous and any(item.id == attached_id for item in previous.sources)):
                payload["new_image_source_id"] = attached_id
    check_context(payload)
    if isinstance(session, StoredSession):
        repository_ranges = await session.repository_ranges(sources)
        if repository_ranges:
            payload["repository_ranges"] = repository_ranges
    await activity("context_ready", source_id=source.id, sources_count=len(sources), purpose="analysis")
    state = await generate_state(payload, sources, previous, pending.question_id, pending.max_rounds)
    if await load_pending(session) != pending:
        raise asyncio.CancelledError()
    return state


async def cancel_pending(session: Session) -> None:
    if await load_pending(session) is None:
        raise ValueError("Нет незавершённого сообщения")
    await session.add_items([{"role": "assistant", "content": json.dumps({"analyst_pending_cancelled": True})}])


async def start_dialogue(source: Source, session: Session, max_rounds: int = 5, *, run_id: str | None = None) -> DialogueState:
    if source.session_id != session.session_id:
        raise ValueError("Источник относится к другому диалогу")
    if not source.text.strip() or not 1 <= max_rounds <= 10:
        raise ValueError("Нужен исходный текст и лимит от 1 до 10 раундов")
    if await load_dialogue(session) is not None:
        raise ValueError("Диалог уже начат")
    if await load_pending(session) is not None:
        raise ValueError("Есть незавершённое сообщение: продолжите или отмените его")
    return await advance(source, session, None, max_rounds, run_id)


async def reply_dialogue(session: Session, message: str, question_id: str | None = None, *,
                         run_id: str | None = None, base=None, attachment: Source | None = None, impact=None) -> DialogueState:
    if await load_pending(session) is not None:
        raise ValueError("Есть незавершённое сообщение: продолжите или отмените его")
    state = await load_dialogue(session)
    if state is None and base is None and attachment is None:
        raise ValueError("Диалог ещё не начат")
    if not message.strip():
        raise ValueError("Ответ не должен быть пустым")
    if state and state.status == "limit_reached" and (base is None or state.base_version_id == base[0]):
        raise ValueError("Достигнут лимит уточняющих раундов")
    if question_id and (state is None or question_id not in {item.id for item in state.pending_questions}):
        raise ValueError("Вопрос не найден среди открытых")
    source = Source(id="answer_" + uuid4().hex, session_id=session.session_id, text=message)
    return await advance(source, session, question_id, state.max_rounds if state else 5, run_id,
                         attachment=attachment, base=base, impact=impact)


async def attach_source(session: Session, source: Source, *, run_id: str | None = None, base=None) -> DialogueState:
    if source.session_id != session.session_id:
        raise ValueError("Источник относится к другому диалогу")
    state = await load_dialogue(session)
    return await advance(source, session, None, state.max_rounds if state else 5, run_id, attached=True, base=base)
