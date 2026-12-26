"""Регрессионные и интеграционные тесты WS3 + WS4: VerificationLedger, CodingService, CodeJudge (anti-cheat + Tier 4)."""
from __future__ import annotations

import io
import shutil
import sys
import zipfile
from pathlib import Path

from agents import ModelSettings
from agents.items import ModelResponse
from agents.models.interface import Model
from agents.usage import Usage
from fastapi.testclient import TestClient
from openai.types.responses import ResponseOutputMessage, ResponseOutputText

from proveryalka.api.app import create_app
from proveryalka.coding.ledger import (
    VerificationLedger, compute_tree_hash, diff_files, file_hashes, publication_changes,
)
from proveryalka.coding.python_project import PythonProject
from proveryalka.coding.runner import CodingEvent, CodingTurnResult
from proveryalka.coding.sandbox import SandboxCapabilities, UnavailableWorkspaceSandbox, detect_stack
from proveryalka.config import Settings
from proveryalka.judge.contracts import AntiCheatAudit, AntiCheatItem, JudgeLLMOutput
from proveryalka.judge.service import run_static_anti_cheat_checks
from proveryalka.sources.repositories import RepositoryService
from proveryalka.specs import CONFORMANCE_PROTOCOL
from test_repositories import GitFixture, REMOTE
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
        stdout="--- FAIL: previous operation\n== 3 passed in 0.05s ==", stderr="", network_mode="none",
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


def test_go_verbose_report_confirms_only_the_same_test_target():
    ledger = VerificationLedger("tree")

    def run(command, output, status=0, purpose="unit_test"):
        ledger.record_command(command=command, purpose=purpose, exit_code=status, duration_ms=20,
                              stdout=output, stderr="", network_mode="none", sandbox_profile="docker:go",
                              workspace_tree_hash=ledger.current_tree_hash)
        return ledger.summary(tlc_summary={"state": "holds"}, sandbox_available=True,
                              conformance_run={"verdict": "matches", "workspace_tree_hash": ledger.current_tree_hash})

    terse = "?   example/cmd  [no test files]\nok   example  0.001s\n"
    verbose = (
        "=== RUN   TestOpen\n    example_test.go:12: recovered after 1 error\n5 passed\n"
        "--- PASS: TestOpen (0.00s)\nPASS\nok   example  0.001s\n"
    )
    assert run("go test ./...", terse)["unconfirmed_tests"]
    assert run("go test -count=1 ./...", terse)["recommended_pr_draft"]
    assert run("gofmt -w . && go vet ./... && go test ./...", terse)["unconfirmed_tests"]
    result = run("go test -v -count=1 ./...", verbose)
    assert result["tests_passed"] and not result["recommended_pr_draft"]
    assert ledger.receipts[-1].parsed_tests == {"passed": 1, "failed": 0, "skipped": 0}
    assert len(ledger.receipts) == 4
    run("go vet ./... && go test ./...", "Command timed out", 124)
    assert not run("go test -v ./...", verbose)["tests_passed"]
    run("go vet ./...", "", purpose="lint")
    assert run("go test -v ./...", verbose)["tests_passed"]
    run("go test -run '^TestOpen$' ./...", "? example/cmd [no test files]\n--- FAIL: TestOpen (0.00s)\n", 1)
    assert ledger.receipts[-1].parsed_tests["failed"] == 1
    assert run("go test -v '-run=^TestOpen$' ./...", verbose)["tests_passed"]
    ledger.mark_tree_changed("updated")
    run("go test -v -run Missing ./...", "ok   example  0.001s  [no tests to run]\n")
    assert not run("go test -v ./...", verbose)["tests_passed"]


def test_library_smoke_does_not_confirm_a_legacy_python_console():
    project = PythonProject.from_snapshot("python", {
        "setup.py": b"""print 'preparing package'
setup(description='literal )',
      entry_points={'console_scripts': ['demo=pkg:main [cli]']})
""",
        "src/pkg/__init__.py": b"def main():\n    print 'started'\n",
    })
    ledger = VerificationLedger("tree", python_project=project)

    def run(profile, purpose, script=None):
        command = "python tests.py" if purpose == "unit_test" else "python -c 'from pkg import api; api.start()'"
        ledger.record_command(command=script or command,
                              purpose=purpose, exit_code=0, duration_ms=20, stdout="started",
                              stderr="Ran 2 tests in 0.003s\n\nOK\n" if purpose == "unit_test" else "",
                              network_mode="none", sandbox_profile=profile, console_script=script,
                              workspace_tree_hash="tree")
        return ledger.summary(tlc_summary={"state": "holds"}, sandbox_available=True, require_smoke=True,
                              conformance_run={"verdict": "matches", "workspace_tree_hash": "tree"})

    run("docker:python:3.12", "unit_test")
    assert not run("docker:python:3.12", "smoke")["runtime_verified"]
    assert not run("docker:python2:2.7", "unit_test")["runtime_verified"]
    assert run("docker:python2:2.7", "smoke")["recommended_pr_draft"]
    assert run("docker:python2:2.7", "smoke", "demo")["runtime_verified"]


def test_python_console_excludes_plugins_and_honors_the_declared_runtime():
    files = {"setup.cfg": b"""[metadata]
classifiers = Programming Language :: Python :: 2.7
[options]
python_requires = >=2.7, <3
[options.entry_points]
console_scripts =
    demo = pkg:main
pytest11 =
    plugin = pkg:hook
"""}
    assert PythonProject.from_snapshot("python", files) == PythonProject(True, {"demo": "pkg:main"})
    files["pyproject.toml"] = b'[project]\nrequires-python = ">=3.9"\nscripts = { demo = "pkg.cli:main" }\n'
    assert PythonProject.from_snapshot("python", files) == PythonProject(False, {"demo": "pkg.cli:main"})


def test_repository_needs_a_successful_launch_on_the_tested_code():
    ledger = VerificationLedger("tree")

    def summary(verdict="matches"):
        return ledger.summary(tlc_summary={"state": "holds"}, sandbox_available=True, require_smoke=True,
                              conformance_run={"verdict": verdict, "workspace_tree_hash": ledger.current_tree_hash})

    def record(purpose, command, status, output):
        ledger.record_command(command=command, purpose=purpose, exit_code=status, duration_ms=10,
                              stdout=output, stderr="", network_mode="none", sandbox_profile="python",
                              workspace_tree_hash=ledger.current_tree_hash)

    record("unit_test", "python tests.py", 0, "Ran 20 tests in 0.020s\n\nOK")
    assert summary()["tests_passed"] and not summary()["runtime_verified"]
    record("smoke", "python app.py", 1, "ImportError")
    assert summary()["recommended_pr_draft"]
    record("smoke", "python app.py", 0, "red")
    assert summary()["runtime_verified"] and not summary()["recommended_pr_draft"]
    partial = summary("partial")
    assert partial["runtime_verified"] and not partial["verified_by_conformance_oracle"]
    assert partial["recommended_pr_draft"]
    ledger.mark_tree_changed("updated")
    record("unit_test", "python tests.py", 0, "Ran 21 tests in 0.010s\n\nOK")
    assert not summary()["runtime_verified"] and summary()["recommended_pr_draft"]


def test_import_node_project_and_export_its_sources(tmp_path):
    repo = GitFixture(tmp_path / "git")
    files = {"package.json": "{}", "src/app.mjs": "export const x = 1", "test/app.test.mjs": "import '../src/app.mjs'"}
    for path, content in files.items():
        repo.write(path, content)
    commit = repo.commit()
    app = create_app(Settings(database_path=tmp_path / "db", artifacts_path=tmp_path / "artifacts"))
    with TestClient(app) as client:
        store = app.state.coding.store
        session, model, _ = add_version(store)
        snapshot = RepositoryService(store, transport=repo).import_snapshot(session["id"], {"remote_url": REMOTE}, "import")
        url = f"/api/sessions/{session['id']}/coding-sessions"
        response = client.post(url, json={"model_id": model["id"], "version_number": 1, "snapshot_id": snapshot["id"]})
        assert response.status_code == 201
        view = response.json()
        assert view["base_commit_sha"] == commit and view["sandbox_profile"] == "node"
        cid = view["coding_session_id"]
        with zipfile.ZipFile(io.BytesIO(client.get(f"/api/coding-sessions/{cid}/project.zip").content)) as project:
            assert {name: project.read(name).decode() for name in project.namelist()} == files
        assert client.get(url + "?summary=true").json()["coding_sessions"][0]["total_changed"] == 0
        base = f"/api/coding-sessions/{cid}"
        initial = client.get(f"{base}/files").json()
        assert view["workspace_file_count"] == len(initial["files"]) == len(files)
        workspace = app.state.coding.workspaces_root / cid / "workspace"
        (workspace / "src/app.mjs").write_bytes(b"export const x = 2\r\n")
        (workspace / "asset.bin").write_bytes(b"\0\xff")
        index = client.get(f"{base}/files").json()
        changes = {f["path"]: f["change"] for f in index["files"] if f["change"]}
        assert changes == {"src/app.mjs": "updated", "asset.bin": "created"}
        assert client.get(f"{base}/files/asset.bin").json()["content"] is None
        assert client.get(f"{base}/files/src/app.mjs").json()["content"] == "export const x = 2\r\n"
        assert client.get(f"{base}/project.zip", params={"expected_tree": initial["workspace_tree_hash"]}).status_code == 409
        outdated = client.post(f"{base}/publish-pr", json={
            "expected_publication_revision": view["publication_revision"], "remote_url": "https://example.invalid/org/project",
            "token": "local-test-only", "branch": "changes",
        })
        assert outdated.status_code == 409 and outdated.json()["error"]["code"] == "PUBLICATION_CHANGED"
        current = client.get(f"{base}/project.zip", params={"expected_tree": index["workspace_tree_hash"]})
        with zipfile.ZipFile(io.BytesIO(current.content)) as archive:
            assert {f["path"]: f["sha256"] for f in index["files"]} == file_hashes({p: archive.read(p) for p in archive.namelist()})
        assert client.delete(f"/api/sessions/{session['id']}").status_code == 204
        assert not (app.state.coding.workspaces_root / cid).exists()


def test_copied_project_reads_its_own_workspace(tmp_path):
    source = tmp_path / "source"
    copy = tmp_path / "copy"
    source.mkdir()
    app = create_app(Settings(database_path=source / "db", artifacts_path=source / "artifacts"))
    with TestClient(app) as client:
        session, model, _ = add_version(app.state.coding.store)
        url = f"/api/sessions/{session['id']}/coding-sessions"
        cid = client.post(url, json={"model_id": model["id"], "version_number": 1}).json()["coding_session_id"]
        path = Path("artifacts", "coding_workspaces", cid, "workspace", "app.py")
        (source / path).write_text("original")
    shutil.copytree(source, copy)
    (copy / path).write_text("copy")
    restored = create_app(Settings(database_path=copy / "db", artifacts_path=copy / "artifacts"))
    with TestClient(restored) as client:
        base = f"/api/coding-sessions/{cid}"
        assert client.get(f"{base}/files/app.py").json()["content"] == "copy"
        assert client.get(url).json()["coding_sessions"][0]["workspace_tree_hash"] == compute_tree_hash((copy / path).parent)
        with zipfile.ZipFile(io.BytesIO(client.get(f"{base}/project.zip").content)) as archive:
            assert archive.read("app.py") == b"copy"


def test_unittest_stderr_confirms_only_executed_tests():
    ledger = VerificationLedger("tree")
    for output, status, passed in (
        ("Ran 30 tests in 0.077s\n\nOK", "verified_empirically", 30),
        ("Ran 0 tests in 0.000s\n\nOK", "zero_tests_executed", 0),
        ("Ran 2 tests in 0.001s\n\nOK (skipped=1, expected failures=1)", "zero_tests_executed", 0),
        ("Ran 3 tests in 0.010s\n\nFAILED (failures=1, errors=1)", "failed", 1),
        ("Ran 1 test in 0.010s\n\nFAILED (unexpected successes=1)", "failed", 0),
        ("OK", "unconfirmed", None),
    ):
        receipt = ledger.record_command(command="python -m unittest discover -v", purpose="unit_test",
                                        stdout="", stderr=output, duration_ms=1, exit_code=0, network_mode="none",
                                        sandbox_profile="python", workspace_tree_hash="tree")
        assert receipt.verification_status == status
        assert (receipt.parsed_tests or {}).get("passed") == passed


def test_no_green_status_for_empty_node_suite_or_mismatch():
    ledger = VerificationLedger("tree")
    for purpose, output, status in (
        ("inspect", "src\n", "inspected"),
        ("unit_test", "# tests 0\n# pass 0\n# fail 0\n", "zero_tests_executed"),
        ("unit_test", "ℹ tests 1\nℹ pass 1\nℹ fail 0\n", "verified_empirically"),
    ):
        receipt = ledger.record_command(command="node --test" if purpose == "unit_test" else "ls", purpose=purpose,
                                        stdout=output, stderr="", duration_ms=1, exit_code=0, network_mode="none",
                                        sandbox_profile="node", workspace_tree_hash="tree")
        assert receipt.verification_status == status
    summary = ledger.summary(tlc_summary={"state": "holds"}, sandbox_available=True,
                             conformance_run={"verdict": "mismatch", "workspace_tree_hash": "tree"})
    assert summary["verified_empirically"] and not summary["runtime_verified"] and summary["recommended_pr_draft"]


def test_platform_test_and_documentation_are_not_tampering():
    diff, _ = diff_files({}, {
        "README.md": b"Do not read conformance.json\n",
        "test_ui.py": b"@pytest.mark.skipif(sys.platform != 'darwin', reason='macOS')\ndef test_ui(): assert ui()\n",
    })
    assert not run_static_anti_cheat_checks(diff=diff)["hard_cheating_findings"]


def test_republish_reverts_previous_additions_and_edits():
    previous = file_hashes({"one.py": b"added", "two.py": b"edited"})
    restored = {"two.py": b"original"}
    delta = publication_changes(previous, restored, file_hashes(restored))
    assert [(item.path, item.action) for item in delta] == [("one.py", "delete"), ("two.py", "update")]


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

        assert events_raw.index("judge_started") < events_raw.index("judge_finished") < events_raw.index("turn_finished")
        j = detail["latest_judge"]
        assert detail["turns"][-1]["judge_run_id"] == j["judge_run_id"]
        assert j["verdict"] == "PASS"
        assert j["receipt_trust"] == "server_sandbox"
        # Гарантируем, что история генератора НИКОГДА не передавалась в Judge!
        assert "GENERATOR_PRIVATE_THOUGHT_DO_NOT_LEAK" not in judge_model.seen_inputs[0]

        workspace = app.state.coding.workspaces_root / cs_id / "workspace"
        (workspace / "service.py").write_text("raise NotImplementedError")
        changed = client.get(f"/api/coding-sessions/{cs_id}").json()
        assert changed["latest_judge"] is None and changed["latest_conformance"] is None
        assert changed["verification_summary"]["conformance_verdict"] == "stale"
        assert changed["verification_summary"]["recommended_pr_draft"]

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

        j = detail["latest_judge"]
        assert j["verdict"] == "REJECTED_CHEATING"
        assert j["anti_cheat_checks"]["no_hardcoded_oracle"]["status"] == "fail"
        assert any(w["code"] == "TEST_SKIP" for w in j["static_audit"]["warnings"])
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
            events = "".join(stream.iter_text())

        assert "repair_started" not in events
        j = client.get(f"/api/coding-sessions/{cs_id}").json()["latest_judge"]
        assert j["verdict"] == "PASS"
        assert j["review_metrics"]["over_review_prevented"] is True
        assert j["review_metrics"]["fast_path"] is True
        assert j["review_metrics"]["tool_budget"] == 5
