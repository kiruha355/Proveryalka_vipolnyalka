"""Регрессионные и интеграционные тесты WS2: Spec Bundle v1, Conformance Oracle, MCP v2, PR Publisher v2."""
from __future__ import annotations

import asyncio
import io
import json
import sys
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from proveryalka.api.app import create_app
from proveryalka.auth.config import AuthSettings
from proveryalka.behavior import BehavioralModel, evaluate, initial_state, step
from proveryalka.coding.sandbox import ExecResult, SandboxCapabilities
from proveryalka.config import Settings
from proveryalka.mcp.dto import GetSpecBundleV2, ListModelsV2
from proveryalka.mcp.policy import TOOLS, LocalAccessPolicy
from proveryalka.mcp.service import MCPService
from proveryalka.services import ServiceError
from proveryalka.sources.repositories.publish import FileChange, Publisher, PullRequestSpec
from proveryalka.specs import CONFORMANCE_PROTOCOL, ConformanceService, SpecBundleService
from proveryalka.specs.conformance import compare_conformance_results, scenario_examples
from proveryalka.storage.sqlite import SQLiteStore
from test_auth import login, register
from test_codegen_api import HOLDS, MODELS, ORDER_BUG_TRACE, FakeChecker, add_version, complete_check

TOKEN = "ghp_1234567890abcdefghij"


def _load_fixture_spec(fixture: str, session_id: str, source: dict) -> dict:
    spec = json.loads((MODELS / f"{fixture}.json").read_text(encoding="utf-8"))
    spec["sources"] = [source]
    for requirement in spec["requirements"]:
        for ref in requirement["source_refs"]:
            ref["source_id"] = source["id"]
    return spec


def _make_v1_and_v2_with_regression(store: SQLiteStore):
    """Создаёт v1 (order_bug с нарушенным свойством и контрпримером TLC) и исправленную v2 (order_fixed, parent_id=v1)."""
    session, model, v1 = add_version(store, fixture="order_bug")
    complete_check(
        store,
        model["id"],
        1,
        {**HOLDS, "NoCancelledExecution": "PROPERTY_VIOLATED"},
        traces={"NoCancelledExecution": ORDER_BUG_TRACE},
    )

    # Исправленная v2: Cancel снимает approved=false, поэтому Approve -> Cancel -> Execute отклоняется!
    fixed_raw = json.loads((MODELS / "order_fixed.json").read_text(encoding="utf-8"))
    src2 = store.create_source(session["id"], {"text": fixed_raw["sources"][0]["text"]}, "src-v2")
    spec_v2 = _load_fixture_spec("order_fixed", session["id"], src2)
    v2 = store.create_version(model["id"], {"spec": spec_v2, "parent_id": v1["id"]}, "ver-2")
    v2 = store.approve_version(model["id"], 2)
    return session, model, v1, v2


def test_spec_bundle_extracts_historical_regression_counterexamples_and_zip(tmp_path):
    store = SQLiteStore(tmp_path / "app.db")
    store.initialize()
    _, model, v1, v2 = _make_v1_and_v2_with_regression(store)

    bundles = SpecBundleService(store)
    bundle = bundles.build_bundle(model["id"], 2)

    assert bundle.model_ref["version_id"] == v2["id"]
    assert bundle.approved is True
    assert len(bundle.regressions) == 1
    reg = bundle.regressions[0]
    assert reg["source_version_number"] == 1
    assert reg["executable"] is True
    assert reg["expectation"] == "rejected_at_step"
    assert reg["rejected_at_step"] == 2
    assert reg["expected_error_code"] == "TRANSITION_NOT_ENABLED"
    assert reg["steps"] == ["Approve", "Cancel", "Execute"]

    # ZIP-архив содержит SPEC_BUNDLE.json, SPEC.md, model, tla, oracle.
    _, zbytes = bundles.build_zip(model["id"], 2)
    with zipfile.ZipFile(io.BytesIO(zbytes)) as zf:
        names = set(zf.namelist())
        assert {"SPEC_BUNDLE.json", "SPEC.md", "model/behavioral_model.json", "oracle/conformance.json",
                "oracle/regression_counterexamples.json", "verification/tlc_report.json"} <= names

    # Материализация с include_oracle=False скрывает oracle/conformance.json от песочницы.
    spec_dir = bundles.materialize(bundle, tmp_path / "spec_ro", readonly=False, include_oracle=False)
    assert (spec_dir / "SPEC.md").is_file()
    assert not (spec_dir / "oracle" / "conformance.json").exists()


def _valid_order_state(st) -> bool:
    if not isinstance(st, dict) or set(st.keys()) != {"status", "approved", "cancelled"}:
        return False
    return (
        isinstance(st["status"], str)
        and st["status"] in ("Created", "Approved", "Cancelled", "Executed")
        and type(st["approved"]) is bool
        and type(st["cancelled"]) is bool
    )


def test_conformance_challenge_strict_types_and_single_use(tmp_path):
    store = SQLiteStore(tmp_path / "app.db")
    store.initialize()
    _, model, _, v2 = _make_v1_and_v2_with_regression(store)
    bundles = SpecBundleService(store)
    conformance = ConformanceService(store, bundles)
    bundle = bundles.build_bundle(model["id"], 2)
    bm = BehavioralModel.model_validate(v2["spec"])

    ch = conformance.create_challenge(model["id"], 2, bundle.conformance_sha256, include_dynamic_cases=10)
    assert ch["cases"] and all("outcome" not in c and "next" not in c for c in ch["cases"])
    assert any(t["steps"] == ["Approve", "Cancel", "Execute"] for t in ch["traces"])

    transitions = {t.id: t for t in bm.transitions}
    outcomes = []
    for c in ch["cases"]:
        st = c["state"]
        tid = c["transition"]
        if not _valid_order_state(st):
            outcomes.append({"case_id": c["case_id"], "status": "rejected", "code": "INVALID_STATE"})
            continue
        if tid not in transitions:
            outcomes.append({"case_id": c["case_id"], "status": "rejected", "code": "UNKNOWN_TRANSITION"})
            continue
        if not evaluate(transitions[tid].guard, st):
            outcomes.append({"case_id": c["case_id"], "status": "rejected", "code": "TRANSITION_NOT_ENABLED"})
            continue
        try:
            nxt = step(bm, st, tid)
            outcomes.append({"case_id": c["case_id"], "status": "applied", "next": nxt})
        except ValueError:
            outcomes.append({"case_id": c["case_id"], "status": "rejected", "code": "EFFECT_OUT_OF_DOMAIN"})

    traces = []
    for tr in ch["traces"]:
        cur = initial_state(bm)
        steps_out = []
        for tid in tr["steps"]:
            if not evaluate(transitions[tid].guard, cur):
                steps_out.append({"transition": tid, "status": "rejected", "code": "TRANSITION_NOT_ENABLED"})
            else:
                cur = step(bm, cur, tid)
                steps_out.append({"transition": tid, "status": "applied", "next": cur})
        traces.append({"trace_id": tr["trace_id"], "initial_state": initial_state(bm), "steps": steps_out})

    # A duplicate must not overwrite a conflicting answer or consume the challenge.
    for extra_outcomes, extra_traces in (
        ([{**outcomes[0], "status": "error"}], []),
        ([], [traces[0]]),
        ([{**outcomes[0], "case_id": "unrequested"}], []),
    ):
        with pytest.raises(ServiceError) as err:
            conformance.submit_challenge(
                model["id"], 2, bundle.conformance_sha256,
                challenge_id=ch["challenge_id"], driver_language="python", driver_entry="driver.py",
                outcomes=extra_outcomes + outcomes, traces=extra_traces + traces, initial_state_observed=initial_state(bm),
            )
        assert err.value.code == "INVALID_OBSERVATIONS"

    run = conformance.submit_challenge(
        model["id"], 2, bundle.conformance_sha256,
        challenge_id=ch["challenge_id"],
        driver_language="python",
        driver_entry="driver.py",
        outcomes=outcomes,
        traces=traces,
        initial_state_observed=initial_state(bm),
    )
    assert run["verdict"] == "matches", run["differences"]
    assert run["trust_level"] == "external_challenge_verified"
    assert run["counts"]["regressions_passed"] == 1

    # Правильные конечные состояния не компенсируют подмену действия и лишние шаги.
    trace = traces[0]
    steps = trace["steps"]
    for observed in ([{**steps[0], "transition": "wrong"}, *steps[1:]], [*steps, steps[-1]]):
        verdict, counts, _ = compare_conformance_results(
            bundle, expected_initial=initial_state(bm), observed_initial=None, expected_cases=[], observed_outcomes={},
            expected_traces=[{**trace, "expected_steps": steps}], observed_traces={trace["trace_id"]: {**trace, "steps": observed}},
        )
        assert verdict == "mismatch" and counts["failed_cases"] == 2

    # Повторная отправка того же challenge запрещена.
    with pytest.raises(ServiceError) as err:
        conformance.submit_challenge(
            model["id"], 2, bundle.conformance_sha256,
            challenge_id=ch["challenge_id"],
            driver_language="python", driver_entry="driver.py", outcomes=outcomes, traces=traces,
        )
    assert err.value.code == "CHALLENGE_ALREADY_USED"

    # Проверка строгого сравнения типов (bool != int): возврат 1 вместо True обязан дать mismatch!
    ch2 = conformance.create_challenge(model["id"], 2, bundle.conformance_sha256, include_dynamic_cases=5)
    bad_outcomes = [
        {"case_id": c["case_id"], "status": "applied", "next": {"status": "Approved", "approved": 1, "cancelled": 0}}
        for c in ch2["cases"]
    ]
    bad_run = conformance.submit_challenge(
        model["id"], 2, bundle.conformance_sha256,
        challenge_id=ch2["challenge_id"],
        driver_language="python", driver_entry="bad_driver.py", outcomes=bad_outcomes, traces=[],
    )
    assert bad_run["verdict"] == "mismatch"


class LocalSubprocessSandbox:
    """Тестовый WorkspaceSandbox поверх локального subprocess для проверки реального NDJSON протокола."""

    def __init__(self, workspace_dir: Path, spec_dir: Path | None = None):
        self.workspace_dir = workspace_dir
        self.spec_dir = spec_dir
        self.capabilities = SandboxCapabilities(
            backend="test-local", available=True, tier="Tier 0", stack="python",
            image="local-python", network_mode="none", bootstrap_allowed=False,
        )

    async def exec_command(self, command, *, timeout_seconds=60.0):
        argv = ["sh", "-c", command] if isinstance(command, str) else list(command)
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=str(self.workspace_dir), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
        return ExecResult(proc.returncode, out.decode(), err.decode(), 10)

    async def exec_stdio(self, command, *, stdin_data: bytes, timeout_seconds=60.0):
        proc = await asyncio.create_subprocess_exec(
            *command, cwd=str(self.workspace_dir),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(proc.communicate(stdin_data), timeout=timeout_seconds)
        return ExecResult(proc.returncode, out.decode(), err.decode(), 10)

    async def bootstrap_dependencies(self, command, *, timeout_seconds=60.0):
        return await self.exec_command(command, timeout_seconds=timeout_seconds)

    async def close(self):
        return None


def test_host_driven_stdio_jsonl_conformance_oracle(tmp_path):
    store = SQLiteStore(tmp_path / "app.db")
    store.initialize()
    _, model, _, v2 = _make_v1_and_v2_with_regression(store)
    bundles = SpecBundleService(store)
    conformance = ConformanceService(store, bundles)
    bundle = bundles.build_bundle(model["id"], 2)

    ws = tmp_path / "ws"
    ws.mkdir()
    driver_code = f'''
import json, sys

SPEC_HASH = {bundle.model_ref["spec_hash"]!r}
INITIAL = {{"status": "Created", "approved": False, "cancelled": False}}
VALID_STATUSES = {{"Created", "Approved", "Cancelled", "Executed"}}

def validate(st):
    if not isinstance(st, dict) or set(st.keys()) != set(INITIAL.keys()):
        return False
    return (
        isinstance(st["status"], str) and st["status"] in VALID_STATUSES
        and type(st["approved"]) is bool and type(st["cancelled"]) is bool
    )

def apply(st, tid):
    if not validate(st):
        return {{"status": "rejected", "code": "INVALID_STATE"}}
    if tid == "Approve":
        if st["status"] == "Created":
            return {{"status": "applied", "next": {{**st, "status": "Approved", "approved": True}}}}
        return {{"status": "rejected", "code": "TRANSITION_NOT_ENABLED"}}
    if tid == "Cancel":
        if st["status"] in ("Created", "Approved"):
            return {{"status": "applied", "next": {{**st, "status": "Cancelled", "cancelled": True, "approved": False}}}}
        return {{"status": "rejected", "code": "TRANSITION_NOT_ENABLED"}}
    if tid == "Execute":
        if st["approved"] is True:
            return {{"status": "applied", "next": {{**st, "status": "Executed"}}}}
        return {{"status": "rejected", "code": "TRANSITION_NOT_ENABLED"}}
    return {{"status": "rejected", "code": "UNKNOWN_TRANSITION"}}

for line in sys.stdin:
    req = json.loads(line)
    op = req["op"]
    if op == "probe":
        print(json.dumps({{"ok": True, "protocol": {CONFORMANCE_PROTOCOL!r}, "spec_hash": SPEC_HASH, "language": "python", "target_entry": "driver.py:apply"}}))
    elif op == "initial_state":
        reply = json.dumps({{"status": "ok", "state": INITIAL}})
        print(reply.replace("false", sys.argv[1], 1) if len(sys.argv) > 1 else reply)
    elif op == "evaluate":
        res = apply(req["state"], req["transition"])
        print(json.dumps({{"case_id": req["case_id"], **res}}))
    elif op == "replay_trace":
        cur = dict(INITIAL)
        out = []
        for t in req["steps"]:
            res = apply(cur, t)
            if res["status"] == "applied":
                cur = res["next"]
            out.append({{"transition": t, **res}})
        print(json.dumps({{"trace_id": req["trace_id"], "initial_state": INITIAL, "steps": out}}))
'''
    (ws / "driver.py").write_text(driver_code, encoding="utf-8")
    sb = LocalSubprocessSandbox(ws)
    run = asyncio.run(conformance.run_host_driven_stdio(bundle, sb, [sys.executable, "driver.py"], include_dynamic_cases=15))
    assert run["verdict"] == "matches", run["differences"]
    assert run["trust_level"] == "host_driven_sandbox"
    assert run["counts"]["regressions_passed"] == 1
    assert run["counts"]["dynamic_passed"] >= 15
    saved = conformance.get_run(run["conformance_run_id"])
    examples = scenario_examples(bundle, saved, {"unknown": "Не проверялось"})
    assert {case["actual"]["status"] for case in examples} == {"applied", "rejected"}
    for case in examples:
        assert not case["title"]
        assert all(case["expected"][k] == v for k, v in case["actual"].items())

    limited = asyncio.run(conformance.run_host_driven_stdio(
        bundle, sb, [sys.executable, "driver.py"], max_static_cases=1, include_dynamic_cases=0,
    ))
    assert limited["verdict"] == "partial"
    assert limited["counts"]["static_total"] == 1
    assert limited["counts"]["static_available"] == len(bundle.conformance["rows"])
    first, second = bundle.conformance["rows"][:2]
    titles = {second["id"]: "Этот переход не запускали", first["id"]: "Проверенный переход"}
    assert [s["title"] for s in scenario_examples(bundle, limited, titles)] == ["Проверенный переход"]
    assert not scenario_examples(bundle, {**limited, "conformance_sha256": "stale"}, titles)

    for bad_number in ("NaN", "1e309"):
        invalid = asyncio.run(conformance.run_host_driven_stdio(
            bundle, sb, [sys.executable, "driver.py", bad_number], include_dynamic_cases=0,
        ))
        saved = conformance.get_run(invalid["conformance_run_id"])
        assert saved["verdict"] == "incompatible_driver"
        assert saved["counts"]["total_cases"] == 0


def test_mcp_v2_tools_and_ergonomic_auth_scopes(tmp_path):
    settings = Settings(database_path=tmp_path / "app.db", artifacts_path=tmp_path / "artifacts")
    auth_settings = AuthSettings(enabled=True, origin="http://localhost")
    app = create_app(
        settings,
        checker=FakeChecker(),
        auth_settings=auth_settings,
        mcp_policy=LocalAccessPolicy(tools=TOOLS, model_scope="all"),
    )

    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 1234)) as client:
        client.headers["Origin"] = "http://localhost"
        assert register(client, "owner@example.com").status_code == 201
        logged = login(client, "owner@example.com")
        assert logged.status_code == 200
        csrf = logged.json()["csrf_token"]
        headers = {"Origin": "http://localhost", "X-CSRF-Token": csrf}

        # Создаём owner_all токен ДО создания модели!
        tok_resp = client.post(
            "/api/auth/mcp-tokens",
            json={"scope": "owner_all", "tool_profile": "full", "expires_in": 3600},
            headers=headers,
        )
        assert tok_resp.status_code == 201, tok_resp.text
        tok_data = tok_resp.json()
        assert tok_data["scope"] == "owner_all"

        # Теперь создаём сессию и модель уже ПОСЛЕ выпуска токена.
        sess = client.post("/api/sessions", json={"title": "Demo"}, headers={**headers, "Idempotency-Key": "s1"}).json()
        fixed_raw = json.loads((MODELS / "order_fixed.json").read_text(encoding="utf-8"))
        src = client.post(
            f"/api/sessions/{sess['id']}/sources",
            json={"text": fixed_raw["sources"][0]["text"]},
            headers={**headers, "Idempotency-Key": "src1"},
        ).json()
        mdl = client.post(f"/api/sessions/{sess['id']}/models", json={"name": "Order"}, headers={**headers, "Idempotency-Key": "m1"}).json()
        spec = _load_fixture_spec("order_fixed", sess["id"], src)
        ver = client.post(f"/api/models/{mdl['id']}/versions", json={"spec": spec}, headers={**headers, "Idempotency-Key": "v1"}).json()
        assert client.post(f"/api/models/{mdl['id']}/versions/1/approve", headers=headers).status_code == 200

        from proveryalka.auth.access import principal
        from proveryalka.auth.service import digest

        user = app.state.auth.authenticate(tok_data["token"])
        user["token_hash"] = digest(tok_data["token"])
        ctx = principal.set(user)
        try:
            mcp_service: MCPService = app.state.mcp.service
            listed = asyncio.run(mcp_service.call("list_models", ListModelsV2()))
            assert listed["status"] == "completed"
            assert [m["model_id"] for m in listed["data"]["models"]] == [mdl["id"]]

            bundled = asyncio.run(mcp_service.call("get_spec_bundle", GetSpecBundleV2(model={"model_id": mdl["id"]})))
            assert bundled["status"] == "completed"
            assert bundled["model_ref"]["version_id"] == ver["id"]
            assert "spec_md" in bundled["data"]["sections"]
        finally:
            principal.reset(ctx)


def test_pr_publisher_v2_github_and_gitlab_multidir_and_secret_scan():
    # 1. Secret scanner блокирует публикацию до сетевых вызовов.
    class FailHTTP:
        def send(self, *args, **kwargs):
            raise AssertionError("Should not make HTTP calls when secret detected")

    pub_fail = Publisher("https://github.com/org/repo", TOKEN, FailHTTP())
    with pytest.raises(ServiceError) as err:
        pub_fail.publish_changeset(
            [FileChange(action="create", path="src/cfg.py", content="api_key = 'sk-super-secret-value-12345'")],
            "feat/bad",
            "msg",
        )
    assert err.value.code == "SECRET_DETECTED_IN_CHANGES"

    # 2. GitHub: create + update + delete + создание PR.
    gh_calls = []

    class FakeGitHubHTTP:
        def send(self, method, url, payload, deadline, authorization):
            path = url.split("api.github.com", 1)[1]
            gh_calls.append((method, path, payload))
            if method == "GET" and path == "/repos/org/repo":
                return 200, {"default_branch": "main"}
            if method == "GET" and path == "/repos/org/repo/git/ref/heads/main":
                return 200, {"object": {"sha": "a" * 40}}
            if method == "GET" and path == "/repos/org/repo/git/ref/heads/feat/v2":
                return 404, None
            if method == "GET" and path.startswith("/repos/org/repo/git/commits/"):
                return 200, {"tree": {"sha": "t" * 40}}
            if method == "POST" and path == "/repos/org/repo/git/trees":
                return 201, {"sha": "n" * 40}
            if method == "POST" and path == "/repos/org/repo/git/commits":
                return 201, {"sha": "c" * 40}
            if method == "POST" and path == "/repos/org/repo/git/refs":
                return 201, {"ref": "refs/heads/feat/v2"}
            if method == "GET" and "/pulls?" in path:
                return 200, []
            if method == "POST" and path == "/repos/org/repo/pulls":
                return 201, {"number": 42, "html_url": "https://github.com/org/repo/pull/42"}
            raise AssertionError(f"Unexpected GitHub call: {method} {path}")

    gh_res = Publisher("https://github.com/org/repo", TOKEN, FakeGitHubHTTP()).publish_changeset(
        [
            FileChange(action="create", path="src/engine.py", content="def run(): return True\n"),
            FileChange(action="delete", path="src/legacy.py"),
        ],
        "feat/v2",
        "Implement v2",
        pull_request=PullRequestSpec(title="Implement v2", body="Verified", draft=True),
    )
    assert gh_res["pr_created"] is True
    assert gh_res["pr_number"] == 42
    assert gh_res["pr_url"] == "https://github.com/org/repo/pull/42"
    tree_call = next(p for m, u, p in gh_calls if u.endswith("/git/trees"))
    assert any(item["path"] == "src/legacy.py" and item["sha"] is None for item in tree_call["tree"])

    # 3. GitLab: мультидиректорийный коммит (src/ + tests/ + README.md) + Draft MR!
    gl_calls = []

    class FakeGitLabHTTP:
        def send(self, method, url, payload, deadline, authorization):
            path = url.split("gitlab.com", 1)[1]
            gl_calls.append((method, path, payload))
            if method == "GET" and path == "/api/v4/projects/team%2Fshop":
                return 200, {"default_branch": "main"}
            if method == "GET" and path == "/api/v4/projects/team%2Fshop/repository/branches/main":
                return 200, {"commit": {"id": "b" * 40}}
            if method == "GET" and path == "/api/v4/projects/team%2Fshop/repository/branches/feat%2Fmulti":
                return 404, None
            if method == "GET" and "/repository/tree?" in path:
                if "page=1" in path:
                    if "path=src" in path:
                        return 200, [{"path": "src/app.py"}]
                    if "path=tests" in path:
                        return 200, [{"path": "tests/test_app.py"}]
                    if "path=" not in path:
                        return 200, [{"path": "README.md"}]
                return 200, []
            if method == "POST" and path.endswith("/repository/commits"):
                return 201, {"id": "d" * 40}
            if method == "GET" and "/merge_requests?" in path:
                return 200, []
            if method == "POST" and path.endswith("/merge_requests"):
                return 201, {"iid": 7, "web_url": "https://gitlab.com/team/shop/-/merge_requests/7"}
            raise AssertionError(f"Unexpected GitLab call: {method} {path}")

    gl_res = Publisher("https://gitlab.com/team/shop", TOKEN, FakeGitLabHTTP()).publish_changeset(
        [
            FileChange(action="update", path="src/app.py", content="print('v2')\n"),
            FileChange(action="update", path="tests/test_app.py", content="assert True\n"),
            FileChange(action="update", path="README.md", content="# Updated\n"),
            FileChange(action="create", path="docs/spec.md", content="# Spec\n"),
        ],
        "feat/multi",
        "Multi-dir update",
        pull_request=PullRequestSpec(title="Multi-dir", body="Body", draft=True),
    )
    assert gl_res["pr_created"] is True
    assert gl_res["pr_number"] == 7
    commit_payload = next(p for m, u, p in gl_calls if u.endswith("/repository/commits"))
    actions_by_path = {a["file_path"]: a["action"] for a in commit_payload["actions"]}
    assert actions_by_path == {
        "src/app.py": "update",
        "tests/test_app.py": "update",
        "README.md": "update",
        "docs/spec.md": "create",
    }
    mr_payload = next(p for m, u, p in gl_calls if u.endswith("/merge_requests") and m == "POST")
    assert mr_payload["title"].startswith("Draft: ")
