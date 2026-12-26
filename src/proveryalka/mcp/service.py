"""MCP facade (v1 + v2) над ApplicationBackend, SpecBundleService, ConformanceService, CodegenService и CodeJudge."""
import asyncio
import json
import logging
from uuid import uuid4

import anyio
from pydantic import ValidationError

from ..behavior import BehavioralModel
from ..behavior.review import frozen, shared_conditions
from ..behavior.validation import ModelPathError
from ..services import ServiceError
from ..specs import ConformanceService, SpecBundleService
from ..storage.codegen import verification_snapshot
from ..verification import spec_hash
from .dto import ModelRef, ToolResult

logger = logging.getLogger(__name__)
TERMINAL_CHECK = {"completed", "failed", "cancelled"}
TERMINAL_TEST = {"passed", "failed", "error", "timeout", "cancelled", "engine_unavailable"}
COMPARISON_LIMITS = [
    "The reference is the immutable stored generation identified by generation_id and code_hash.",
    "Tests cover the generated finite model, transition/API cases and saved traces; they are not a proof for arbitrary code.",
    "A passed test run is not a TLC result or a proof of production behavior.",
]


def _json_size(value):
    return len(json.dumps(value, ensure_ascii=False).encode())


def _model_warnings(model):
    return frozen(model) + shared_conditions(model)


class MCPService:
    def __init__(self, backend, codegen, policy, auth=None, *, bundles=None, conformance=None, judge=None, coding=None,
                 http_api_available=True):
        self.http_api_available = http_api_available
        self.auth = auth
        self.backend, self.codegen, self.policy = backend, codegen, policy
        store = getattr(backend, "store", None)
        self.bundles = bundles or (SpecBundleService(store) if store is not None else None)
        self.conformance = conformance or (ConformanceService(store, self.bundles) if store is not None else None)
        self.judge = judge
        self.coding = coding
        self.active = 0

    def result(self, ref, status="completed", data=None, error=None):
        result = ToolResult(model_ref=ref, status=status, data=data or {}, error=error,
                            limits=self.policy.public_limits()).model_dump(mode="json")
        payload = result["data"]
        run = payload.get("conformance_run")
        if run:
            run.pop("observations", None)  # Internal cache for scenario examples.
        if not self.http_api_available:
            # Standalone mounts /mcp only. Do not advertise main-app REST links.
            payload.pop("http_download_path", None)
            payload.pop("run_path", None)
            if run:
                run.pop("run_path", None)
        if _json_size(result) <= self.policy.max_result_bytes:
            return result
        if run and run.get("differences"):
            # Retain the verdict and a prefix of diagnostics, even if a single
            # trace or the list of summaries exceeds the response budget.
            differences = run["differences"]
            run["differences_truncated"] = True
            run["differences"] = []
            remaining = self.policy.max_result_bytes - _json_size(result)
            if remaining >= 0:
                fields = ("kind", "case_id", "transition", "message", "requirement_ids")
                for diff in differences:
                    summary = {k: diff[k] for k in fields if k in diff}
                    size = _json_size(summary) + (2 if run["differences"] else 0)  # ", " between items
                    if size > remaining:
                        break
                    run["differences"].append(summary)
                    remaining -= size
                return result
        message = "Result exceeds configured limit. Request fewer sections or a smaller page."
        if "challenge_id" in payload:
            message = ("Challenge exceeds the MCP result limit. Full verification was not performed. "
                       "A smaller max_static_cases requests a partial check.")
        return ToolResult(model_ref=ref, status="error", error={"code": "RESULT_TOO_LARGE", "message": message},
                          limits=self.policy.public_limits()).model_dump(mode="json")

    def _auth_token_policy(self, user):
        """Читает скоуп токена из mcp_token_policies + legacy mcp_grants."""
        with self.auth.store.transaction() as c:
            row = c.execute(
                "SELECT s.token_hash, p.scope_kind, p.session_id, p.tools_json "
                "FROM user_sessions s LEFT JOIN mcp_token_policies p ON p.token_hash=s.token_hash "
                "WHERE s.token_hash=? AND s.user_id=? AND s.expires>? AND s.kind='mcp'",
                (user["token_hash"], user["id"], self.auth.clock()),
            ).fetchone()
            if row is None:
                raise ServiceError(403, "ACCESS_DENIED", "MCP token is invalid or expired")
            scope_kind = row["scope_kind"] or "models"
            # Legacy tokens inherit the server's tools except explicit draft creation.
            if row["tools_json"] is None:
                tools = self.policy.tools - {"create_model"}
            else:
                tools = self.policy.tools.intersection(json.loads(row["tools_json"]))
            if scope_kind == "models":
                granted = {
                    r[0] for r in c.execute(
                        "SELECT model_id FROM mcp_grants WHERE token_hash=?", (user["token_hash"],)
                    ).fetchall()
                }
            else:
                granted = None
            return {
                "scope_kind": scope_kind,
                "session_id": row["session_id"],
                "tools": tools,
                "granted_model_ids": granted,
            }

    def available_tools(self):
        if self.auth is None:
            return self.policy.tools
        from ..auth.access import principal
        user = principal.get()
        return self._auth_token_policy(user)["tools"] if user is not None else frozenset()

    def _authorize_model(self, name: str, model_id: str | None) -> dict | None:
        if name not in self.policy.tools:
            raise ServiceError(403, "ACCESS_DENIED", "Tool or model is outside the local allowlist")
        if self.auth is not None:
            from ..auth.access import principal, require_owner
            user = principal.get()
            if user is None:
                raise ServiceError(401, "AUTH_REQUIRED", "Authentication required")
            token_policy = self._auth_token_policy(user)
            if name not in token_policy["tools"]:
                raise ServiceError(403, "ACCESS_DENIED", "Tool not granted for this token")
            if model_id is not None:
                require_owner(self.auth.store, "model_id", model_id, user)
                scope_kind = token_policy["scope_kind"]
                if scope_kind == "models" and model_id not in (token_policy["granted_model_ids"] or set()):
                    raise ServiceError(403, "ACCESS_DENIED", "Project not granted")
                if scope_kind == "session":
                    with self.auth.store.transaction() as c:
                        m_row = c.execute("SELECT session_id FROM models WHERE id=?", (model_id,)).fetchone()
                    if m_row is None or m_row["session_id"] != token_policy["session_id"]:
                        raise ServiceError(403, "ACCESS_DENIED", "Model outside token session scope")
            if name == "create_model" and not model_id and token_policy["scope_kind"] == "models":
                raise ServiceError(403, "ACCESS_DENIED", "A model grant cannot create a new model")
            return {"owner_id": user["id"], **token_policy}
        if name == "create_model" and not model_id and self.policy.model_scope != "all":
            raise ServiceError(403, "ACCESS_DENIED", "New models require model_scope=all")
        if model_id is not None and not self.policy.allows_model(model_id):
            raise ServiceError(403, "ACCESS_DENIED", "Tool or model is outside the local allowlist")
        return None

    async def call(self, name, request):
        ref = None
        selector = request.parent if name == "create_model" else getattr(request, "model", None)
        model_id = selector.model_id if selector else None
        try:
            auth_scope = self._authorize_model(name, model_id)
        except ServiceError as err:
            return self.result(None, "error", error={"code": "ACCESS_DENIED", "message": err.message})

        if self.active >= self.policy.parallel:
            return self.result(None, "error", error={"code": "BUSY", "message": "Parallel tool limit reached"})
        self.active += 1
        try:
            with anyio.fail_after(self.policy.request_seconds):
                if name == "create_model":
                    return await self.create_model_v2(request, auth_scope)
                if name == "list_models":
                    return await self.list_models_v2(request, auth_scope)

                if name == "get_spec_bundle":
                    return await self.get_spec_bundle_v2(request)

                version = await asyncio.to_thread(
                    self.backend.call, "get_version",
                    model_id=request.model.model_id, number=request.model.version_number,
                )
                ref = ModelRef(
                    model_id=version["model_id"], version_number=version["number"],
                    version_id=version["id"], spec_hash=version["spec_hash"],
                )
                model = BehavioralModel.model_validate(version["spec"])
                if spec_hash(model) != ref.spec_hash:
                    raise ServiceError(409, "SPEC_HASH_MISMATCH", "Stored model hash is invalid")
                if isinstance(request.model, ModelRef) and request.model != ref:
                    raise ServiceError(409, "MODEL_REF_MISMATCH", "Immutable model reference does not match")

                if name == "get_model":
                    return self.result(ref, data={"model": version})
                if name == "check_behavior":
                    if request.property_ids is None and len(version["spec"]["properties"]) > 32:
                        raise ServiceError(422, "PROPERTY_LIMIT", "Select at most 32 properties")
                    return await self.check(request, ref, version=version, model=model)
                if name == "verify_conformance":
                    return await self.verify_conformance_v2(request, ref)
                if name == "judge_diff":
                    return await self.judge_diff_v2(request, ref)
                return await self.generation(name, request, ref)
        except TimeoutError:
            return self.result(ref, "error", error={"code": "REQUEST_TIMEOUT", "message": "Tool deadline exceeded; cancellation requested"})
        except ServiceError as error:
            return self.result(ref, "error", error={"code": error.code, "message": error.message})
        except ValidationError:
            return self.result(ref, "error", error={"code": "MODEL_INVALID", "message": "Stored model is invalid"})
        except Exception:
            logger.exception("mcp_tool_failed tool=%s", name)
            return self.result(ref, "error", error={"code": "INTERNAL_ERROR", "message": "Tool failed; no semantic result"})
        finally:
            self.active -= 1

    async def create_model_v2(self, request, auth_scope):
        store = getattr(self.backend, "store", None)
        if store is None:
            raise ServiceError(503, "COMPONENT_UNAVAILABLE", "Persistent store is unavailable")
        scope = auth_scope or {}
        try:
            saved = await asyncio.to_thread(
                store.save_model_draft, request.model_dump(exclude={"request_id"}), request.request_id,
                owner_id=scope.get("owner_id"),
                session_id=scope["session_id"] if scope.get("scope_kind") == "session" else None,
            )
        except ValidationError as exc:
            problem = exc.errors()[0].get("ctx", {}).get("error")
            message = str(problem)[:300] if isinstance(problem, ModelPathError) else "Invalid behavioral model"
            raise ServiceError(422, "MODEL_INVALID", message) from exc
        session_id = saved.pop("session_id")
        return self.result(ModelRef(**saved), data={
            "schema_version": "2.0", "session_id": session_id, "approved": False,
            "transitions": [t.id for t in request.transitions],
            "properties": [p.id for p in request.properties],
            "model_warnings": await asyncio.to_thread(_model_warnings, request),
        })

    async def list_models_v2(self, request, auth_scope):
        store = getattr(self.backend, "store", None)
        if store is None:
            raise ServiceError(503, "COMPONENT_UNAVAILABLE", "Persistent store is unavailable")
        owner_id = None
        allowed_ids = None
        session_id = request.session_id
        if auth_scope is not None:
            owner_id = auth_scope["owner_id"]
            if auth_scope["scope_kind"] == "models":
                allowed_ids = auth_scope["granted_model_ids"] or set()
            elif auth_scope["scope_kind"] == "session":
                if session_id and session_id != auth_scope["session_id"]:
                    return self.result(None, data={"schema_version": "2.0", "models": [], "has_more": False})
                session_id = auth_scope["session_id"]
        elif self.policy.model_scope != "all":
            allowed_ids = self.policy.model_ids
        models, has_more = await asyncio.to_thread(
            store.list_accessible_models,
            session_id=session_id,
            owner_id=owner_id,
            allowed_model_ids=allowed_ids,
            approved_only=request.approved_only,
            limit=request.limit,
            offset=request.offset,
        )
        return self.result(None, data={
            "schema_version": "2.0",
            "models": models,
            "has_more": has_more,
            "next_offset": request.offset + len(models) if has_more else None,
        })

    async def get_spec_bundle_v2(self, request):
        store = getattr(self.backend, "store", None)
        if store is None or self.bundles is None:
            raise ServiceError(503, "COMPONENT_UNAVAILABLE", "SpecBundleService is not connected")
        sel = request.model
        version = await asyncio.to_thread(
            store.resolve_version, sel.model_id, sel.version_number, sel.resolve
        )
        ref = ModelRef(
            model_id=version["model_id"], version_number=version["number"],
            version_id=version["id"], spec_hash=version["spec_hash"],
        )
        if sel.expected_spec_hash and sel.expected_spec_hash != ref.spec_hash:
            raise ServiceError(409, "SPEC_HASH_MISMATCH", "Resolved model spec_hash differs from expected_spec_hash")
        bundle = await asyncio.to_thread(self.bundles.build_bundle, ref.model_id, ref.version_number)
        data = self.bundles.select_sections(
            bundle,
            request.sections,
            conformance_offset=request.conformance_offset,
            conformance_limit=request.conformance_limit,
        )
        data["schema_version"] = "2.0"
        return self.result(ref, data=data)

    async def verify_conformance_v2(self, request, ref):
        if self.conformance is None or self.bundles is None:
            raise ServiceError(503, "COMPONENT_UNAVAILABLE", "ConformanceService is not connected")
        sub = request.request
        if sub.action == "challenge_create":
            def prepare_response(payload):
                # Include the MCP envelope in the limit before saving the challenge.
                response = self.result(ref, data={"schema_version": "2.0", **payload})
                if response["error"]:
                    raise ServiceError(413, **response["error"])
                return response

            return await asyncio.to_thread(
                self.conformance.create_challenge,
                ref.model_id,
                ref.version_number,
                request.conformance_sha256,
                include_dynamic_cases=sub.include_dynamic_cases,
                max_static_cases=sub.max_static_cases,
                include_regressions=sub.include_regressions,
                prepare_response=prepare_response,
            )
        if sub.action == "challenge_submit":
            run = await asyncio.to_thread(
                self.conformance.submit_challenge,
                ref.model_id,
                ref.version_number,
                request.conformance_sha256,
                challenge_id=sub.challenge_id,
                driver_language=sub.driver_language,
                driver_entry=sub.driver_entry,
                # JSON mode would turn non-finite numbers into null before validation.
                outcomes=[o.model_dump() for o in sub.outcomes],
                traces=[t.model_dump() for t in sub.traces],
                initial_state_observed=sub.initial_state,
                repo_commit_sha=sub.repo_commit_sha,
                workspace_tree_hash=sub.workspace_tree_hash,
            )
            return self.result(ref, data={"schema_version": "2.0", "conformance_run": run})
        if sub.action == "sandbox_run":
            if self.coding is None:
                raise ServiceError(503, "COMPONENT_UNAVAILABLE", "CodingService sandbox is not connected")
            run = await self.coding.run_conformance_for_session(
                sub.coding_session_id,
                driver_command=list(sub.driver_command),
                include_dynamic_cases=sub.include_dynamic_cases,
                timeout_seconds=sub.timeout_seconds,
                expected_model_ref=ref.model_dump(mode="json"),
                expected_conformance_sha256=request.conformance_sha256,
            )
            data = {"schema_version": "2.0", "conformance_run": run}
            if run["verdict"] == "incompatible_driver":
                return self.result(ref, "unsupported", data=data, error={
                    "code": "INCOMPATIBLE_DRIVER", "message": "Driver response does not match the conformance protocol.",
                })
            if run["verdict"] == "execution_error":
                return self.result(ref, "error", data=data, error={
                    "code": "CONFORMANCE_EXECUTION_ERROR", "message": "Conformance driver execution failed.",
                })
            return self.result(ref, data=data)
        return self.result(ref, "unsupported", error={"code": "UNSUPPORTED_ACTION", "message": "Unsupported conformance action"})

    async def judge_diff_v2(self, request, ref):
        if self.judge is None:
            raise ServiceError(503, "COMPONENT_UNAVAILABLE", "CodeJudge service is not connected")
        # Внешние MCP-клиенты НИКОГДА не могут заявлять server_sandbox — только client_reported.
        report = await self.judge.judge_external_diff(
            model_id=ref.model_id,
            version_number=ref.version_number,
            diff=request.diff,
            conformance_run_id=request.conformance_run_id,
            driver_source=request.driver_source.model_dump() if request.driver_source else None,
            repo_context=[item.model_dump() for item in request.repo_context],
            empirical_receipts=[item.model_dump() for item in request.empirical_receipts],
            env_limitations=[item.model_dump() for item in request.env_limitations],
            receipt_trust="client_reported",
        )
        return self.result(ref, data={"schema_version": "2.0", "judge": report})

    async def check(self, request, ref, *, version, model):
        run_id, terminal = None, False
        try:
            # Short synchronous enqueue has no cancellation point between persistence and acquiring run_id.
            run = self.backend.call("create_check", model_id=ref.model_id, number=ref.version_number,
                                    body={"property_ids": request.property_ids, "limits": request.limits.model_dump(), "explain": False},
                                    key="mcp-" + uuid4().hex)
            run_id = run["run_id"]
            while True:
                changed = self.backend.watch_run(run_id)
                report = await asyncio.to_thread(self.backend.call, "get_check", run_id=run_id)
                if report["run"]["state"] in TERMINAL_CHECK:
                    terminal = True
                    technical = report["run"]["state"] != "completed" or not report["results"] or any(
                        r["status"] not in {"PROPERTY_HOLDS", "PROPERTY_VIOLATED"} for r in report["results"])
                    data = {"check": report, "model_warnings": await asyncio.to_thread(_model_warnings, model)}
                    if getattr(request, "include_regression_diff", False) and version and version.get("parent_id"):
                        store = getattr(self.backend, "store", None)
                        if store is not None:
                            data["regression_diff"] = await asyncio.to_thread(
                                self._parent_check_diff, store, version["parent_id"], report["results"]
                            )
                    return self.result(ref, "error" if technical else "completed", data=data,
                                       error={"code": "CHECK_INCONCLUSIVE", "message": "See original technical statuses"} if technical else None)
                with anyio.move_on_after(1):
                    await changed.wait()
        finally:
            if run_id is not None and not terminal:
                self.backend.call("cancel_run", run_id=run_id)

    @staticmethod
    def _parent_check_diff(store, parent_version_id: str, current_results: list[dict]) -> list[dict]:
        with store.transaction() as conn:
            row = conn.execute(
                "SELECT v.*,m.session_id FROM model_versions v JOIN models m ON m.id=v.model_id WHERE v.id=?",
                (parent_version_id,),
            ).fetchone()
            if row is None:
                return []
            parent = dict(row)
            parent["spec"] = json.loads(parent["spec"])
            parent_snap = verification_snapshot(conn, parent)
        prev = {p["property_id"]: p["status"] for p in parent_snap["properties"]}
        diff = []
        for res in current_results:
            pid = res["property_id"]
            before = prev.get(pid)
            after = res["status"]
            if before != after:
                diff.append({"property_id": pid, "previous_status": before, "current_status": after})
        return diff

    async def generation(self, name, request, ref):
        if self.codegen is None:
            raise ServiceError(503, "COMPONENT_UNAVAILABLE", "CodegenService is not connected")
        if name == "compare_with_code" and request.mode not in {"stored_generation", "repository_snapshot"}:
            return self.result(ref, "unsupported", data={"limitations": COMPARISON_LIMITS},
                               error={"code": "UNSUPPORTED_CODE", "message": "Choose stored_generation or repository_snapshot"})
        record = await asyncio.to_thread(self.codegen.get_generation, request.generation_id)
        if (record["model_id"], record["version_id"], record["spec_hash"], record["code_hash"]) != (
                ref.model_id, ref.version_id, ref.spec_hash, request.code_hash):
            raise ServiceError(409, "GENERATION_REF_MISMATCH", "Generation does not match model reference and code hash")
        if name == "get_tests":
            # Existing repository verifies every SHA-256 and aggregate code_hash, including before execution.
            _, files = await asyncio.to_thread(self.codegen.repo.project, request.generation_id)
            tests = [{"path": f.path, "sha256": f.sha256, "content": f.content.decode("utf-8")}
                     for f in files if f.path.startswith("tests/")]
            return self.result(ref, data={"generation_id": record["generation_id"], "code_hash": record["code_hash"],
                                         "files": tests, "coverage": record["coverage"], "tlc_at_generation": record["verification"],
                                         "limitations": COMPARISON_LIMITS})
        run_id, terminal = None, False
        try:
            run_body = {"timeout_seconds": request.timeout_seconds}
            key = "mcp-" + uuid4().hex
            if request.mode == "repository_snapshot":
                if request.candidate is None:
                    raise ServiceError(422, "CANDIDATE_REQUIRED", "Provide a pinned repository snapshot and its adapter")
                run_body.update(request.candidate.model_dump(), reference_code_hash=request.code_hash)
                # Snapshot validation is bounded, and enqueue stays synchronous so cancellation has the run ID.
                run = self.codegen.create_comparison(request.generation_id, run_body, key)
            else:
                if request.candidate is not None:
                    raise ServiceError(422, "INVALID_REQUEST", "Select repository_snapshot mode for a candidate")
                run = self.codegen.create_test_run(request.generation_id, run_body, key)
            run_id = run["test_run_id"]
            while True:
                run = await asyncio.to_thread(self.codegen.get_test_run, run_id)
                if run["status"] in TERMINAL_TEST:
                    terminal = True
                    candidate = run.get("comparison")
                    if candidate is not None:
                        status = candidate["status"]
                        verdict = {"matches": "completed", "mismatch": "completed", "incompatible_adapter": "unsupported",
                                   "execution_error": "error", "cancelled": "error", "timeout": "error"}[status]
                        error = None
                        if verdict == "unsupported":
                            error = {"code": "INCOMPATIBLE_ADAPTER", "message": "Candidate does not implement the selected adapter"}
                        elif verdict == "error":
                            message = {"cancelled": "Comparison cancelled", "timeout": "Comparison timed out"}.get(
                                status, "Comparison execution failed")
                            error = {"code": run["error_code"] or "SANDBOX_ERROR", "message": message}
                        data = {**run, "cases": [], "comparison": {**candidate, "differences": [
                            {**difference, "message": (difference["message"] or "")[:300]}
                            for difference in candidate["differences"][:10]
                        ]}}
                        return self.result(ref, verdict, data={"test_run": data, "run_path": f"/api/test-runs/{run_id}",
                                                               "coverage": record["coverage"], "limitations": COMPARISON_LIMITS},
                                           error=error)
                    # Failed assertions are a completed comparison, technical failures are tool errors.
                    technical = run["status"] != "passed" and (run["status"] != "failed" or run["error_code"] != "TESTS_FAILED")
                    return self.result(ref, "error" if technical else "completed", data={
                        "test_run": run, "tlc_at_generation": record["verification"], "coverage": record["coverage"],
                        "limitations": COMPARISON_LIMITS, "arbitrary_code_equivalence": "unsupported"},
                        error={"code": run["error_code"] or "SANDBOX_ERROR", "message": "See original sandbox status"} if technical else None)
                await anyio.sleep(0.02)
        finally:
            if run_id is not None and not terminal:
                self.codegen.cancel_test_run(run_id)
