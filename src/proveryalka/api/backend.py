import asyncio
import logging
import json
import threading
from weakref import WeakValueDictionary
from fastapi.responses import StreamingResponse
from .analyst import last_impact_attempt, prepare_turn, run_analyst
from ..services import ServiceError

from ..checker import TLCChecker
from .artifacts import ArtifactAPI
from ..sources.documents import extract_document
from ..storage.sqlite import SQLiteBackend
from ..verification.checker import spec_hash, validate_report
from ..verification.contracts import VerificationReport, VerificationRequest

logger = logging.getLogger(__name__)

STATUS_TEXT = {
    "needs_clarification": "Нужны уточнения",
    "model_incomplete": "Модель пока неполная",
    "ready": "Модель готова к проверке",
    "limit_reached": "Достигнут лимит уточняющих раундов",
}
CANCELLED_MARK = {"role": "assistant", "content": json.dumps({"analyst_pending_cancelled": True})}


def render_turn(state):
    """Запасной текст хода, если аналитик не дал reply: только факты из сохранённого состояния."""
    analysis = state.analysis
    lines = [f"Объект: {analysis.subject}."] if getattr(analysis, "subject", None) else []
    lines.append(STATUS_TEXT.get(state.status, str(state.status)) + ".")
    lines += [f"Вопрос: {question.text}" for question in state.pending_questions]
    issues = getattr(analysis, "model_issues", None) or []
    if issues and state.status != "ready":
        lines.append("Не определено: " + ", ".join(issue.path for issue in issues[:5]))
    return "\n".join(lines)


class ApplicationBackend(SQLiteBackend):
    def __init__(self, store, settings, checker=None, analyst=None, explainer=None):
        super().__init__(store)
        self.checker = checker or TLCChecker(settings)
        self.artifacts = ArtifactAPI(store, settings.artifacts_path)
        self.loop = None
        self.tasks = {}
        self.cancellable = set()
        # FastAPI dispatches synchronous requests on separate threads. A decision to
        # retry or discard must still refer to the same turn when it is committed.
        self.turn_lock = threading.Lock()
        self._changes: WeakValueDictionary[str, asyncio.Event] = WeakValueDictionary()
        self.review_sessions = set()
        self.analyst = analyst or run_analyst
        self.explainer = explainer
        self.settings = settings
        self.store.max_pending_runs = settings.max_pending_runs
        self.closing = False

    async def start(self):
        self.loop = asyncio.get_running_loop()
        self.store.recover_runs()
        self.semaphores = {
            "agent": asyncio.Semaphore(self.settings.agent_parallel),
            "explain": asyncio.Semaphore(self.settings.agent_parallel),
            "check": asyncio.Semaphore(self.settings.check_parallel),
        }
        with self.store.transaction() as connection:
            stopped = [r[0] for r in connection.execute("SELECT run_id FROM runs WHERE state IN ('failed','cancelled')")]
        for run_id in stopped:
            self.store.finalize_events(run_id)

    def watch_run(self, run_id):
        """Subscribe before reading SQLite. All listeners share the next wakeup on this loop."""
        return self._changes.setdefault(run_id, asyncio.Event())

    def _notify(self, run_id):
        event = self._changes.pop(run_id, None)
        if event is not None:
            event.set()

    async def _publish(self, run_id, event_type, data):
        await asyncio.to_thread(self.store.event, run_id, event_type, data)
        self._notify(run_id)

    def schedule(self, run_id):
        if run_id not in self.tasks:
            self.tasks[run_id] = self.loop.create_task(self.execute(run_id))
            self.tasks[run_id].add_done_callback(lambda _: self.tasks.pop(run_id, None))

    async def execute(self, run_id):
        with self.store.transaction() as connection:
            row = self.store._run(connection, run_id)
        try:
            # A request to cancel can precede the task's first step. Never
            # cancel a coroutine before its finally block is installed.
            if row["state"] != "queued":
                return
            self.cancellable.add(run_id)
            async with self.semaphores[row["kind"]]:
                await self.execute_unbounded(run_id)
        except asyncio.CancelledError:
            # TLC's cancellation handler terminates child processes before returning here.
            self.cancellable.discard(run_id)
            await asyncio.to_thread(self.store.fail_run, run_id, "CANCELLED")
        finally:
            self.cancellable.discard(run_id)
            if row["kind"] == "agent":
                await asyncio.to_thread(self.release_cancelled_turn, row["session_id"], run_id)
            await asyncio.to_thread(self.store.finalize_events, run_id)
            self._notify(run_id)

    def release_cancelled_turn(self, session_id, run_id):
        """Явная отмена пользователем отказывается от незавершённого хода; сбой и остановка сервера его сохраняют."""
        from ..agent.dialogue import find_pending
        run = self.store.get_run(run_id)
        if run["state"] not in ("cancelling", "cancelled") or run["error_code"] != "CANCELLED":
            return
        from .file_dialogue import pending_file, marker
        with self.turn_lock:
            file_pending = pending_file(self.store, session_id, include_cancelled=True)
            if file_pending and file_pending["run_id"] == run_id:
                self.store.append_messages(session_id, [marker({"kind": "discarded", "turn_id": file_pending["turn_id"]})])
            pending = find_pending(self.store.history(session_id))
            if pending and pending.run_id == run_id:
                self.store.append_messages(session_id, [CANCELLED_MARK])

    def stop(self, run_id):
        self.checker.cancel(run_id)
        # A second cancel (or shutdown) must not interrupt cleanup.
        if run_id in self.cancellable:
            self.cancellable.remove(run_id)
            self.tasks[run_id].cancel()
        elif run_id not in self.tasks:
            self.store.finalize_events(run_id)
            self._notify(run_id)

    async def execute_unbounded(self, run_id):
        with self.store.transaction() as connection:
            row = self.store._run(connection, run_id)
        if row["kind"] == "agent":
            await self.execute_agent(run_id)
        elif row["kind"] == "explain":
            await self.execute_explain(run_id)
        else:
            await self.execute_check(run_id)

    async def execute_agent(self, run_id):
        row = await asyncio.to_thread(self.store.claim_run, run_id)
        if row is None:
            return
        self._notify(run_id)  # claim_run persisted the "started" activity.
        try:
            from ..agent.activity import observe_activity
            async def record_activity(phase, facts):
                await self._publish(run_id, "activity", {"phase": phase, **facts})
            with observe_activity(record_activity):
                await self.execute_agent_turn(run_id, row)
        except Exception as error:
            code = "RUN_TIMEOUT" if isinstance(error, (asyncio.TimeoutError, TimeoutError)) else getattr(error, "code", "AGENT_FAILED")
            logger.error("agent_failed run_id=%s session_id=%s code=%s",run_id,row["session_id"],code)
            await asyncio.to_thread(self.store.fail_run, run_id, code)

    async def execute_agent_turn(self, run_id, row):
        from ..agent.activity import activity
        from ..agent.dialogue import dialogue_message
        from .file_dialogue import discuss_file, pending_file

        sid = row["session_id"]
        body = json.loads(row["request_json"])
        body["source_key"] = body["run_id"] = run_id
        if body.get("file_context") or (body.get("retry_pending") and pending_file(self.store, sid)):
            context, text, reply = await asyncio.wait_for(
                discuss_file(self.store, sid, body), timeout=self.settings.agent_timeout_seconds,
            )
            await asyncio.to_thread(self.store.complete_agent, run_id, text, reply, version_id=context["version_id"])
            return

        if self.analyst is not run_analyst:
            previous_rows = await asyncio.to_thread(self.store.history_rows, sid)
            after = previous_rows[-1]["sequence"] if previous_rows else 0
        state = await asyncio.wait_for(self.analyst(self.store, sid, body), timeout=self.settings.agent_timeout_seconds)
        await activity("saving")
        text = getattr(state, "reply", None) or render_turn(state)
        reply = reply_id = None
        if self.analyst is run_analyst:
            reply = dialogue_message(state)
        else:
            # Custom analysts own their history. Link their existing answer.
            from .history import dialogue_entries
            entries = dialogue_entries(await asyncio.to_thread(self.store.history_rows, sid), render_turn)
            reply_id = next((e["id"] for e in reversed(entries) if e["kind"] == "assistant" and e["sequence"] > after), None)
        await asyncio.to_thread(self.store.complete_agent, run_id, text, reply, state=state, reply_id=reply_id)

    def stream(self, run_id, after):
        self.store.events(run_id, after)  # Validate before sending HTTP headers.
        async def generate():
            cursor = after
            while True:
                changed = self.watch_run(run_id)
                events = await asyncio.to_thread(self.store.events, run_id, cursor)
                for event in events:
                    cursor = event["event_id"]
                    yield f'id: {cursor}\nevent: {event["type"]}\ndata: {json.dumps(event,ensure_ascii=False)}\n\n'
                    if event["type"] == "run_finished":
                        return
                if events:
                    continue
                run = await asyncio.to_thread(self.store.get_run, run_id)
                if run["state"] in ("completed", "failed", "cancelled"):
                    terminal = await asyncio.to_thread(self.store.terminal_event_id, run_id)
                    if terminal is not None:
                        if terminal <= cursor:
                            return
                        continue  # Finalization raced the empty read. Drain the new events.
                try:
                    await asyncio.wait_for(changed.wait(), timeout=1)
                except asyncio.TimeoutError:
                    # Other processes have no local notifier. Recheck durable history.
                    yield ": keepalive\n\n"
        return StreamingResponse(generate(), media_type="text/event-stream", headers={"Cache-Control":"no-cache","X-Accel-Buffering":"no"})

    def remember_report(self, session_id, outcome):
        """Отчёт проверки в истории сессии: следующий ход аналитика получает его как verification_context."""
        try:
            self.store.append_messages(session_id, [{"role": "assistant", "content": json.dumps(
                {"analyst_verification": outcome.model_dump(mode="json")}, ensure_ascii=False)}])
        except Exception:
            # Отчёт и объяснение уже сохранены в runs, откуда их получит аналитик.
            logger.error("verification_history_failed session_id=%s check_id=%s", session_id, outcome.check_id)

    async def execute_check(self, run_id):
        row = await asyncio.to_thread(self.store.claim_run, run_id)
        if row is None:
            return
        try:
            await self._publish(run_id, "check_started", {"check_run_id":run_id,"version_id":row["version_id"]})
            request = VerificationRequest.model_validate_json(row["request_json"])
            result = await self.checker.run(request, run_id=run_id)
            try:
                # Общая проверка трасс и привязка related_requirements до сохранения.
                report = validate_report(request, VerificationReport.model_validate_json(result.report.model_dump_json()))
            except ValueError:
                logger.error("check_invalid_result run_id=%s", run_id)
                await asyncio.to_thread(self.store.fail_run, run_id, "INVALID_CHECKER_RESULT")
                return
            # Отчёт сохраняется до любого вызова LLM; сбой объяснения его не отменяет.
            if not await asyncio.to_thread(self.store.finish_check, run_id, report, result.directory is not None):
                return
            from ..agent.verification import VerificationOutcome
            outcome = VerificationOutcome(request=request, report=report, explanation=None, check_id=run_id)
            await asyncio.to_thread(self.remember_report, row["session_id"], outcome)
            await self._publish(run_id, "check_finished", {
                "check_run_id": run_id, "version_id": row["version_id"],
                "results": [{"property_id": r.property_id, "status": r.status, "conclusive": r.conclusive} for r in report.results],
            })
            if row["explain"] and report.executed:
                await asyncio.to_thread(self.queue_explanation, run_id)
        except Exception:
            logger.error("check_failed run_id=%s session_id=%s", run_id, row["session_id"])
            await asyncio.to_thread(self.store.fail_run, run_id, "CHECK_FAILED")

    def queue_explanation(self, check_run_id):
        try:
            run = self.store.create_explanation(check_run_id, "auto")
        except ServiceError as error:
            # Очередь заполнена или проверка отменена: отчёт сохранён, объяснение можно запросить позже.
            logger.warning("explanation_not_queued check_run_id=%s code=%s", check_run_id, error.code)
            return
        self.store.event(check_run_id, "explanation_queued", {"check_run_id": check_run_id, "explanation_run_id": run["run_id"]})
        self.loop.call_soon_threadsafe(self.schedule, run["run_id"])

    async def execute_explain(self, run_id):
        row = await asyncio.to_thread(self.store.claim_run, run_id)
        if row is None:
            return
        try:
            check = await asyncio.to_thread(self.store.check_record, row["parent_run_id"])
            # Объясняется отчёт неизменяемой проверенной версии, а не текущая модель диалога.
            request = VerificationRequest.model_validate_json(check["request_json"])
            report = VerificationReport.model_validate_json(check["result_json"])
            await self._publish(run_id, "explanation_started", {"check_run_id": check["run_id"], "version_id": check["version_id"]})
            explain = self.explainer
            if explain is None:
                from ..agent.verification import explain_saved_report as explain
            narrative = await asyncio.wait_for(explain(request, report), timeout=self.settings.agent_timeout_seconds)
            from ..agent.verification import VerificationOutcome
            # Повторная сверка: объяснение относится ровно к свойствам и шагам этого отчёта.
            outcome = VerificationOutcome(request=request, report=report, explanation=narrative, check_id=check["run_id"])
            data = outcome.explanation.model_dump(mode="json")
            if not await asyncio.to_thread(self.store.finish_explanation, run_id, json.dumps(data, ensure_ascii=False)):
                return
            await asyncio.to_thread(self.remember_report, row["session_id"], outcome)
            await self._publish(run_id, "explanation_ready", {"check_run_id": check["run_id"], "version_id": check["version_id"], "narrative": data})
        except Exception as error:
            code = "RUN_TIMEOUT" if isinstance(error, (asyncio.TimeoutError, TimeoutError)) else getattr(error, "code", "EXPLANATION_FAILED")
            logger.error("explanation_failed run_id=%s code=%s", run_id, code)
            await asyncio.to_thread(self.store.fail_run, run_id, code)

    async def close(self):
        # Stop the actual tool before waiting for persistence and loop shutdown.
        self.closing = True
        await asyncio.sleep(0)  # Drain schedule callbacks for requests already accepted.
        for run_id in list(self.tasks):
            # Не пользовательская отмена: незавершённый ход остаётся доступным для повтора.
            self.store.request_cancel(run_id, "SERVER_SHUTDOWN")
            self.stop(run_id)
        if self.tasks:
            await asyncio.gather(*list(self.tasks.values()), return_exceptions=True)

    def dialogue_items(self, session_id, repair=False):
        from ..agent.dialogue import find_dialogue, find_pending
        items = self.store.history(session_id)
        try:
            state = find_dialogue(items)
        except ValueError as error:
            raise ServiceError(409, "DIALOGUE_FORMAT", "The session uses an old dialogue format; start a new session") from error
        pending = find_pending(items)
        if pending is not None and pending.run_id is not None:
            run = self.store.get_run(pending.run_id)
            # Отмена могла прийти, пока ход ещё записывался: такой ход больше не блокирует диалог.
            if run["state"] == "cancelled" and run["error_code"] == "CANCELLED" and self.store.active_agent_run(session_id) is None:
                if repair:
                    self.store.append_messages(session_id, [CANCELLED_MARK])
                pending = None
        return state, pending

    def get_dialogue(self, session_id):
        state, pending = self.dialogue_items(session_id)
        from .history import dialogue_entries
        from .file_dialogue import pending_file
        file_pending = pending_file(self.store, session_id)
        view = {"session_id": session_id, "status": "not_started",
                "entries": dialogue_entries(self.store.history_rows(session_id), render_turn)}
        if state is not None:
            behavior = state.analysis.behavior
            model = None
            if behavior is not None:
                model = self.store.analyst_version(session_id, spec_hash(behavior))
                if state.base_version_id:
                    version = self.store.session_version(session_id, state.base_version_id)
                    if version["spec_hash"] == spec_hash(behavior):
                        model = {name: version[name] for name in ("model_id", "number", "spec_hash")}
                        model["version_id"] = version["id"]
            view.update(
                status=state.status, round=state.round, max_rounds=state.max_rounds, reply=state.reply,
                requirements=[{"code": f"R{index}", **item.model_dump(mode="json")} for index, item in enumerate(state.analysis.requirements, 1)],
                questions=[item.model_dump(mode="json") for item in state.questions],
                open_question_ids=[item.id for item in state.pending_questions],
                corrections=[item.model_dump(mode="json") for item in state.corrections],
                analysis=state.analysis.model_dump(mode="json"),
                model=model,
            )
        # Explicit cancellation may be durable even if the server stopped
        # before the corresponding history marker was written.
        for entry in view["entries"]:
            if entry.get("status") != "pending":
                continue
            if entry.get("file_context"):
                current = file_pending and entry["id"] == file_pending["turn_id"]
            else:
                current = pending and entry.get("source_id") == pending.source.id
            if not current:
                entry["status"] = "discarded"
        if pending is not None:
            run = self.store.get_run(pending.run_id) if pending.run_id else None
            view["pending"] = {"source_id": pending.source.id, "text": pending.source.text, "question_id": pending.question_id,
                               "run_id": pending.run_id, "run_state": run["state"] if run else None}
        elif file_pending:
            run = self.store.get_run(file_pending["run_id"])
            view["pending"] = {"source_id": "file:" + file_pending["turn_id"], "text": file_pending["text"], "question_id": None,
                               "run_id": run["run_id"], "run_state": run["state"], "file_context": file_pending["file_context"]}
        return view

    def send_message(self, session_id, body, key):
        text = body.get("text")
        if text is not None and (not text.strip() or len(text) > self.settings.max_input_chars):
            raise ServiceError(422, "INPUT_LIMIT", "Message is empty or exceeds configured input limit")
        if replay := self.store.idempotent_response(f"agent:{session_id}", key, body):
            review_id = body.get("impact_review_id")
            if not review_id or self.store.get_run(replay["run_id"])["state"] not in ("failed", "cancelled"):
                return replay
            # /apply has a server-generated key per proposal. A new attempt starts
            # only after explicit cancellation or discard, never on a lost response.
            run_id, discarded = last_impact_attempt(self.store.history(session_id), review_id)
            last = self.store.get_run(run_id or replay["run_id"])
            if not discarded and not (last["state"] == "cancelled" and last["error_code"] == "CANCELLED"):
                return last
            key = f"{key}:{last['run_id']}"
        if self.store.active_agent_run(session_id) is not None:
            raise ServiceError(409, "SESSION_BUSY", "An agent run is already active in this session")
        state, pending = self.dialogue_items(session_id, repair=True)
        base_version = None
        if body.get("base_version_id"):
            base_version = self.store.session_version(session_id, body["base_version_id"])
        same_branch = (state is not None and (base_version is None or state.base_version_id == base_version["id"]
                       or (state.analysis.behavior is not None and spec_hash(state.analysis.behavior) == base_version["spec_hash"])))
        question_id = body.get("question_id")
        if question_id and (not same_branch or all(question.id != question_id for question in state.pending_questions)):
            raise ServiceError(422, "UNKNOWN_QUESTION", "question_id is not an open question of the selected version")
        from .file_dialogue import marker, pending_file, resolve_file
        if pending_file(self.store, session_id):
            raise ServiceError(409, "PENDING_MESSAGE", "Retry or discard the unfinished file discussion")
        source = None
        if body.get("file_context"):
            if pending is not None:
                raise ServiceError(409, "PENDING_MESSAGE", "Finish the pending business message first")
            context, _ = resolve_file(self.store, session_id, body["file_context"])
            def file_input(run_id):
                return [marker({"kind": "user", "turn_id": run_id, "run_id": run_id, "text": text, "file_context": context})]
            return self._enqueue(session_id, body, key, file_input)
        elif pending is not None:
            if (body.get("source_id") is not None or pending.source.text != text
                    or body.get("question_id") != pending.question_id or body.get("base_version_id") != pending.base_version_id):
                raise ServiceError(409, "PENDING_MESSAGE", "Retry or discard the unfinished message before sending a new one")
        elif same_branch and state.status == "limit_reached":
            raise ServiceError(409, "CLARIFICATION_LIMIT", "The clarification round limit is reached; start a new session")
        elif body.get("source_id") is not None:
            existing_sources = [source.id for source in state.sources] if same_branch else [
                source["id"] for source in (base_version["spec"]["sources"] if base_version else [])
            ]
            if body["source_id"] in existing_sources and text is None:
                raise ServiceError(409, "SOURCE_ALREADY_ANALYZED", "This source is already in the dialogue")
            source = self.store.get_source(session_id, body["source_id"])
        # A custom analyst owns its own history. The built-in analyst resumes
        # the turn persisted atomically with the run, even after a restart.
        if self.analyst is not run_analyst:
            return self._enqueue(session_id, body, key)
        turn = pending or prepare_turn(self.store, session_id, body, state, base_version, source)
        return self._enqueue(session_id, body, key, lambda rid: turn.model_copy(update={"run_id": rid}).messages(retry=bool(pending)))

    def _enqueue(self, session_id, body, key, input_items=None):
        run = self.store.create_agent_run(session_id, body, key, input_items=input_items)
        self.loop.call_soon_threadsafe(self.schedule, run["run_id"])
        return run

    def retry_pending(self, session_id, key):
        body = {"retry_pending": True}
        if replay := self.store.idempotent_response(f"agent:{session_id}", key, body):
            return replay
        if self.store.active_agent_run(session_id) is not None:
            raise ServiceError(409, "SESSION_BUSY", "An agent run is already active in this session")
        _, pending = self.dialogue_items(session_id, repair=True)
        if pending:
            return self._enqueue(session_id, body, key, lambda rid: pending.model_copy(update={"run_id": rid}).messages(retry=True))
        from .file_dialogue import marker, pending_file
        file = pending_file(self.store, session_id)
        if not file:
            raise ServiceError(409, "NO_PENDING", "There is no unfinished message to retry")
        return self._enqueue(session_id, body, key, lambda rid: [marker({"kind": "retry", "turn_id": file["turn_id"], "run_id": rid})])

    def discard_pending(self, session_id):
        if self.store.active_agent_run(session_id) is not None:
            raise ServiceError(409, "SESSION_BUSY", "Cancel the active agent run first")
        _, pending = self.dialogue_items(session_id, repair=True)
        if pending is not None:
            self.store.append_messages(session_id, [CANCELLED_MARK])
        from .file_dialogue import pending_file, marker
        file_pending = pending_file(self.store, session_id)
        if file_pending: self.store.append_messages(session_id, [marker({"kind": "discarded", "turn_id": file_pending["turn_id"]})])
        return self.get_dialogue(session_id)

    def create_document(self, session_id, filename, data, key, charset=None):
        text, document = extract_document(filename, data, self.settings.max_document_bytes, self.settings.max_input_chars, charset=charset)
        return self.store.create_document(session_id, document, text, key, charset=charset)

    def create_session_from_document(self, title, filename, data, key, charset=None):
        text, document = extract_document(filename, data, self.settings.max_document_bytes, self.settings.max_input_chars, charset=charset)
        return self.store.create_session_from_document(title, document, text, key, charset=charset)

    def call(self, operation, **arguments):
        if operation == "delete_session":
            if arguments["session_id"] in self.review_sessions:
                raise ServiceError(409, "SESSION_DELETE_BUSY", "Wait for the review to finish before deleting the chat")
            from ..codegen.sandbox import remove_job
            checks, workspaces = self.store.delete_session(finishing_runs=tuple(self.tasks.copy()), **arguments)
            for run_id in checks:
                self.artifacts.remove_artifacts(run_id)
            for name in workspaces:
                directory = self.settings.artifacts_path / "coding_workspaces" / name
                if directory.name == name and name.startswith("cs_") and directory.is_dir() and not directory.is_symlink():
                    remove_job(directory)
            return None
        if operation in ("send_message", "create_check", "create_explanation", "retry_pending") and self.closing:
            raise ServiceError(503, "SHUTTING_DOWN", "Server is shutting down")
        if operation == "cancel_run":
            run = self.store.request_cancel(**arguments)
            if run["state"] == "cancelling":
                self.loop.call_soon_threadsafe(self.stop, run["run_id"])
            return run
        if operation in ("send_message", "retry_pending", "discard_pending"):
            with self.turn_lock:
                return getattr(self, operation)(**arguments)
        if operation in ("get_dialogue", "create_document", "create_session_from_document"):
            return getattr(self, operation)(**arguments)
        if operation == "events":
            return self.stream(**arguments)
        if operation == "agent_runs":
            from .agent_trace import agent_runs
            return agent_runs(self.store, render_turn=render_turn, **arguments)
        if operation in ("list_artifacts", "get_artifact"):
            return getattr(self.artifacts, operation)(**arguments)
        if operation in ("create_check", "create_explanation"):
            run = getattr(self.store, operation)(**arguments)
            self.loop.call_soon_threadsafe(self.schedule, run["run_id"])
            return run
        if operation in ("get_run", "get_check", "version_checks", "list_checks"):
            return getattr(self.store, operation)(**arguments)
        return super().call(operation, **arguments)
