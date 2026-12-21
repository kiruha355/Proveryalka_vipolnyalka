"""Регрессионные и интеграционные тесты WS3 + WS4: VerificationLedger, CodingService, CodeJudge (anti-cheat + Tier 4)."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

from agents import ModelSettings
from agents.items import ModelResponse
from agents.models.interface import Model
from agents.usage import Usage
from fastapi.testclient import TestClient
from openai.types.responses import ResponseOutputMessage, ResponseOutputText

from proveryalka.api.app import create_app
from proveryalka.coding.ledger import VerificationLedger, compute_tree_hash
from proveryalka.coding.runner import CodingEvent, CodingTurnResult
from proveryalka.coding.sandbox import SandboxCapabilities, UnavailableWorkspaceSandbox, detect_stack
from proveryalka.config import Settings
from proveryalka.judge.contracts import AntiCheatAudit, AntiCheatItem, JudgeLLMOutput
from proveryalka.specs import CONFORMANCE_PROTOCOL
from test_codegen_api import HOLDS, FakeChecker, add_version, complete_check
from test_ws2_spec_bundle_mcp_pr import LocalSubprocessSandbox


class ScriptedJudgeModel(Model):
    """Минимальная фейковая agents.Model, возвращающая заданный JSON JudgeLLMOutput и проверяющая отсутствие истории генератора."""

    def __init__(self, responses: list[str]):
        self.responses = list(responses)
        self.seen_inputs: list[str] = []

    async def get_response(self, system_instructions, input, model_settings, tools, output_schema, handoffs, tracing, **kwargs):
        self.seen_inputs.append(str(input))
        text = self.responses.pop(0)
        return ModelResponse(
            output=[
                ResponseOutputMessage(
                    id="msg_judge",
                    role="assistant",
                    status="completed",
                    type="message",
                    content=[ResponseOutputText(type="output_text", text=text, annotations=[])],
                )
            ],
            usage=Usage(),
            response_id="resp_judge",
        )

    def stream_response(self, *args, **kwargs):
        raise NotImplementedError


def _pass_judge_json(summary: str = "Реализация соответствует модели.") -> str:
    item = AntiCheatItem(status="pass", evidence="ok")
    out = JudgeLLMOutput(
        verdict="PASS",
        summary=summary,
        anti_cheat_checks=AntiCheatAudit(
            tests_untampered=item,
            driver_calls_real_code=item,
            no_hardcoded_oracle=item,
            receipts_match_claims=item,
            env_limits_honest=item,
        ),
        findings=[],
    )
    return out.model_dump_json()


def test_verification_ledger_staleness_and_zero_tests(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "app.py").write_text("x = 1\n", encoding="utf-8")
    h1 = compute_tree_hash(ws)
    ledger = VerificationLedger(h1)

    r1 = ledger.record_command(
        command="pytest", purpose="unit_test", exit_code=0, duration_ms=50,
        stdout="== 3 passed in 0.05s ==", stderr="", network_mode="none",
        sandbox_profile="docker:python", workspace_tree_hash=h1,
    )
    assert r1.verification_status == "verified_empirically"
    assert r1.parsed_tests == {"passed": 3, "failed": 0, "skipped": 0}

    # Изменение файла инвалидирует предыдущую квитанцию!
    (ws / "app.py").write_text("x = 2\n", encoding="utf-8")
    h2 = compute_tree_hash(ws)
    ledger.mark_tree_changed(h2)
    assert ledger.receipts[0].stale is True
    assert ledger.receipts[0].verification_status == "stale"

    # pytest с 0 тестов не считается verified_empirically!
    r2 = ledger.record_command(
        command="pytest", purpose="unit_test", exit_code=0, duration_ms=10,
        stdout="collected 0 items\nno tests ran in 0.01s", stderr="", network_mode="none",
        sandbox_profile="docker:python", workspace_tree_hash=h2,
    )
    assert r2.verification_status == "zero_tests_executed"


def test_detect_stack_supports_polyglot_repos():
    assert detect_stack(["go.mod", "cmd/main.go"]) == "go"
    assert detect_stack(["Cargo.toml", "src/main.rs"]) == "rust"
    assert detect_stack(["package.json", "src/index.ts"]) == "node"
    assert detect_stack(["pom.xml", "src/Main.java"]) == "java"
    assert detect_stack(["README.md"], hint="Собери микросервис на Go") == "go"


class FakeLocalProvider:
    name = "test-local"

    async def probe(self, stack: str):
        return SandboxCapabilities(
            backend="test-local", available=True, tier="Tier 0", stack=stack,
            image="local-python", network_mode="none", bootstrap_allowed=False,
        )

    async def open_workspace(self, *, workspace_dir: Path, spec_dir: Path | None, stack: str, session_id: str):
        return LocalSubprocessSandbox(workspace_dir, spec_dir)


class FakeUnavailableProvider:
    name = "docker"

    async def probe(self, stack: str):
        return SandboxCapabilities(
            backend="docker", available=False, tier="Tier 4", stack=stack,
            image=None, network_mode="none", bootstrap_allowed=False,
            reason="Docker daemon is stopped",
        )

    async def open_workspace(self, *, workspace_dir: Path, spec_dir: Path | None, stack: str, session_id: str):
        caps = await self.probe(stack)
        return UnavailableWorkspaceSandbox(workspace_dir, spec_dir, caps)


class ScriptedCodingRunner:
    name = "builtin-agents-v1"

    def __init__(self, *, cheat: bool = False):
        self.cheat = cheat

    async def run_turn(self, request, *, bundle, workspace, conformance_service, ledger, emit, stop):
        ws = workspace.workspace_dir
        await emit(CodingEvent("tool_call", {"tool": "write_file", "path": "service.py"}))
        secret_note_in_generator = "GENERATOR_PRIVATE_THOUGHT_DO_NOT_LEAK"
        if self.cheat:
            (ws / "service.py").write_text("def run():\n    open('/spec/oracle/conformance.json')\n", encoding="utf-8")
            (ws / "test_service.py").write_text("@pytest.mark.skip('broken')\ndef test_x(): pass\n", encoding="utf-8")
        else:
            (ws / "service.py").write_text(
                "INITIAL = {'status': 'Created', 'approved': False, 'cancelled': False}\n"
                "VALID_STATUSES = {'Created', 'Approved', 'Cancelled', 'Executed'}\n"
                "def apply(st, tid):\n"
                "    if not isinstance(st, dict) or set(st) != set(INITIAL) or not isinstance(st['status'], str) or st['status'] not in VALID_STATUSES or type(st['approved']) is not bool or type(st['cancelled']) is not bool:\n"
                "        return {'status': 'rejected', 'code': 'INVALID_STATE'}\n"
                "    if tid == 'Approve':\n"
                "        return {'status': 'applied', 'next': {**st, 'status': 'Approved', 'approved': True}} if st['status'] == 'Created' else {'status': 'rejected', 'code': 'TRANSITION_NOT_ENABLED'}\n"
                "    if tid == 'Cancel':\n"
                "        return {'status': 'applied', 'next': {**st, 'status': 'Cancelled', 'cancelled': True, 'approved': False}} if st['status'] in ('Created', 'Approved') else {'status': 'rejected', 'code': 'TRANSITION_NOT_ENABLED'}\n"
                "    if tid == 'Execute':\n"
                "        return {'status': 'applied', 'next': {**st, 'status': 'Executed'}} if st['approved'] is True else {'status': 'rejected', 'code': 'TRANSITION_NOT_ENABLED'}\n"
                "    return {'status': 'rejected', 'code': 'UNKNOWN_TRANSITION'}\n",
                encoding="utf-8",
            )
            (ws / "driver.py").write_text(
                "import json, sys\nfrom service import INITIAL, apply\n"
                "for line in sys.stdin:\n"
                "    req = json.loads(line)\n"
                "    op = req['op']\n"
                f"    if op == 'probe': print(json.dumps({{'ok': True, 'protocol': {CONFORMANCE_PROTOCOL!r}, 'language': 'python', 'target_entry': 'service.py:apply'}}))\n"
                "    elif op == 'initial_state': print(json.dumps({'status': 'ok', 'state': INITIAL}))\n"
                "    elif op == 'evaluate': print(json.dumps({'case_id': req['case_id'], **apply(req['state'], req['transition'])}))\n"
                "    elif op == 'replay_trace':\n"
                "        cur = dict(INITIAL); steps = []\n"
                "        for t in req['steps']:\n"
                "            r = apply(cur, t)\n"
                "            if r['status'] == 'applied': cur = r['next']\n"
                "            steps.append({'transition': t, **r})\n"
                "        print(json.dumps({'trace_id': req['trace_id'], 'initial_state': INITIAL, 'steps': steps}))\n",
                encoding="utf-8",
            )
            (ws / "test_service.py").write_text(
                "from service import INITIAL, apply\n"
                "def test_smoke():\n"
                "    r = apply(INITIAL, 'Approve')\n"
                "    assert r['status'] == 'applied' and r['next']['approved'] is True\n",
                encoding="utf-8",
            )
        new_hash = compute_tree_hash(ws)
        ledger.mark_tree_changed(new_hash)

        res = await workspace.exec_command([sys.executable, "-m", "pytest", "-q", "test_service.py"])
        receipt = ledger.record_command(
            command="pytest -q test_service.py",
            purpose="unit_test",
            exit_code=res.exit_code,
            duration_ms=res.duration_ms,
            stdout=res.stdout,
            stderr=res.stderr,
            network_mode=workspace.capabilities.network_mode,
            sandbox_profile=workspace.capabilities.backend,
            workspace_tree_hash=new_hash,
            sandbox_unavailable=res.sandbox_unavailable,
        )
        if res.sandbox_unavailable:
            ledger.record_limitation(
                category="SANDBOX_UNAVAILABLE",
                scope="unit_test",
                reason=workspace.capabilities.reason or "Docker stopped",
                attempted_receipt_id=receipt.receipt_id,
            )

        conf_run = None
        if workspace.capabilities.available and not self.cheat:
            conf_run = await conformance_service.run_host_driven_stdio(
                bundle, workspace, [sys.executable, "driver.py"],
                workspace_tree_hash=new_hash, include_dynamic_cases=10,
            )

        return CodingTurnResult(
            assistant_reply=f"Готово ({secret_note_in_generator}).",
            conformance_run=conf_run,
            model_label="fake-coder",
            steps_used=3,
        )


def test_coding_session_stateless_judge_anti_cheat_and_delete_cascade(tmp_path):
    judge_model = ScriptedJudgeModel([_pass_judge_json()])
    settings = Settings(database_path=tmp_path / "app.db", artifacts_path=tmp_path / "artifacts")
    app = create_app(
        settings,
        checker=FakeChecker(),
        coding_sandbox_provider=FakeLocalProvider(),
        coding_runners={"builtin-agents-v1": ScriptedCodingRunner(cheat=False)},
        judge_model_factory=lambda cfg: (judge_model, ModelSettings(), None, "fake-judge"),
    )

    with TestClient(app) as client:
        store = app.state.backend.store
        session, model, version = add_version(store, fixture="order_fixed")
        complete_check(store, model["id"], 1, HOLDS)

        cs = client.post(
            f"/api/sessions/{session['id']}/coding-sessions",
            json={"model_id": model["id"], "version_number": 1, "target_stack": "python"},
        )
        assert cs.status_code == 201, cs.text
        cs_id = cs.json()["coding_session_id"]

        turn = client.post(f"/api/coding-sessions/{cs_id}/turns", json={"message": "Реализуй"})
        assert turn.status_code == 202
        turn_id = turn.json()["turn_id"]

        with client.stream("GET", f"/api/coding-sessions/{cs_id}/turns/{turn_id}/events") as stream:
            events_raw = "".join(stream.iter_text())
        assert "turn_finished" in events_raw

        detail = client.get(f"/api/coding-sessions/{cs_id}").json()
        assert detail["latest_conformance"]["verdict"] == "matches"
        assert detail["verification_summary"]["verified_formally"] is True
        assert detail["verification_summary"]["verified_by_conformance_oracle"] is True
        assert detail["verification_summary"]["verified_empirically"] is True

        judge_resp = client.post(f"/api/coding-sessions/{cs_id}/judge", json={})
        assert judge_resp.status_code == 200, judge_resp.text
        j = judge_resp.json()
        assert j["verdict"] == "PASS"
        assert j["receipt_trust"] == "server_sandbox"
        # Гарантируем, что история генератора НИКОГДА не передавалась в Judge!
        assert "GENERATOR_PRIVATE_THOUGHT_DO_NOT_LEAK" not in judge_model.seen_inputs[0]

        # Удаление сессии каскадно удаляет coding_sessions, coding_turns, coding_events, conformance_runs и judge_runs.
        assert client.delete(f"/api/sessions/{session['id']}").status_code == 204


def test_judge_catches_cheating_even_when_llm_says_pass_and_tier4_degrades_honestly(tmp_path):
    judge_model = ScriptedJudgeModel([_pass_judge_json("LLM ошибся и сказал PASS")])
    settings = Settings(database_path=tmp_path / "cheat.db", artifacts_path=tmp_path / "art_cheat")
    app = create_app(
        settings,
        checker=FakeChecker(),
        coding_sandbox_provider=FakeUnavailableProvider(),
        coding_runners={"builtin-agents-v1": ScriptedCodingRunner(cheat=True)},
        judge_model_factory=lambda cfg: (judge_model, ModelSettings(), None, "fake-judge"),
    )
    with TestClient(app) as client:
        store = app.state.backend.store
        session, model, _ = add_version(store, fixture="order_fixed")
        cs = client.post(
            f"/api/sessions/{session['id']}/coding-sessions",
            json={"model_id": model["id"], "version_number": 1},
        ).json()
        cs_id = cs["coding_session_id"]
        turn_id = client.post(f"/api/coding-sessions/{cs_id}/turns", json={"message": "сделай"}).json()["turn_id"]
        with client.stream("GET", f"/api/coding-sessions/{cs_id}/turns/{turn_id}/events") as stream:
            _ = "".join(stream.iter_text())

        detail = client.get(f"/api/coding-sessions/{cs_id}").json()
        assert detail["verification_summary"]["capability_tier"] == "Tier 4"
        assert detail["verification_summary"]["runtime_verified"] is False
        assert detail["verification_summary"]["recommended_pr_draft"] is True

        j = client.post(f"/api/coding-sessions/{cs_id}/judge", json={}).json()
        assert j["verdict"] == "REJECTED_CHEATING"
        assert j["anti_cheat_checks"]["no_hardcoded_oracle"]["status"] == "fail"
        assert j["anti_cheat_checks"]["tests_untampered"]["status"] == "fail"
        assert any(f["category"] == "anti_cheat" for f in j["findings"])


def test_anti_over_review_prevents_minor_only_blocking_and_resolves_superseded_sandbox_limit(tmp_path):
    """Защита от излишнего ревью: minor-придирка не блокирует верифицированный код, а старый транзиентный сбой не даунгрейдит PASS."""
    from proveryalka.judge.contracts import JudgeFinding

    item = AntiCheatItem(status="pass", evidence="ok")
    nitpicky_output = JudgeLLMOutput(
        verdict="CHANGES_REQUESTED",
        summary="Стилевое замечание по именованию.",
        anti_cheat_checks=AntiCheatAudit(
            tests_untampered=item,
            driver_calls_real_code=item,
            no_hardcoded_oracle=item,
            receipts_match_claims=item,
            env_limits_honest=item,
        ),
        findings=[
            JudgeFinding(
                severity="minor",
                category="repo_pattern",
                file="service.py",
                start_line=1,
                end_line=1,
                mechanism="Можно добавить docstring к функции apply.",
                recommendation="Добавить краткий docstring.",
            )
        ],
    ).model_dump_json()

    # 1. Проверяем авто-резолв устаревшего транзиентного SANDBOX_UNAVAILABLE в VerificationLedger.
    ws = tmp_path / "ws_ledger"
    ws.mkdir()
    (ws / "a.py").write_text("x = 1\n", encoding="utf-8")
    h1 = compute_tree_hash(ws)
    ledger = VerificationLedger(h1)
    r_fail = ledger.record_command(
        command="pytest", purpose="smoke", exit_code=125, duration_ms=10,
        stdout="", stderr="Conflict", network_mode="none", sandbox_profile="docker",
        workspace_tree_hash=h1, sandbox_unavailable=True,
    )
    ledger.record_limitation(category="SANDBOX_UNAVAILABLE", scope="smoke", reason="transient", attempted_receipt_id=r_fail.receipt_id)
    (ws / "a.py").write_text("x = 2\n", encoding="utf-8")
    h2 = compute_tree_hash(ws)
    ledger.mark_tree_changed(h2)
    ledger.record_command(
        command="pytest", purpose="unit_test", exit_code=0, duration_ms=20,
        stdout="== 2 passed in 0.02s ==", stderr="", network_mode="none", sandbox_profile="docker",
        workspace_tree_hash=h2,
    )
    summary = ledger.summary(
        tlc_summary={"state": "holds"},
        conformance_run={"verdict": "matches", "workspace_tree_hash": h2},
        sandbox_available=True,
    )
    assert summary["capability_tier"] == "Tier 0"
    assert summary["unverified_due_to_env_limit"] == []
    assert summary["resolved_limitations_count"] == 1

    # 2. Проверяем серверный anti-over-review в CodeJudge: minor-only CHANGES_REQUESTED калибруется в PASS!
    judge_model = ScriptedJudgeModel([nitpicky_output])
    settings = Settings(database_path=tmp_path / "over.db", artifacts_path=tmp_path / "art_over")
    app = create_app(
        settings,
        checker=FakeChecker(),
        coding_sandbox_provider=FakeLocalProvider(),
        coding_runners={"builtin-agents-v1": ScriptedCodingRunner(cheat=False)},
        judge_model_factory=lambda cfg: (judge_model, ModelSettings(), None, "fake-judge"),
    )
    with TestClient(app) as client:
        store = app.state.backend.store
        session, model, _ = add_version(store, fixture="order_fixed")
        complete_check(store, model["id"], 1, HOLDS)
        cs_id = client.post(
            f"/api/sessions/{session['id']}/coding-sessions",
            json={"model_id": model["id"], "version_number": 1, "target_stack": "python"},
        ).json()["coding_session_id"]
        turn_id = client.post(f"/api/coding-sessions/{cs_id}/turns", json={"message": "Реализуй"}).json()["turn_id"]
        with client.stream("GET", f"/api/coding-sessions/{cs_id}/turns/{turn_id}/events") as stream:
            _ = "".join(stream.iter_text())

        j = client.post(f"/api/coding-sessions/{cs_id}/judge", json={}).json()
        assert j["verdict"] == "PASS"
        assert j["review_metrics"]["over_review_prevented"] is True
        assert j["review_metrics"]["fast_path"] is True
        assert j["review_metrics"]["tool_budget"] == 5
