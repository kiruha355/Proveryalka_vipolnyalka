import asyncio
import json
from time import monotonic

from agents import ModelBehaviorError
from fastapi import APIRouter, Header
from pydantic import Field, model_validator
from starlette.concurrency import run_in_threadpool

from ..agent.analysis import reference
from ..agent.errors import AgentError
from ..agent.quotes import exact_quote
from ..agent.review import review_model
from ..behavior import BehavioralModel
from ..contracts import Contract, ErrorResponse, Run, Source
from ..services import ServiceError
from ..storage.sqlite import encode, identifier, now


MAX_ATTEMPTS = 3


class RepositoryQuoteError(ValueError):
    def __init__(self, source_id, quote):
        self.snippet = " ".join(quote.split())[:120]
        super().__init__(f"Цитата {self.snippet!r} из {source_id} не соответствует содержимому одного файла. "
                         "Скопируй строки из тела файла без заголовков, пути и описания задачи.")


class ReviewRequest(Contract):
    snapshot_id: str | None = Field(default=None, max_length=200)
    feature: str | None = Field(default=None, min_length=1, max_length=2000)

    @model_validator(mode="after")
    def paired_input(self):
        if self.feature is not None and (not self.feature.strip() or not self.snapshot_id):
            raise ValueError("Для анализа новой функции нужен снимок репозитория и описание функции")
        return self


class VersionReviews:
    def __init__(self, store, repositories, backend):
        self.store = store
        self.repositories = repositories
        self.backend = backend
        self.running = backend.review_sessions

    def records(self, session_id, version_id):
        self.store.session_version(session_id, version_id)
        with self.store.transaction() as db:
            # Older reports store only the materialized source ID. It uniquely identifies the
            # reviewed snapshot, even for reports without any file citations.
            rows = db.execute("""
                SELECT r.record_json, s.id, s.commit_sha FROM version_reviews r
                LEFT JOIN repository_source_contexts c
                    ON c.session_id=r.session_id AND c.source_id=json_extract(r.record_json, '$.source_id')
                LEFT JOIN repository_snapshots s ON s.id=c.snapshot_id AND s.session_id=r.session_id
                WHERE r.session_id=? AND r.version_id=? ORDER BY r.created_at DESC,r.id
            """, (session_id, version_id))
            return [{**json.loads(record), "snapshot_id": snapshot_id, "commit_sha": commit}
                    for record, snapshot_id, commit in rows]

    async def create(self, session_id, version_id, body, key):
        version = await run_in_threadpool(self.store.session_version, session_id, version_id)
        scope = f"review:{session_id}:{version_id}"
        request = body.model_dump()
        saved = await run_in_threadpool(self.store.idempotent_response, scope, key, request)
        if saved is not None:
            return saved
        if session_id in self.running or len(self.running) >= self.backend.settings.agent_parallel:
            raise ServiceError(429, "REVIEW_BUSY", "Дождитесь завершения текущего ревью")
        self.running.add(session_id)
        started = monotonic()
        try:
            saved = await run_in_threadpool(self.store.idempotent_response, scope, key, request)
            if saved is not None:
                return saved
            record = await asyncio.wait_for(self.generate(session_id, version, body, key),
                                            self.backend.settings.agent_timeout_seconds)
            record["elapsed_ms"] = round((monotonic() - started) * 1000)
            return await run_in_threadpool(self.save, scope, key, request, record)
        except (asyncio.TimeoutError, TimeoutError) as error:
            raise ServiceError(504, "RUN_TIMEOUT", "Ревью не завершилось за отведённое время") from error
        except AgentError as error:
            raise ServiceError(503, error.code, str(error)) from error
        except RepositoryQuoteError as error:
            raise ServiceError(422, "REPOSITORY_REVIEW_QUOTE_INVALID",
                               f"Не удалось найти цитату «{error.snippet}» в одном файле. "
                               "Укажите нужный файл в описании задачи и повторите сверку.") from error
        except (ModelBehaviorError, ValueError) as error:
            raise ServiceError(422, "MODEL_OUTPUT_INVALID", "Ревью вернуло недостоверную ссылку или неверный формат") from error
        finally:
            self.running.remove(session_id)

    async def generate(self, session_id, version, body, key):
        model = BehavioralModel.model_validate(version["spec"])
        sources = {source.id: source for source in model.sources}
        context = None
        if body.snapshot_id:
            context = await run_in_threadpool(self.repositories.review_context, session_id, body.snapshot_id,
                                              version["id"], body.feature or model.name, key)
            source = Source.model_validate(context["source"])
            sources[source.id] = source
        mode = "impact" if body.feature else "review"
        payload = {
            "mode": mode, "feature": body.feature, "model": model.model_dump(mode="json"),
            "repository_sources": [context["source"]] if context else [],
        }
        for attempt in range(1, MAX_ATTEMPTS + 1):
            async with self.backend.semaphores["agent"]:
                draft = await review_model(payload)
            try:
                findings = [await self.finding(session_id, item, mode, model, sources) for item in draft.findings]
                break
            except ValueError as error:
                if attempt == MAX_ATTEMPTS:
                    raise
                payload["validation_feedback"] = str(error)
        return {
            "id": identifier("review"), "session_id": session_id, "version_id": version["id"],
            "spec_hash": version["spec_hash"], "created_at": now(), "mode": mode, "feature": body.feature,
            "snapshot_id": context["snapshot_id"] if context else None,
            "commit_sha": context["commit_sha"] if context else None,
            "source_id": context["source"]["id"] if context else None, "summary": draft.summary,
            "findings": findings, "model_calls": attempt,
        }

    async def finding(self, session_id, item, mode, model, sources):
        ids = {element.id for section in (model.requirements, model.variables, model.transitions, model.properties) for element in section}
        if item.source_id not in sources:
            raise ValueError(f"Неизвестный source_id {item.source_id!r}. Доступны: {', '.join(sources)}")
        if item.element_id is not None and item.element_id not in ids:
            raise ValueError(f"В модели нет элемента {item.element_id!r}. Укажи существующий id или null")
        source = sources[item.source_id]
        by_source = await run_in_threadpool(self.repositories.repositories.excerpt_ranges, session_id, [source.id])
        ranges = by_source.get(source.id)
        texts = [source.text] if ranges is None else [source.text[left:right] for left, right in ranges]
        stripped = item.quote.strip()
        if ranges is not None and stripped in source.text and not any(stripped in text for text in texts):
            raise RepositoryQuoteError(source.id, item.quote)
        quote = await run_in_threadpool(exact_quote, item.quote, texts)
        if not quote or not quote.strip():
            if ranges is not None:
                raise RepositoryQuoteError(source.id, item.quote)
            raise ValueError(f"В источнике {source.id} нет цитаты {item.quote[:200]!r}. Скопируй фрагмент дословно")
        ref = reference(source, quote, ranges)
        location = None
        if ranges is not None:
            try:
                location = await run_in_threadpool(self.repositories.locate_reference, session_id, ref.source_id, ref.start, ref.end)
            except ServiceError as error:
                if error.code == "REPOSITORY_REFERENCE_INVALID":
                    raise RepositoryQuoteError(source.id, item.quote) from error
                raise
        if mode == "impact" and item.kind == "impact" and location is None:
            raise ValueError(f"Изменение «{item.text[:120]}» должно цитировать код из repository_sources")
        return {**item.model_dump(), "quote": quote, "source_ref": ref.model_dump(), "location": location}

    def save(self, scope, key, request, record):
        with self.store.transaction(write=True) as db:
            self.store._session(db, record["session_id"])

            def action():
                db.execute("INSERT INTO version_reviews VALUES (?,?,?,?,?)",
                           (record["id"], record["session_id"], record["version_id"], record["created_at"], encode(record)))
                return record

            return self.store._idempotent(db, scope, key, request, action)

    def apply(self, session_id, version_id, review_id):
        with self.store.transaction() as db:
            row = db.execute("SELECT record_json FROM version_reviews WHERE id=? AND session_id=? AND version_id=?",
                             (review_id, session_id, version_id)).fetchone()
        if row is None:
            raise ServiceError(404, "NOT_FOUND", "Предложение не найдено")
        review = json.loads(row[0])
        if review["mode"] != "impact":
            raise ServiceError(422, "INVALID_REQUEST", "Применять можно только предложение новой функции")
        return self.backend.call("send_message", session_id=session_id, body={
            "text": review["feature"], "source_id": review["source_id"], "base_version_id": version_id,
            "impact_review_id": review_id,
        }, key=f"impact:{review_id}")


def create_reviews_router(store, repositories, backend):
    service = VersionReviews(store, repositories, backend)
    router = APIRouter(prefix="/api/sessions/{session_id}/versions/{version_id}/reviews", tags=["reviews"])
    errors = {code: {"model": ErrorResponse} for code in (404, 409, 422, 429, 503, 504)}

    @router.get("", responses=errors)
    def records(session_id: str, version_id: str):
        return service.records(session_id, version_id)

    @router.post("", status_code=201, responses=errors)
    async def create(session_id: str, version_id: str, body: ReviewRequest,
                     idempotency_key: str = Header(min_length=1, max_length=128)):
        return await service.create(session_id, version_id, body, idempotency_key)

    @router.post("/{review_id}/apply", status_code=202, response_model=Run, responses=errors)
    def apply(session_id: str, version_id: str, review_id: str):
        return service.apply(session_id, version_id, review_id)

    return router
