"""Интеграционная регрессия на настоящих SANY/TLC.

Без Java и tla2tools.jar тесты пропускаются локально, но при PROVERYALKA_REQUIRE_TLC=1 (так в CI)
отсутствие движка — ошибка, а не успешная проверка.
"""
import asyncio
import json
import os
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from proveryalka.behavior import BehavioralModel
from proveryalka.checker import TLCChecker
from proveryalka.checker.__main__ import main as cli
from proveryalka.checker.runner import EngineUnavailable, detect_engine
from proveryalka.config import Settings
from proveryalka.verification import CommandChecker, check_behavior
from proveryalka.verification.checker import make_request
from proveryalka.verification.contracts import CheckLimits


ROOT = Path(__file__).resolve().parents[1]
MODELS = ROOT / "tests/fixtures/models"
EXPECTED = json.loads((MODELS / "expected.json").read_text(encoding="utf-8"))
JAR = Path(os.getenv("PROVERYALKA_TLA_JAR", ROOT / "tools/tla2tools.jar"))
JAVA = os.getenv("PROVERYALKA_JAVA", "java")


def engine_ready():
    try:
        asyncio.run(detect_engine(JAVA, JAR))
    except EngineUnavailable as error:
        return str(error)
    return None


PROBLEM = engine_ready()
if PROBLEM and os.getenv("PROVERYALKA_REQUIRE_TLC") == "1":
    raise RuntimeError(f"TLC обязателен в этом окружении, но недоступен: {PROBLEM}")
pytestmark = pytest.mark.skipif(PROBLEM is not None, reason=f"TLC недоступен: {PROBLEM}")


def load(name):
    return BehavioralModel.model_validate_json((MODELS / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture
def settings(tmp_path):
    return replace(Settings(), artifacts_path=tmp_path / "artifacts", java_path=JAVA, tla_jar=JAR, check_cache_path=None)


@pytest.fixture
def checker(settings):
    return TLCChecker(settings, cache=False)


def running_java(marker):
    output = subprocess.run(["ps", "-axo", "command"], capture_output=True, text=True).stdout
    return [line for line in output.splitlines() if "java" in line and marker in line]


CASES = [
    (model, prop, data)
    for model, entry in EXPECTED.items() if not model.startswith("_")
    for prop, data in entry["properties"].items()
]


@pytest.mark.parametrize("model_name, property_id, expected", CASES, ids=[f"{m}-{p}" for m, p, _ in CASES])
def test_reference_models(checker, model_name, property_id, expected):
    limits = CheckLimits(**expected.get("limits", {}))
    report = asyncio.run(check_behavior(load(model_name), checker, [property_id], limits))
    result = report.results[0]
    assert result.status == expected["status"], result.message
    assert report.engine is not None and report.engine.name == "TLC" and report.executed
    transitions = [step.transition_id for step in result.trace[1:]]
    if "trace" in expected:
        assert (transitions if result.trace else None) == expected["trace"]
    if model_name == "order_bug" and property_id == "NoCancelledExecution":
        assert [s.state["status"] for s in result.trace] == ["Created", "Approved", "Cancelled", "Executed"]
        assert result.trace[-1].state["cancelled"] is True
    if "trace_length" in expected:
        assert len(transitions) == expected["trace_length"]
    if "related_requirements" in expected:
        assert result.related_requirements == expected["related_requirements"]
    assert result.statistics.elapsed_seconds is not None
    if result.conclusive and len(result.trace) != 1:
        # При нарушении в начальном состоянии TLC статистику не печатает, и мы её не выдумываем.
        assert result.statistics.distinct_states is not None


def test_every_property_gets_its_own_run(checker):
    model = load("tickets")
    run = asyncio.run(checker.run(make_request(model)))
    statuses = {r.property_id: r.status for r in run.report.results}
    assert statuses == {p: d["status"] for p, d in EXPECTED["tickets"]["properties"].items()}
    manifest = json.loads((run.directory / "manifest.json").read_text())
    assert sorted(s["name"] for s in manifest["steps"]) == sorted(["sany"] + [f"tlc:{p.id}" for p in model.properties])


def test_static_model_error_never_starts_java(checker, settings):
    data = json.loads((MODELS / "stock.json").read_text(encoding="utf-8"))
    data["variables"][0]["domain"]["maximum"] = 2**30
    data["transitions"][1]["effects"][0]["value"] = {"kind": "binary", "op": "mul", "left": {"kind": "variable", "name": "free"}, "right": {"kind": "literal", "value": 4}}
    report = asyncio.run(check_behavior(BehavioralModel.model_validate(data), checker))
    result = report.results[0]
    assert result.status == "MODEL_INVALID" and not result.executed and result.engine is None
    assert "transitions.Return.effects[0].value" in result.message
    assert not (settings.artifacts_path / "checks").exists()


def test_depth_limit_does_not_hide_shallow_violation(checker):
    result = asyncio.run(check_behavior(load("order_bug"), checker, ["NoCancelledExecution"], CheckLimits(max_depth=3))).results[0]
    assert result.status == "PROPERTY_VIOLATED"
    result = asyncio.run(check_behavior(load("order_bug"), checker, ["NoCancelledExecution"], CheckLimits(max_depth=2))).results[0]
    assert result.status == "STATE_LIMIT_REACHED" and not result.conclusive and "max_depth=2" in result.message


def test_largest_accepted_limits_run_in_tlc(checker):
    # Раньше max_states=2^31 и max_depth=2^31-1 проходили валидацию и давали ENGINE_ERROR в TLC.
    limits = CheckLimits(max_states=2_147_483_647, max_depth=2_147_483_646)
    result = asyncio.run(check_behavior(load("order_bug"), checker, ["NoCancelledExecution"], limits)).results[0]
    assert result.status == "PROPERTY_VIOLATED" and result.engine.name == "TLC"


def test_timeout_stops_engine(checker):
    started = time.monotonic()
    run = asyncio.run(checker.run(make_request(load("grid"), limits=CheckLimits(timeout_seconds=3.0, max_states=100_000_000))))
    assert run.report.results[0].status == "TIMEOUT"
    assert time.monotonic() - started < 6
    assert not running_java(run.run_id)


def test_cancel_by_run_id(checker, settings):
    async def scenario():
        request = make_request(load("grid"), limits=CheckLimits(timeout_seconds=60.0, max_states=100_000_000))
        task = asyncio.create_task(checker.run(request, run_id="chk_cancelme"))
        cfg = settings.artifacts_path / "checks/chk_cancelme/properties/SumNonNegative/tlc.tmp"
        for _ in range(200):
            if cfg.exists():
                break
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.3)
        assert checker.cancel("chk_cancelme")
        return await task
    run = asyncio.run(scenario())
    result = run.report.results[0]
    assert result.status == "ENGINE_ERROR" and result.message.startswith("CANCELLED")
    assert not running_java("chk_cancelme")
    assert not checker.cancel("chk_cancelme")


def test_external_cancellation_kills_processes(checker, settings):
    async def scenario():
        request = make_request(load("grid"), limits=CheckLimits(timeout_seconds=60.0, max_states=100_000_000))
        task = asyncio.create_task(checker.run(request, run_id="chk_external"))
        await asyncio.sleep(1.5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(scenario())
    assert not running_java("chk_external")
    manifest = json.loads((settings.artifacts_path / "checks/chk_external/manifest.json").read_text())
    assert manifest["interrupted"] is True


def test_engine_crash_is_engine_error(settings):
    broken = TLCChecker(replace(settings, tlc_heap_mb=1), cache=False)
    result = asyncio.run(check_behavior(load("stock"), broken)).results[0]
    assert result.status == "ENGINE_ERROR" and result.executed and "SANY завершился с кодом" in result.message


def test_missing_engine_is_reported_not_passed(settings, tmp_path):
    missing = TLCChecker(replace(settings, tla_jar=tmp_path / "absent.jar"), cache=False)
    result = asyncio.run(check_behavior(load("stock"), missing)).results[0]
    assert result.status == "ENGINE_ERROR" and "ENGINE_UNAVAILABLE" in result.message and not result.executed


def test_parallel_runs_are_isolated(checker, settings):
    async def scenario():
        requests = [make_request(load(name)) for name in ("order_bug", "order_fixed", "tickets", "order_bug")]
        return await asyncio.gather(*(checker.run(request) for request in requests))
    runs = asyncio.run(scenario())
    assert len({run.directory for run in runs}) == 4
    assert runs[0].report.results[0].status == runs[3].report.results[0].status == "PROPERTY_VIOLATED"
    assert runs[1].report.results[0].status == "PROPERTY_HOLDS"
    for run in runs:
        assert not any(path.name.endswith(".tmp") or path.name == "states" for path in run.directory.rglob("*"))
        assert not running_java(run.run_id)


def test_bundle_is_complete_and_replayable(checker, capsys, monkeypatch, settings):
    run = asyncio.run(checker.run(make_request(load("order_bug"), ["NoCancelledExecution"])))
    names = {item["name"] for item in run.files()}
    assert {"request.json", "report.json", "Spec.tla", "sany.stdout.log",
            "properties/NoCancelledExecution/Spec.cfg", "properties/NoCancelledExecution/tlc.stdout.log",
            "properties/NoCancelledExecution/trace.json", "properties/NoCancelledExecution/changes.json"} <= names
    manifest = json.loads((run.directory / "manifest.json").read_text())
    assert manifest["engine"]["jar_sha256"] and manifest["limits"]["max_states"] == 100_000
    assert all(not part.startswith("/Users") for step in manifest["steps"] for part in step["command"][1:])
    monkeypatch.setenv("PROVERYALKA_ARTIFACTS_PATH", str(settings.artifacts_path))
    monkeypatch.setenv("PROVERYALKA_TLA_JAR", str(JAR))
    assert cli(["replay", str(run.directory)]) == 0
    assert "совпадает" in capsys.readouterr().out


def test_cache_marks_reused_results(settings):
    cached = TLCChecker(replace(settings, check_cache_path=settings.artifacts_path / "cache"))
    request = make_request(load("order_bug"))
    first = asyncio.run(cached.run(request))
    second = asyncio.run(cached.run(request))
    assert not first.cached and sorted(second.cached) == sorted(p.id for p in request.model.properties)
    assert all(r.message.startswith("[из кэша]") for r in second.report.results)
    assert [r.status for r in first.report.results] == [r.status for r in second.report.results]
    manifest = json.loads((second.directory / "manifest.json").read_text())
    assert manifest["steps"] == [] and manifest["cached_properties"]
    tighter = asyncio.run(cached.run(make_request(load("order_bug"), limits=CheckLimits(max_states=2))))
    assert not tighter.cached and tighter.report.results[0].status == "STATE_LIMIT_REACHED"


def test_command_checker_protocol(monkeypatch, settings):
    monkeypatch.setenv("PROVERYALKA_ARTIFACTS_PATH", str(settings.artifacts_path))
    monkeypatch.setenv("PROVERYALKA_TLA_JAR", str(JAR))
    monkeypatch.setenv("PROVERYALKA_CHECK_CACHE", "")
    command = CommandChecker([sys.executable, "-m", "proveryalka.checker"])
    report = asyncio.run(check_behavior(load("order_bug"), command, ["NoCancelledExecution"], version_id="v1"))
    assert report.results[0].status == "PROPERTY_VIOLATED" and report.version_id == "v1"


def test_agent_path_carries_statuses_requirements_and_steps(checker):
    from proveryalka.agent.verification import VerificationContext, VerificationOutcome, perform_check, render_verification

    async def scenario(name):
        events = []

        async def on_event(event):
            events.append(event)

        context = VerificationContext(request=make_request(load(name), ["NoCancelledExecution"], version_id=f"{name}-1"), checker=checker, on_event=on_event)
        await perform_check(context)
        outcome = VerificationOutcome(request=context.request, report=context.report, explanation=None, check_id=context.check_id)
        return outcome, [event.event for event in events], events[-1].report

    bug, bug_events, bug_report = asyncio.run(scenario("order_bug"))
    fixed, _, _ = asyncio.run(scenario("order_fixed"))
    assert bug_events == ["tool_started", "tool_finished"] and bug_report == bug.report
    text = render_verification(bug)
    assert "Движок: TLC" in text and "Тестовый адаптер" not in text
    for step in ("Шаг 1, Согласовать", "Шаг 2, Отменить", "Шаг 3, Исполнить", "Требование R3:"):
        assert step in text
    assert bug.report.results[0].related_requirements == ["R2", "R3", "R4", "R5"]
    assert fixed.report.results[0].status == "PROPERTY_HOLDS" and "Шаг 1" not in render_verification(fixed)


@pytest.mark.parametrize("name", sorted(name for name in EXPECTED if not name.startswith("_")))
def test_exported_specification_gives_the_same_verdicts(name, tmp_path, settings, checker):
    """Запускаем выгрузку в TLC и сравниваем все полученные в приложении вердикты."""
    from proveryalka.checker.export import export_specification

    model = load(name)
    report = asyncio.run(check_behavior(model, checker, None, CheckLimits()))
    statuses = {result.property_id: result.status for result in report.results}
    assert statuses == {key: prop["status"] for key, prop in EXPECTED[name]["properties"].items()}
    for item in export_specification(model, 1):
        (tmp_path / item["path"]).write_text(item["content"], encoding="utf-8")

    def clean(config, *options):
        run = subprocess.run([JAVA, "-Dfile.encoding=UTF-8", "-cp", str(JAR), "tlc2.TLC", *options, "-noGenerateSpecTE", "-config", config, "Spec.tla"],
                             cwd=tmp_path, capture_output=True, text=True, timeout=60, check=False)
        assert run.returncode in (0, 12), run.stdout
        if "MODEL_INVALID" in statuses.values():
            assert "Invariant TypeOK is violated" in run.stdout
        return run.returncode == 0

    if "STATE_LIMIT_REACHED" in statuses.values():
        # У решётки 9 млн состояний. Здесь проверяем исполнимость файлов,
        # а у ограниченной проверки нет вердикта для сравнения с полным обходом.
        assert clean("Spec.cfg", "-workers", "1", "-seed", "1", "-simulate", "num=1", "-depth", "5")
        return
    goals = {prop.id for prop in model.properties if prop.kind == "reachable"}
    assert clean("Spec.cfg") == all(status == "PROPERTY_HOLDS" for key, status in statuses.items() if key not in goals)
    for goal in goals:
        assert clean(f"Goal_{goal}.cfg") == (statuses[goal] == "PROPERTY_VIOLATED")


def test_case_distinct_goals_keep_both_configs_on_case_insensitive_volumes(settings):
    from proveryalka.checker.export import export_specification

    model = load("tickets")
    reachable, unreachable = [p for p in model.properties if p.kind == "reachable"]
    reachable.id, unreachable.id = "Full", "full"
    checker = TLCChecker(replace(settings, tlc_parallel=1, tlc_heap_mb=256))
    run = asyncio.run(checker.run(make_request(model, ["Full", "full"])))
    assert [r.status for r in run.report.results] == ["PROPERTY_HOLDS", "PROPERTY_VIOLATED"]

    configs = {f["path"]: f["content"] for f in export_specification(model, 1) if f["path"].startswith("Goal_")}
    artifacts = {p.name: (p / "Spec.cfg").read_text() for p in (run.directory / "properties").iterdir()}
    for files in (configs, artifacts):
        assert len({path.casefold() for path in files}) == 2
        assert {line for text in files.values() for line in text.splitlines() if line.startswith("INVARIANT p_")} == {
            "INVARIANT p_Full", "INVARIANT p_full",
        }


def test_rule_without_variables_gets_a_verdict(checker):
    model = load("order_fixed")
    literal = {"kind": "literal", "value": False}
    prop = type(model.properties[0]).model_validate({
        **model.properties[0].model_dump(), "id": "Constant", "kind": "invariant", "predicate": literal})
    model = model.model_copy(update={"properties": [prop]})
    assert asyncio.run(check_behavior(model, checker, ["Constant"])).results[0].status == "PROPERTY_VIOLATED"


def test_unbounded_counter_does_not_hide_violations_found_inside_the_domain(checker):
    def integer(op, value):
        return {"kind": "binary", "op": op, "left": {"kind": "variable", "name": "count"}, "right": {"kind": "literal", "value": value}}

    def change(identifier, op):
        return {"id": identifier, "name": identifier, "requirement_ids": ["r"], "guard": {"kind": "literal", "value": True},
                "effects": [{"variable": "count", "value": integer(op, 1)}]}

    def rule(identifier, kind, predicate):
        return {"id": identifier, "name": identifier, "requirement_ids": ["r"], "kind": kind, "predicate": predicate, "explanation": identifier}

    model = BehavioralModel.model_validate({
        "schema_version": "1.0", "name": "Склад", "sources": [{"id": "s", "session_id": "x", "text": "Текст"}],
        "requirements": [{"id": "r", "text": "Текст", "source_refs": [{"source_id": "s", "quote": "Текст", "start": 0, "end": 5}]}],
        "variables": [{"id": "count", "name": "Остаток", "requirement_ids": ["r"], "initial_value": 0,
                       "domain": {"kind": "integer", "minimum": -1, "maximum": 6}}],
        "transitions": [change("add", "add"), change("take", "sub")],
        "properties": [rule("Limit", "invariant", integer("le", 5)), rule("Full", "reachable", integer("eq", 4)),
                       rule("Wide", "invariant", integer("le", 100))],
    })
    limit, full, wide = asyncio.run(check_behavior(model, checker)).results
    assert limit.status == "PROPERTY_VIOLATED" and limit.trace[-1].state == {"count": 6}
    assert full.status == "PROPERTY_HOLDS" and len(full.trace) == 5
    # Внутри области нарушения нет, но перебор неполный: вывода о правиле нет.
    assert wide.status == "MODEL_INVALID" and "«take» выводит «Остаток» (count=-2)" in wide.message and not wide.trace


def test_tlc_rechecks_keep_historical_cases_and_current_oracle(tmp_path, settings):
    from proveryalka.api.backend import ApplicationBackend
    from proveryalka.specs import ConformanceService, SpecBundleService
    from proveryalka.storage.sqlite import SQLiteStore

    store = SQLiteStore(tmp_path / "app.db")
    store.initialize()
    backend = ApplicationBackend(store, replace(settings, check_cache_path=tmp_path / "cache"))
    bundles = SpecBundleService(store)

    def draft(fixture, parent=None):
        model = load(fixture)
        return store.save_model_draft({
            "parent": parent, "name": model.name, "source_text": model.sources[0].text,
            "requirements": {r.id: r.text for r in model.requirements},
            **model.model_dump(mode="json", include={"variables", "transitions", "properties"}),
        }, fixture)

    def check(number, prop, key, **limits):
        run = store.create_check(mid, number, {"property_ids": [prop], "limits": limits}, key)
        asyncio.run(backend.execute_check(run["run_id"]))
        return store.get_check(run["run_id"])["results"][0]["status"]

    first = draft("order_bug")
    mid = first["model_id"]
    assert check(1, "NoCancelledExecution", "full") == "PROPERTY_VIOLATED"
    parent = bundles.build_bundle(mid, 1)
    second = draft("order_fixed", first)
    unchecked = bundles.build_bundle(mid, 2)
    assert unchecked.tlc_report["state"] == "not_checked"
    assert check(2, "NoCancelledExecution", "holds") == "PROPERTY_HOLDS"
    checked = bundles.build_bundle(mid, 2)
    assert checked.conformance_sha256 == unchecked.conformance_sha256
    assert checked.review_hash != unchecked.review_hash
    assert check(2, "EndsProperly", "ends") == "PROPERTY_HOLDS"
    assert check(2, "CanExecute", "reach") == "PROPERTY_HOLDS"
    before = bundles.build_bundle(mid, 2)
    assert before.tlc_report["state"] == "holds"
    assert before.conformance_sha256 != checked.conformance_sha256
    assert before.regressions[0]["steps"] == ["Approve", "Cancel", "Execute"]
    assert "отказ на шаге 3" in before.spec_md
    challenge = ConformanceService(store).create_challenge(
        mid, 2, before.conformance_sha256, include_dynamic_cases=0, include_regressions=False,
    )
    assert challenge["traces"] == [{"trace_id": "tlc-CanExecute", "steps": ["Approve", "Execute"]}]
    assert challenge["coverage"]["tlc_traces_total"] == challenge["coverage"]["tlc_traces_available"] == 1

    assert check(1, "NoCancelledExecution", "shallow", max_depth=1) == "STATE_LIMIT_REACHED"
    assert bundles.build_bundle(mid, 1).tlc_report == parent.tlc_report
    assert bundles.build_bundle(mid, 2).regressions == before.regressions
    assert check(1, "NoCancelledExecution", "restore") == "PROPERTY_VIOLATED"
    assert check(2, "CanExecute", "repeat") == "PROPERTY_HOLDS"
    store.approve_version(mid, 2)
    after = bundles.build_bundle(mid, 2)
    assert after.approved and not before.approved
    assert after.conformance_sha256 == before.conformance_sha256
    assert after.review_hash == before.review_hash

    assert check(2, "NoCancelledExecution", "inconclusive", max_depth=1) == "STATE_LIMIT_REACHED"
    assert check(2, "CanExecute", "limited", max_depth=0) == "STATE_LIMIT_REACHED"
    limited = bundles.build_bundle(mid, 2)
    assert limited.tlc_report == after.tlc_report
    assert limited.conformance_sha256 == after.conformance_sha256
    assert limited.review_hash == after.review_hash

    draft("order_bug", second)
    assert bundles.build_bundle(mid, 3).regressions[0]["expectation"] == "unchanged_trajectory"


def test_edit_reuses_only_unchanged_formulas_and_isolates_reports(settings):
    checker = TLCChecker(replace(settings, check_cache_path=settings.artifacts_path / "cache"))
    model = load("order_bug")
    first = asyncio.run(checker.run(make_request(model)))
    first.report.results[0].trace[-1].state.clear()
    model.requirements[0].text += " (уточнено)"
    model.properties[1].predicate = model.properties[0].predicate
    request = make_request(model, version_id="edited")
    edited = asyncio.run(checker.run(request))
    assert set(edited.cached) == {model.properties[0].id, model.properties[2].id}
    assert edited.report.results[0].trace[-1].state["status"] == "Executed"
    assert edited.report.version_id == "edited"
    assert edited.report.spec_hash != first.report.spec_hash
    model.transitions[0].guard = model.transitions[1].guard
    assert not asyncio.run(checker.run(make_request(model))).cached
