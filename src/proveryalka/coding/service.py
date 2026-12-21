"""Оркестратор интерактивных кодинг-сессий (WS3): Spec Bundle + Workspace + Sandbox + Ledger + Judge + PR Publisher v2."""
from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..services import ServiceError
from ..sources.repositories.publish import PullRequestSpec, Publisher, render_verification_pr_body
from ..specs import ConformanceService, SpecBundleService
from ..storage.sqlite import encode, now
from .builtin_runner import BuiltinAgentRunner
from .ledger import CommandReceipt, EnvLimitation, VerificationLedger, compute_tree_hash, compute_workspace_diff
from .opencode_runner import OpenCodeRunner
from .runner import BYKModelConfig, CodingEvent, CodingTurnRequest
from .sandbox import SandboxProvider, create_sandbox_provider, detect_stack

TERMINAL_TURN = frozenset({"completed", "failed", "cancelled"})


class CodingService:
    def __init__(
        self,
        store,
        *,
        workspaces_root: Path,
        bundles: SpecBundleService | None = None,
        conformance: ConformanceService | None = None,
        sandbox_provider: SandboxProvider | None = None,
        judge=None,
        runners: dict[str, Any] | None = None,
        publisher_factory=Publisher,
    ):
        self.store = store
        self.workspaces_root = Path(workspaces_root)
        self.bundles = bundles or SpecBundleService(store)
        self.conformance = conformance or ConformanceService(store, self.bundles)
        self.sandbox_provider = sandbox_provider or create_sandbox_provider()
        self.judge = judge
        self.runners = runners or {
            BuiltinAgentRunner.name: BuiltinAgentRunner(),
            OpenCodeRunner.name: OpenCodeRunner(),
        }
        self.publisher_factory = publisher_factory
        self._tasks: dict[str, asyncio.Task] = {}
        self._stops: dict[str, asyncio.Event] = {}

    async def start(self) -> None:
        with self.store.transaction(write=True) as conn:
            conn.execute(
                "UPDATE coding_turns SET status='failed', error_code='SERVER_RESTARTED', "
                "error_message='Сервер перезапущен во время выполнения хода.', finished_at=? "
                "WHERE status IN ('queued','running')",
                (now(),),
            )

    async def close(self) -> None:
        for ev in list(self._stops.values()):
            ev.set()
        for task in list(self._tasks.values()):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        self._tasks.clear()
        self._stops.clear()

    def _base_dir(self, session_root: Path) -> Path:
        return session_root / "base"

    def _workspace_dir(self, session_root: Path) -> Path:
        return session_root / "workspace"

    def _spec_dir(self, session_root: Path) -> Path:
        return session_root / "spec"

    def _load_base_files(self, session_root: Path) -> dict[str, bytes]:
        base = self._base_dir(session_root)
        if not base.exists():
            return {}
        files: dict[str, bytes] = {}
        for p in sorted(base.rglob("*")):
            if p.is_file() and not p.is_symlink():
                files[p.relative_to(base).as_posix()] = p.read_bytes()
        return files

    def create_session(
        self,
        session_id: str,
        *,
        model_id: str,
        version_number: int,
        snapshot_id: str | None = None,
        target_stack: str | None = None,
        runner_name: str = BuiltinAgentRunner.name,
        remote_url: str | None = None,
    ) -> dict[str, Any]:
        if runner_name not in self.runners:
            raise ServiceError(422, "UNKNOWN_RUNNER", f"Неизвестный кодинг-раннер: {runner_name}")
        bundle = self.bundles.build_bundle(model_id, version_number)
        if bundle.version["session_id"] != session_id:
            raise ServiceError(404, "NOT_FOUND", "Model version does not belong to this session")

        base_files: dict[str, bytes] = {}
        snapshot_meta: dict[str, Any] = {}
        if snapshot_id:
            with self.store.transaction() as conn:
                snap = conn.execute(
                    "SELECT * FROM repository_snapshots WHERE id=? AND session_id=?",
                    (snapshot_id, session_id),
                ).fetchone()
                if snap is None:
                    raise ServiceError(404, "SNAPSHOT_NOT_FOUND", "Repository snapshot not found in session")
                snapshot_meta = {
                    "snapshot_id": snap["id"],
                    "remote_url": snap["remote_url"],
                    "ref": snap["ref"],
                    "commit_sha": snap["commit_sha"],
                }
                rows = conn.execute(
                    "SELECT path,content FROM repository_files WHERE snapshot_id=? ORDER BY path",
                    (snapshot_id,),
                ).fetchall()
                for r in rows:
                    base_files[r["path"]] = r["content"].encode("utf-8") if isinstance(r["content"], str) else bytes(r["content"])

        resolved_stack = detect_stack(base_files.keys(), hint=target_stack)
        coding_session_id = "cs_" + uuid4().hex
        root = self.workspaces_root / coding_session_id
        ws_dir = self._workspace_dir(root)
        base_dir = self._base_dir(root)
        spec_dir = self._spec_dir(root)
        ws_dir.mkdir(parents=True, exist_ok=True)
        base_dir.mkdir(parents=True, exist_ok=True)

        for rel, data in base_files.items():
            for target_root in (ws_dir, base_dir):
                dest = target_root / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)

        # В /spec песочницы кладём SPEC.md, модель, TLA+, TLC и регрессии, но НЕ oracle/conformance.json
        # (host-driven оракул держит эталон и динамические кейсы строго на хосте!).
        self.bundles.materialize(bundle, spec_dir, readonly=True, include_oracle=False)

        tree_hash = compute_tree_hash(ws_dir)
        timestamp = now()
        metadata = {
            "remote_url": remote_url or snapshot_meta.get("remote_url"),
            "base_commit_sha": snapshot_meta.get("commit_sha"),
            "base_ref": snapshot_meta.get("ref"),
            "target_stack_hint": target_stack,
            "receipts": [],
            "limitations": [],
        }

        with self.store.transaction(write=True) as conn:
            conn.execute(
                """INSERT INTO coding_sessions(
                    coding_session_id, session_id, model_id, version_id, version_number,
                    spec_hash, bundle_hash, snapshot_id, target_stack, runner_name,
                    workspace_dir, workspace_tree_hash, status, branch, pr_url, pr_number,
                    latest_conformance_run_id, latest_judge_run_id, metadata_json, created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'ready',NULL,NULL,NULL,NULL,NULL,?,?,?)""",
                (
                    coding_session_id, session_id, bundle.model_ref["model_id"], bundle.model_ref["version_id"],
                    bundle.model_ref["version_number"], bundle.model_ref["spec_hash"], bundle.bundle_hash,
                    snapshot_id, resolved_stack, runner_name, str(root), tree_hash,
                    encode(metadata), timestamp, timestamp,
                ),
            )
        return self.get_session(coding_session_id)

    def _row_raw(self, coding_session_id: str) -> dict[str, Any]:
        with self.store.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM coding_sessions WHERE coding_session_id=?", (coding_session_id,)
            ).fetchone()
            if row is None:
                raise ServiceError(404, "NOT_FOUND", "Coding session not found")
            return dict(row)

    def list_sessions(self, session_id: str) -> list[dict[str, Any]]:
        with self.store.transaction() as conn:
            self.store._session(conn, session_id)
            rows = conn.execute(
                "SELECT coding_session_id FROM coding_sessions WHERE session_id=? ORDER BY created_at DESC",
                (session_id,),
            ).fetchall()
        return [self.get_session(r["coding_session_id"]) for r in rows]

    def get_session(self, coding_session_id: str) -> dict[str, Any]:
        row = self._row_raw(coding_session_id)
        root = Path(row["workspace_dir"])
        ws_dir = self._workspace_dir(root)
        metadata = json.loads(row["metadata_json"])
        base_files = self._load_base_files(root)
        _, diff_stat, _ = compute_workspace_diff(base_files, ws_dir)
        current_tree = compute_tree_hash(ws_dir)

        bundle = self.bundles.build_bundle(row["model_id"], row["version_number"])
        receipts = [CommandReceipt.model_validate(r) for r in metadata.get("receipts", [])]
        limitations = [EnvLimitation.model_validate(item) for item in metadata.get("limitations", [])]
        ledger = VerificationLedger(current_tree, receipts=receipts, limitations=limitations)
        ledger.mark_tree_changed(current_tree)

        conformance_run = (
            self.conformance.get_run(row["latest_conformance_run_id"])
            if row["latest_conformance_run_id"]
            else None
        )
        judge_report = (
            self.judge.get_run(row["latest_judge_run_id"])
            if (self.judge is not None and row["latest_judge_run_id"])
            else None
        )
        with self.store.transaction() as conn:
            turn_rows = conn.execute(
                "SELECT * FROM coding_turns WHERE coding_session_id=? ORDER BY created_at ASC",
                (coding_session_id,),
            ).fetchall()

        turns = []
        for tr in turn_rows:
            turns.append({
                "turn_id": tr["turn_id"],
                "status": tr["status"],
                "user_message": tr["user_message"],
                "assistant_reply": tr["assistant_reply"],
                "error_code": tr["error_code"],
                "error_message": tr["error_message"],
                "workspace_tree_hash": tr["workspace_tree_hash"],
                "diff_stat": json.loads(tr["diff_stat_json"]) if tr["diff_stat_json"] else None,
                "conformance_run_id": tr["conformance_run_id"],
                "judge_run_id": tr["judge_run_id"],
                "created_at": tr["created_at"],
                "started_at": tr["started_at"],
                "finished_at": tr["finished_at"],
            })

        sandbox_ok = bool(metadata.get("last_sandbox_capabilities", {}).get("available", True))
        verification_summary = ledger.summary(
            tlc_summary=bundle.manifest["tlc_summary"],
            conformance_run=conformance_run,
            sandbox_available=sandbox_ok,
        )

        return {
            "coding_session_id": row["coding_session_id"],
            "session_id": row["session_id"],
            "model_ref": {
                "model_id": row["model_id"],
                "version_number": row["version_number"],
                "version_id": row["version_id"],
                "spec_hash": row["spec_hash"],
            },
            "bundle_hash": row["bundle_hash"],
            "snapshot_id": row["snapshot_id"],
            "target_stack": row["target_stack"],
            "runner_name": row["runner_name"],
            "workspace_tree_hash": current_tree,
            "status": row["status"],
            "branch": row["branch"],
            "pr_url": row["pr_url"],
            "pr_number": row["pr_number"],
            "remote_url": metadata.get("remote_url"),
            "base_commit_sha": metadata.get("base_commit_sha"),
            "diff_stat": diff_stat,
            "receipts": [r.model_dump(mode="json") for r in ledger.receipts],
            "limitations": [lim.model_dump(mode="json") for lim in ledger.limitations],
            "verification_summary": verification_summary,
            "sandbox_capabilities": metadata.get("last_sandbox_capabilities"),
            "latest_conformance": conformance_run,
            "latest_judge": judge_report,
            "turns": turns,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def get_diff(self, coding_session_id: str) -> dict[str, Any]:
        row = self._row_raw(coding_session_id)
        root = Path(row["workspace_dir"])
        diff_text, stat, _ = compute_workspace_diff(self._load_base_files(root), self._workspace_dir(root))
        return {"coding_session_id": coding_session_id, "diff": diff_text, "stat": stat}

    def read_workspace_file(self, coding_session_id: str, rel_path: str) -> dict[str, Any]:
        row = self._row_raw(coding_session_id)
        ws_dir = self._workspace_dir(Path(row["workspace_dir"])).resolve()
        from ..sources.repositories.policy import safe_path
        safe_rel = safe_path(rel_path)
        target = (ws_dir / safe_rel).resolve()
        if not target.is_relative_to(ws_dir) or not target.is_file():
            raise ServiceError(404, "FILE_NOT_FOUND", f"File not found: {rel_path}")
        return {"path": safe_rel, "content": target.read_text(encoding="utf-8", errors="replace")}

    def _emit_event_sync(self, turn_id: str, event: CodingEvent) -> int:
        with self.store.transaction(write=True) as conn:
            cur = conn.execute(
                "INSERT INTO coding_events(turn_id, event_type, data_json, created_at) VALUES (?,?,?,?)",
                (turn_id, event.event_type, encode(event.data), now()),
            )
            return int(cur.lastrowid)

    def start_turn(
        self,
        coding_session_id: str,
        *,
        user_message: str,
        llm_config: BYKModelConfig | None = None,
        max_steps: int = 30,
        timeout_seconds: float = 480.0,
    ) -> dict[str, Any]:
        row = self._row_raw(coding_session_id)
        with self.store.transaction(write=True) as conn:
            busy = conn.execute(
                "SELECT 1 FROM coding_turns WHERE coding_session_id=? AND status IN ('queued','running')",
                (coding_session_id,),
            ).fetchone()
            if busy is not None:
                raise ServiceError(409, "CODING_TURN_BUSY", "В этой кодинг-сессии уже выполняется ход; дождитесь завершения или отмените его.")
            turn_id = "cturn_" + uuid4().hex
            ts = now()
            conn.execute(
                """INSERT INTO coding_turns(
                    turn_id, coding_session_id, session_id, status, user_message, created_at
                ) VALUES (?,?,?,'queued',?,?)""",
                (turn_id, coding_session_id, row["session_id"], user_message, ts),
            )
            conn.execute(
                "UPDATE coding_sessions SET status='running', updated_at=? WHERE coding_session_id=?",
                (ts, coding_session_id),
            )

        stop = asyncio.Event()
        self._stops[turn_id] = stop
        task = asyncio.create_task(
            self._run_turn_bg(
                coding_session_id,
                turn_id,
                user_message=user_message,
                llm_config=llm_config,
                max_steps=max_steps,
                timeout_seconds=timeout_seconds,
                stop=stop,
            )
        )
        self._tasks[turn_id] = task
        task.add_done_callback(lambda _t, tid=turn_id: (self._tasks.pop(tid, None), self._stops.pop(tid, None)))
        return {"turn_id": turn_id, "coding_session_id": coding_session_id, "status": "queued", "created_at": ts}

    async def _run_turn_bg(
        self,
        coding_session_id: str,
        turn_id: str,
        *,
        user_message: str,
        llm_config: BYKModelConfig | None,
        max_steps: int,
        timeout_seconds: float,
        stop: asyncio.Event,
    ) -> None:
        row = self._row_raw(coding_session_id)
        root = Path(row["workspace_dir"])
        ws_dir = self._workspace_dir(root)
        spec_dir = self._spec_dir(root)
        metadata = json.loads(row["metadata_json"])
        bundle = self.bundles.build_bundle(row["model_id"], row["version_number"])
        runner = self.runners[row["runner_name"]]

        with self.store.transaction(write=True) as conn:
            conn.execute("UPDATE coding_turns SET status='running', started_at=? WHERE turn_id=?", (now(), turn_id))
            prior_rows = conn.execute(
                "SELECT user_message, assistant_reply FROM coding_turns "
                "WHERE coding_session_id=? AND status='completed' AND turn_id!=? ORDER BY created_at ASC",
                (coding_session_id, turn_id),
            ).fetchall()
        prior_turns = [{"user_message": r["user_message"], "assistant_reply": r["assistant_reply"] or ""} for r in prior_rows]

        async def emit(ev: CodingEvent) -> None:
            await asyncio.to_thread(self._emit_event_sync, turn_id, ev)

        await emit(CodingEvent("turn_started", {"turn_id": turn_id, "coding_session_id": coding_session_id, "runner": runner.name}))

        receipts = [CommandReceipt.model_validate(r) for r in metadata.get("receipts", [])]
        limitations = [EnvLimitation.model_validate(item) for item in metadata.get("limitations", [])]
        ledger = VerificationLedger(compute_tree_hash(ws_dir), receipts=receipts, limitations=limitations)
        workspace = await self.sandbox_provider.open_workspace(
            workspace_dir=ws_dir,
            spec_dir=spec_dir,
            stack=row["target_stack"],
            session_id=coding_session_id,
        )
        metadata["last_sandbox_capabilities"] = workspace.capabilities.to_dict()
        await emit(CodingEvent("sandbox_ready", workspace.capabilities.to_dict()))

        try:
            turn_req = CodingTurnRequest(
                coding_session_id=coding_session_id,
                turn_id=turn_id,
                user_message=user_message,
                prior_turns=prior_turns,
                target_stack=row["target_stack"],
                has_repo_snapshot=bool(row["snapshot_id"]),
                llm_config=llm_config,
                max_steps=max_steps,
                timeout_seconds=timeout_seconds,
            )
            result = await runner.run_turn(
                turn_req,
                bundle=bundle,
                workspace=workspace,
                conformance_service=self.conformance,
                ledger=ledger,
                emit=emit,
                stop=stop,
            )
            new_tree = compute_tree_hash(ws_dir)
            ledger.mark_tree_changed(new_tree)
            _, diff_stat, _ = compute_workspace_diff(self._load_base_files(root), ws_dir)
            metadata["receipts"] = [r.model_dump(mode="json") for r in ledger.receipts]
            metadata["limitations"] = [lim.model_dump(mode="json") for lim in ledger.limitations]
            metadata["last_model_label"] = result.model_label
            conf_id = result.conformance_run["conformance_run_id"] if result.conformance_run else row["latest_conformance_run_id"]

            finished = now()
            finished_event_data = encode({
                "turn_id": turn_id,
                "status": "completed",
                "workspace_tree_hash": new_tree,
                "changed_files": diff_stat["changed_files"],
                "conformance_run_id": conf_id,
            })
            with self.store.transaction(write=True) as conn:
                conn.execute(
                    "INSERT INTO coding_events(turn_id, event_type, data_json, created_at) VALUES (?,?,?,?)",
                    (turn_id, "turn_finished", finished_event_data, finished),
                )
                conn.execute(
                    """UPDATE coding_turns SET status='completed', assistant_reply=?, workspace_tree_hash=?,
                       diff_stat_json=?, receipts_json=?, limitations_json=?, conformance_run_id=?, finished_at=?
                       WHERE turn_id=?""",
                    (
                        result.assistant_reply, new_tree, encode(diff_stat),
                        encode(metadata["receipts"]), encode(metadata["limitations"]),
                        result.conformance_run["conformance_run_id"] if result.conformance_run else None,
                        finished, turn_id,
                    ),
                )
                conn.execute(
                    """UPDATE coding_sessions SET status='ready', workspace_tree_hash=?,
                       latest_conformance_run_id=?, metadata_json=?, updated_at=? WHERE coding_session_id=?""",
                    (new_tree, conf_id, encode(metadata), finished, coding_session_id),
                )
        except asyncio.CancelledError:
            finished = now()
            with self.store.transaction(write=True) as conn:
                conn.execute(
                    "INSERT INTO coding_events(turn_id, event_type, data_json, created_at) VALUES (?,?,?,?)",
                    (turn_id, "turn_finished", encode({"turn_id": turn_id, "status": "cancelled"}), finished),
                )
                conn.execute(
                    "UPDATE coding_turns SET status='cancelled', error_code='CANCELLED', error_message='Ход отменён пользователем.', finished_at=? WHERE turn_id=?",
                    (finished, turn_id),
                )
                conn.execute(
                    "UPDATE coding_sessions SET status='ready', metadata_json=?, updated_at=? WHERE coding_session_id=?",
                    (encode(metadata), finished, coding_session_id),
                )
        except ServiceError as err:
            finished = now()
            with self.store.transaction(write=True) as conn:
                conn.execute(
                    "INSERT INTO coding_events(turn_id, event_type, data_json, created_at) VALUES (?,?,?,?)",
                    (turn_id, "turn_finished", encode({"turn_id": turn_id, "status": "failed", "error_code": err.code, "message": err.message}), finished),
                )
                conn.execute(
                    "UPDATE coding_turns SET status='failed', error_code=?, error_message=?, finished_at=? WHERE turn_id=?",
                    (err.code, err.message, finished, turn_id),
                )
                conn.execute(
                    "UPDATE coding_sessions SET status='ready', metadata_json=?, updated_at=? WHERE coding_session_id=?",
                    (encode(metadata), finished, coding_session_id),
                )
        except Exception as err:
            finished = now()
            with self.store.transaction(write=True) as conn:
                conn.execute(
                    "INSERT INTO coding_events(turn_id, event_type, data_json, created_at) VALUES (?,?,?,?)",
                    (turn_id, "turn_finished", encode({"turn_id": turn_id, "status": "failed", "error_code": "CODING_AGENT_ERROR", "message": str(err)[:300]}), finished),
                )
                conn.execute(
                    "UPDATE coding_turns SET status='failed', error_code='CODING_AGENT_ERROR', error_message=?, finished_at=? WHERE turn_id=?",
                    (str(err)[:500], finished, turn_id),
                )
                conn.execute(
                    "UPDATE coding_sessions SET status='ready', metadata_json=?, updated_at=? WHERE coding_session_id=?",
                    (encode(metadata), finished, coding_session_id),
                )
        finally:
            await workspace.close()

    def cancel_turn(self, coding_session_id: str, turn_id: str) -> dict[str, Any]:
        with self.store.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM coding_turns WHERE turn_id=? AND coding_session_id=?",
                (turn_id, coding_session_id),
            ).fetchone()
            if row is None:
                raise ServiceError(404, "NOT_FOUND", "Coding turn not found")
        stop = self._stops.get(turn_id)
        if stop is not None:
            stop.set()
        return {"turn_id": turn_id, "cancel_requested": True, "status": row["status"]}

    def get_turn_events(self, coding_session_id: str, turn_id: str, after: int = 0) -> tuple[list[dict[str, Any]], str]:
        with self.store.transaction() as conn:
            turn = conn.execute(
                "SELECT status FROM coding_turns WHERE turn_id=? AND coding_session_id=?",
                (turn_id, coding_session_id),
            ).fetchone()
            if turn is None:
                raise ServiceError(404, "NOT_FOUND", "Coding turn not found")
            rows = conn.execute(
                "SELECT id, event_type, data_json, created_at FROM coding_events WHERE turn_id=? AND id>? ORDER BY id ASC",
                (turn_id, after),
            ).fetchall()
        events = [
            {"id": r["id"], "type": r["event_type"], "data": json.loads(r["data_json"]), "created_at": r["created_at"]}
            for r in rows
        ]
        return events, turn["status"]

    async def run_conformance_for_session(
        self,
        coding_session_id: str,
        *,
        driver_command: list[str],
        include_dynamic_cases: int = 30,
        timeout_seconds: float = 120.0,
        expected_model_ref: dict[str, Any] | None = None,
        expected_conformance_sha256: str | None = None,
    ) -> dict[str, Any]:
        row = self._row_raw(coding_session_id)
        bundle = self.bundles.build_bundle(row["model_id"], row["version_number"])
        if expected_model_ref and expected_model_ref != bundle.model_ref:
            raise ServiceError(409, "MODEL_REF_MISMATCH", "Coding session belongs to a different model version")
        if expected_conformance_sha256 and expected_conformance_sha256 != bundle.conformance_sha256:
            raise ServiceError(409, "CONFORMANCE_HASH_MISMATCH", "conformance_sha256 does not match")

        root = Path(row["workspace_dir"])
        ws_dir = self._workspace_dir(root)
        spec_dir = self._spec_dir(root)
        workspace = await self.sandbox_provider.open_workspace(
            workspace_dir=ws_dir,
            spec_dir=spec_dir,
            stack=row["target_stack"],
            session_id=coding_session_id,
        )
        try:
            if not workspace.capabilities.available:
                raise ServiceError(503, "SANDBOX_UNAVAILABLE", workspace.capabilities.reason or "Sandbox is unavailable")
            tree_hash = compute_tree_hash(ws_dir)
            run = await self.conformance.run_host_driven_stdio(
                bundle,
                workspace,
                driver_command,
                workspace_tree_hash=tree_hash,
                include_dynamic_cases=include_dynamic_cases,
                timeout_seconds=timeout_seconds,
            )
            with self.store.transaction(write=True) as conn:
                conn.execute(
                    "UPDATE coding_sessions SET latest_conformance_run_id=?, workspace_tree_hash=?, updated_at=? WHERE coding_session_id=?",
                    (run["conformance_run_id"], tree_hash, now(), coding_session_id),
                )
            return run
        finally:
            await workspace.close()

    async def run_judge(
        self,
        coding_session_id: str,
        *,
        llm_config: BYKModelConfig | None = None,
    ) -> dict[str, Any]:
        if self.judge is None:
            raise ServiceError(503, "COMPONENT_UNAVAILABLE", "CodeJudge service is not connected")
        session_view = self.get_session(coding_session_id)
        row = self._row_raw(coding_session_id)
        root = Path(row["workspace_dir"])
        ws_dir = self._workspace_dir(root)
        diff_text, _, _ = compute_workspace_diff(self._load_base_files(root), ws_dir)
        if not diff_text.strip():
            raise ServiceError(422, "EMPTY_DIFF", "В рабочем каталоге пока нет изменений для проверки Judge.")

        report = await self.judge.judge_coding_session(
            model_id=row["model_id"],
            version_number=row["version_number"],
            coding_session_id=coding_session_id,
            workspace_dir=ws_dir,
            diff=diff_text,
            conformance_run=session_view["latest_conformance"],
            receipts=session_view["receipts"],
            limitations=session_view["limitations"],
            verification_summary=session_view["verification_summary"],
            llm_config=llm_config,
        )
        with self.store.transaction(write=True) as conn:
            conn.execute(
                "UPDATE coding_sessions SET latest_judge_run_id=?, updated_at=? WHERE coding_session_id=?",
                (report["judge_run_id"], now(), coding_session_id),
            )
        return report

    def publish_pr(
        self,
        coding_session_id: str,
        *,
        remote_url: str,
        token: str,
        branch: str,
        base_branch: str | None = None,
        commit_message: str | None = None,
        pr_title: str | None = None,
        create_pr: bool = True,
        draft: bool | None = None,
        update_existing_branch: bool | None = None,
    ) -> dict[str, Any]:
        session_view = self.get_session(coding_session_id)
        row = self._row_raw(coding_session_id)
        root = Path(row["workspace_dir"])
        ws_dir = self._workspace_dir(root)
        _, diff_stat, changes = compute_workspace_diff(self._load_base_files(root), ws_dir)
        if not changes:
            raise ServiceError(422, "EMPTY_CHANGESET", "Нет изменённых файлов для публикации в PR.")

        bundle = self.bundles.build_bundle(row["model_id"], row["version_number"])
        ver_summary = session_view["verification_summary"]
        judge_report = session_view["latest_judge"]
        judge_blocks_non_draft = judge_report is not None and judge_report["verdict"] in ("CHANGES_REQUESTED", "REJECTED_CHEATING")
        effective_draft = (
            draft if draft is not None
            else bool(ver_summary["recommended_pr_draft"] or judge_blocks_non_draft)
        )
        effective_update = (
            update_existing_branch if update_existing_branch is not None
            else bool(row["branch"] and row["branch"] == branch)
        )

        body = render_verification_pr_body(
            model_name=bundle.model.name,
            model_ref=bundle.model_ref,
            bundle_hash=bundle.bundle_hash,
            base_commit=session_view.get("base_commit_sha"),
            stack=row["target_stack"],
            tlc_summary=bundle.manifest["tlc_summary"],
            conformance_run=session_view["latest_conformance"],
            receipts=session_view["receipts"],
            limitations=session_view["limitations"],
            judge_report=judge_report,
            requirements=[r.model_dump(mode="json") for r in bundle.model.requirements],
            changed_files=diff_stat["changed_files"],
        )

        title = pr_title or f"Implement verified behavior: {bundle.model.name} (v{row['version_number']})"
        msg = commit_message or f"{bundle.model.name} (v{row['version_number']}): verified implementation"
        pr_spec = PullRequestSpec(create_pr=create_pr, title=title[:256], body=body[:64_000], draft=effective_draft)
        pub = self.publisher_factory(remote_url, token)
        result = pub.publish_changeset(
            changes,
            branch,
            msg,
            base_branch=base_branch,
            expected_base_sha=session_view.get("base_commit_sha") if not effective_update else None,
            update_existing_branch=effective_update,
            pull_request=pr_spec,
        )

        metadata = json.loads(row["metadata_json"])
        metadata["remote_url"] = remote_url
        with self.store.transaction(write=True) as conn:
            conn.execute(
                "UPDATE coding_sessions SET branch=?, pr_url=?, pr_number=?, metadata_json=?, updated_at=? WHERE coding_session_id=?",
                (result["branch"], result["pr_url"] or result["review_url"], result["pr_number"], encode(metadata), now(), coding_session_id),
            )
        return {**result, "draft": effective_draft, "pr_body": body}
