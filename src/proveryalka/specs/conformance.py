"""Языконезависимый Conformance Oracle (proveryalka-conformance/1.0).

Сверяет ответы драйвера в Docker или результаты внешнего MCP-клиента.
"""
from __future__ import annotations

import json
import random
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from ..behavior import BehavioralModel, evaluate, initial_state, step
from ..behavior.contracts import BooleanDomain, EnumDomain, IntegerDomain
from ..services import ServiceError
from ..storage.sqlite import encode, now
from .bundle import SpecBundle, SpecBundleService

CONFORMANCE_PROTOCOL = "proveryalka-conformance/1.0"
CHALLENGE_TTL_MINUTES = 15
VALID_ERROR_CODES = frozenset({
    "UNKNOWN_TRANSITION",
    "TRANSITION_NOT_ENABLED",
    "EFFECT_OUT_OF_DOMAIN",
    "INVALID_STATE",
})
OUTCOME_TO_ERROR = {
    "not_enabled": "TRANSITION_NOT_ENABLED",
    "out_of_domain": "EFFECT_OUT_OF_DOMAIN",
}


def _random_domain_value(var, rng: random.Random):
    dom = var.domain
    if isinstance(dom, BooleanDomain):
        return rng.choice([False, True])
    if isinstance(dom, IntegerDomain):
        return rng.randint(dom.minimum, dom.maximum)
    if isinstance(dom, EnumDomain):
        return rng.choice(dom.values)
    return var.initial_value


def generate_dynamic_cases(model: BehavioralModel, *, seed: str, count: int = 30) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Генерирует на лету свежие (динамические) eval-кейсы и короткие случайные трассы из behavior.step()."""
    if count <= 0 or not model.transitions:
        return [], []
    rng = random.Random(seed)
    transitions = list(model.transitions)
    cases: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()

    # Сначала короткие случайные блуждания из initial_state, чтобы ловить реальные достижимые состояния.
    cur = initial_state(model)
    walk_steps = max(count // 2, 1)
    for i in range(walk_steps * 2):
        if len(cases) >= count // 2:
            break
        tr = rng.choice(transitions)
        pair_key = (encode(cur), tr.id)
        if pair_key not in seen_pairs:
            seen_pairs.add(pair_key)
            if not evaluate(tr.guard, cur):
                cases.append({
                    "id": f"dyn-{len(cases) + 1}",
                    "origin": "dynamic",
                    "state": dict(cur),
                    "transition": tr.id,
                    "outcome": "not_enabled",
                    "next": None,
                })
            else:
                try:
                    nxt = step(model, cur, tr.id)
                    cases.append({
                        "id": f"dyn-{len(cases) + 1}",
                        "origin": "dynamic",
                        "state": dict(cur),
                        "transition": tr.id,
                        "outcome": "applied",
                        "next": nxt,
                    })
                    cur = nxt
                except ValueError:
                    cases.append({
                        "id": f"dyn-{len(cases) + 1}",
                        "origin": "dynamic",
                        "state": dict(cur),
                        "transition": tr.id,
                        "outcome": "out_of_domain",
                        "next": None,
                    })
        else:
            # Сдвинем состояние или вернёмся к начальному.
            enabled = [t for t in transitions if evaluate(t.guard, cur)]
            if enabled:
                try:
                    cur = step(model, cur, rng.choice(enabled).id)
                except ValueError:
                    cur = initial_state(model)
            else:
                cur = initial_state(model)

    # Добиваем произвольными валидными состояниями из декартова произведения доменов.
    attempts = 0
    while len(cases) < count and attempts < count * 8:
        attempts += 1
        state = {var.id: _random_domain_value(var, rng) for var in model.variables}
        tr = rng.choice(transitions)
        pair_key = (encode(state), tr.id)
        if pair_key in seen_pairs:
            continue
        seen_pairs.add(pair_key)
        if not evaluate(tr.guard, state):
            outcome, nxt = "not_enabled", None
        else:
            try:
                outcome, nxt = "applied", step(model, state, tr.id)
            except ValueError:
                outcome, nxt = "out_of_domain", None
        cases.append({
            "id": f"dyn-{len(cases) + 1}",
            "origin": "dynamic",
            "state": state,
            "transition": tr.id,
            "outcome": outcome,
            "next": nxt,
        })

    # Один неизвестный переход и 2 случайные stateful-трассы для проверки replay_trace.
    cases.append({
        "id": "dyn-unknown-transition",
        "origin": "dynamic",
        "state": initial_state(model),
        "transition": "__proveryalka_unknown_transition__",
        "outcome": "unknown_transition",
        "next": None,
    })

    dyn_traces: list[dict[str, Any]] = []
    for t_idx in range(min(3, max(1, count // 10))):
        t_cur = initial_state(model)
        seq: list[str] = []
        expected_steps: list[dict[str, Any]] = []
        for _ in range(rng.randint(2, 5)):
            tr = rng.choice(transitions)
            seq.append(tr.id)
            if not evaluate(tr.guard, t_cur):
                expected_steps.append({"transition": tr.id, "status": "rejected", "code": "TRANSITION_NOT_ENABLED"})
            else:
                try:
                    nxt = step(model, t_cur, tr.id)
                    expected_steps.append({"transition": tr.id, "status": "applied", "next": nxt})
                    t_cur = nxt
                except ValueError:
                    expected_steps.append({"transition": tr.id, "status": "rejected", "code": "EFFECT_OUT_OF_DOMAIN"})
        dyn_traces.append({
            "trace_id": f"dyn-trace-{t_idx + 1}",
            "origin": "dynamic",
            "steps": seq,
            "initial_state": initial_state(model),
            "expected_steps": expected_steps,
        })

    return cases, dyn_traces


def _strict_json_equal(a: Any, b: Any) -> bool:
    """Точное сравнение JSON-значений: bool != int (True != 1, False != 0)."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_strict_json_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_strict_json_equal(x, y) for x, y in zip(a, b))
    return a == b


def _expected_outcome_for_case(case: dict[str, Any]) -> tuple[str, dict[str, Any] | None, str | None]:
    outcome = case["outcome"]
    if outcome == "applied":
        return "applied", case["next"], None
    if outcome == "unknown_transition":
        return "rejected", None, "UNKNOWN_TRANSITION"
    if outcome == "invalid_state":
        return "rejected", None, "INVALID_STATE"
    return "rejected", None, OUTCOME_TO_ERROR.get(outcome, "TRANSITION_NOT_ENABLED")


def _req_ids_for_transition(bundle: SpecBundle, transition_id: str | None) -> list[str]:
    if not transition_id:
        return []
    for tr in bundle.model.transitions:
        if tr.id == transition_id:
            return list(tr.requirement_ids)
    return []


def _scenario_rows(bundle: SpecBundle, size: int) -> list[dict[str, Any]]:
    return [r for r in bundle.conformance["rows"][:min(size, 48)] if r["origin"] == "reachable"]


def matched_transitions(bundle: SpecBundle, run: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Only the fixed prefix actually compared by the server, never dynamic or untested rows."""
    if (not run or run["verdict"] != "matches" or run["trust_level"] != "host_driven_sandbox"
            or run["conformance_sha256"] != bundle.conformance_sha256 or run["model_ref"] != bundle.model_ref):
        return []
    counts = run["counts"]
    size = counts.get("static_total", 0)
    if not size or counts.get("static_passed") != size or size > len(bundle.conformance["rows"]):
        return []
    # _build_test_suite takes this prefix before shuffling. A match means identical
    # next state (strict types) or identical rejection code, even for older reports.
    return _scenario_rows(bundle, size)


def scenario_examples(bundle: SpecBundle, run: dict[str, Any], titles: dict[str, str]) -> list[dict[str, Any]]:
    rows = {r["id"]: r for r in matched_transitions(bundle, run)}
    chosen = [key for key in titles if key in rows][:4]
    # Older judges have no captions. Mix successful actions with expected refusals.
    for outcome in ("applied", "not_enabled", "applied", "not_enabled"):
        if len(chosen) == 4:
            break
        candidates = [r for key, r in rows.items() if key not in chosen]
        if not candidates:
            break
        used = {rows[key]["transition"] for key in chosen}
        row = min(candidates, key=lambda r: (r["outcome"] != outcome, r["transition"] in used))
        chosen.append(row["id"])
    examples = []
    for key, row in rows.items():
        actual = run.get("observations", {}).get(key)
        if not actual and key not in chosen:
            continue
        status, following, code = _expected_outcome_for_case(row)
        examples.append({"case_id": key, "title": titles.get(key), "featured": key in chosen,
                         "state": row["state"], "transition": row["transition"], "actual": actual,
                         "expected": {"status": status, "next": following, "code": code}})
    return examples


def compare_conformance_results(
    bundle: SpecBundle,
    *,
    expected_initial: dict[str, Any],
    observed_initial: dict[str, Any] | None,
    expected_cases: list[dict[str, Any]],
    observed_outcomes: dict[str, dict[str, Any]],
    expected_traces: list[dict[str, Any]],
    observed_traces: dict[str, dict[str, Any]],
) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    """Сверяет наблюдаемые ответы реализации с эталонной семантикой proveryalka.behavior."""
    differences: list[dict[str, Any]] = []
    counts = {
        "static_total": 0, "static_passed": 0,
        "dynamic_total": 0, "dynamic_passed": 0,
        "invalid_states_total": 0, "invalid_states_passed": 0,
        "regressions_total": 0, "regressions_passed": 0,
        "traces_total": 0, "traces_passed": 0,
        "total_cases": 0, "passed_cases": 0, "failed_cases": 0,
    }

    initial_ok = _strict_json_equal(observed_initial, expected_initial)
    counts.update(total_cases=1, passed_cases=int(initial_ok), failed_cases=int(not initial_ok))
    if not initial_ok:
        differences.append({
            "kind": "initial_state",
            "case_id": "initial_state",
            "expected": expected_initial,
            "actual": observed_initial,
            "requirement_ids": [],
            "message": "Начальное состояние реализации отличается от модели.",
        })

    for case in expected_cases:
        cid = case["id"]
        origin = case.get("origin", "static")
        bucket = (
            "invalid_states" if origin == "invalid_state"
            else "dynamic" if origin == "dynamic"
            else "static"
        )
        counts[f"{bucket}_total"] += 1
        counts["total_cases"] += 1

        obs = observed_outcomes.get(cid)
        exp_status, exp_next, exp_code = _expected_outcome_for_case(case)
        if obs is None:
            counts["failed_cases"] += 1
            differences.append({
                "kind": bucket,
                "case_id": cid,
                "transition": case.get("transition"),
                "state": case.get("state"),
                "expected": {"status": exp_status, "next": exp_next, "code": exp_code},
                "actual": None,
                "requirement_ids": _req_ids_for_transition(bundle, case.get("transition")),
                "message": "Ответ по кейсу отсутствует.",
            })
            continue

        obs_status = obs.get("status")
        obs_next = obs.get("next")
        obs_code = obs.get("code")
        matched = (
            (exp_status == "applied" and obs_status == "applied" and _strict_json_equal(obs_next, exp_next))
            or (exp_status == "rejected" and obs_status == "rejected" and obs_code == exp_code)
        )
        if matched:
            counts[f"{bucket}_passed"] += 1
            counts["passed_cases"] += 1
        else:
            counts["failed_cases"] += 1
            differences.append({
                "kind": bucket,
                "case_id": cid,
                "transition": case.get("transition"),
                "state": case.get("state"),
                "expected": {"status": exp_status, "next": exp_next, "code": exp_code},
                "actual": {"status": obs_status, "next": obs_next, "code": obs_code, "message": obs.get("message")},
                "requirement_ids": _req_ids_for_transition(bundle, case.get("transition")),
                "message": f"Расхождение по переходу {case.get('transition')}: ожидалось {exp_status}/{exp_code or 'ok'}, получено {obs_status}/{obs_code or 'ok'}.",
            })

    for trace in expected_traces:
        tid = trace["trace_id"]
        is_reg = trace.get("origin") == "regression"
        bucket = "regressions" if is_reg else "traces"
        counts[f"{bucket}_total"] += 1
        counts["total_cases"] += 1

        obs = observed_traces.get(tid)
        if obs is None:
            counts["failed_cases"] += 1
            differences.append({
                "kind": bucket,
                "case_id": tid,
                "expected": {"initial_state": trace["initial_state"], "steps": trace["expected_steps"]},
                "actual": None,
                "requirement_ids": [],
                "message": "Отчёт по проигрыванию трассы отсутствует.",
            })
            continue

        trace_ok = _strict_json_equal(obs.get("initial_state"), trace["initial_state"])
        obs_steps = obs.get("steps") or []
        exp_steps = trace["expected_steps"]
        if trace_ok and isinstance(obs_steps, list) and len(obs_steps) == len(exp_steps):
            for exp_s, obs_s in zip(exp_steps, obs_steps):
                if not isinstance(obs_s, dict) or obs_s.get("transition") != exp_s["transition"]:
                    trace_ok = False
                    break
                if exp_s["status"] == "applied":
                    if obs_s.get("status") != "applied" or not _strict_json_equal(obs_s.get("next"), exp_s["next"]):
                        trace_ok = False
                        break
                else:
                    if obs_s.get("status") != "rejected" or obs_s.get("code") != exp_s["code"]:
                        trace_ok = False
                        break
        else:
            trace_ok = False

        if trace_ok:
            counts[f"{bucket}_passed"] += 1
            counts["passed_cases"] += 1
        else:
            counts["failed_cases"] += 1
            differences.append({
                "kind": bucket,
                "case_id": tid,
                "expected": {"initial_state": trace["initial_state"], "steps": exp_steps},
                "actual": obs,
                "requirement_ids": [],
                "message": f"Трасса {tid} разошлась с эталонным поведением модели.",
            })

    verdict = "matches" if not differences else "mismatch"
    return verdict, counts, differences


class ConformanceService:
    """Управляет challenge-response и host-driven прогонами Conformance Oracle."""

    def __init__(self, store, bundle_service: SpecBundleService | None = None):
        self.store = store
        self.bundles = bundle_service or SpecBundleService(store)

    def _build_test_suite(
        self,
        bundle: SpecBundle,
        *,
        max_static_cases: int = 500,
        include_dynamic_cases: int = 30,
        include_regressions: bool = True,
        seed: str | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        static_rows = [
            {**row, "origin": "static"}
            for row in bundle.conformance["rows"][:max_static_cases]
        ]
        probe_tid = bundle.model.transitions[0].id if bundle.model.transitions else "__unknown__"
        invalid_cases = [
            {
                "id": f"inv-{item['id']}",
                "origin": "invalid_state",
                "state": item["state"],
                "transition": probe_tid,
                "outcome": "invalid_state",
                "next": None,
            }
            for item in bundle.conformance["invalid_states"]
        ]
        dyn_cases, dyn_traces = generate_dynamic_cases(
            bundle.model, seed=seed or uuid4().hex, count=include_dynamic_cases
        )
        expected_cases = [*static_rows, *invalid_cases, *dyn_cases]

        expected_traces: list[dict[str, Any]] = []
        if include_regressions:
            for reg in bundle.regressions:
                if not reg["executable"]:
                    continue
                expected_traces.append({
                    "trace_id": reg["id"],
                    "origin": "regression",
                    "steps": [item["transition"] for item in reg["expected_steps"]],
                    "initial_state": reg["initial_state"],
                    "expected_steps": reg["expected_steps"],
                })
        expected_traces.extend(dyn_traces)
        return expected_cases, expected_traces

    def create_challenge(
        self,
        model_id: str,
        version_number: int,
        conformance_sha256: str,
        *,
        include_dynamic_cases: int = 30,
        max_static_cases: int = 500,
        include_regressions: bool = True,
    ) -> dict[str, Any]:
        """Создаёт одноразовый challenge без эталонных ответов для внешнего MCP-агента."""
        bundle = self.bundles.build_bundle(model_id, version_number)
        if bundle.conformance_sha256 != conformance_sha256:
            raise ServiceError(409, "CONFORMANCE_HASH_MISMATCH", "conformance_sha256 does not match this model version")

        seed = uuid4().hex
        expected_cases, expected_traces = self._build_test_suite(
            bundle,
            max_static_cases=max_static_cases,
            include_dynamic_cases=include_dynamic_cases,
            include_regressions=include_regressions,
            seed=seed,
        )
        rng = random.Random(seed)
        shuffled_inputs = [
            {"case_id": c["id"], "state": c["state"], "transition": c["transition"]}
            for c in expected_cases
        ]
        rng.shuffle(shuffled_inputs)
        trace_inputs = [
            {"trace_id": t["trace_id"], "steps": t["steps"]}
            for t in expected_traces
        ]

        challenge_id = "chlg_" + uuid4().hex
        created_dt = datetime.now(timezone.utc)
        expires_at = (created_dt + timedelta(minutes=CHALLENGE_TTL_MINUTES)).isoformat()
        public_payload = {
            "protocol": CONFORMANCE_PROTOCOL,
            "challenge_id": challenge_id,
            "model_ref": bundle.model_ref,
            "conformance_sha256": bundle.conformance_sha256,
            "expires_at": expires_at,
            "cases": shuffled_inputs,
            "traces": trace_inputs,
        }
        secret_expected = {
            "initial_state": bundle.conformance["initial_state"],
            "cases": expected_cases,
            "traces": expected_traces,
        }

        with self.store.transaction(write=True) as connection:
            connection.execute(
                """INSERT INTO conformance_challenges(
                    challenge_id, session_id, model_id, version_id, version_number,
                    spec_hash, conformance_sha256, payload_json, expected_json, used, expires_at, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,0,?,?)""",
                (
                    challenge_id, bundle.version["session_id"], bundle.model_ref["model_id"],
                    bundle.model_ref["version_id"], bundle.model_ref["version_number"],
                    bundle.model_ref["spec_hash"], bundle.conformance_sha256,
                    encode(public_payload), encode(secret_expected), expires_at, created_dt.isoformat(),
                ),
            )
        return public_payload

    def submit_challenge(
        self,
        model_id: str,
        version_number: int,
        conformance_sha256: str,
        *,
        challenge_id: str,
        driver_language: str,
        driver_entry: str,
        outcomes: list[dict[str, Any]],
        traces: list[dict[str, Any]],
        initial_state_observed: dict[str, Any] | None = None,
        repo_commit_sha: str | None = None,
        workspace_tree_hash: str | None = None,
    ) -> dict[str, Any]:
        """Сверяет ответы внешнего агента с секретными ожиданиями challenge и сохраняет conformance_run."""
        bundle = self.bundles.build_bundle(model_id, version_number)
        if bundle.conformance_sha256 != conformance_sha256:
            raise ServiceError(409, "CONFORMANCE_HASH_MISMATCH", "conformance_sha256 does not match this model version")

        with self.store.transaction(write=True) as connection:
            row = connection.execute(
                "SELECT * FROM conformance_challenges WHERE challenge_id=?", (challenge_id,)
            ).fetchone()
            if row is None:
                raise ServiceError(404, "CHALLENGE_NOT_FOUND", "Conformance challenge not found")
            if row["version_id"] != bundle.model_ref["version_id"] or row["conformance_sha256"] != conformance_sha256:
                raise ServiceError(409, "CHALLENGE_MISMATCH", "Challenge belongs to a different model version")
            if row["used"]:
                raise ServiceError(409, "CHALLENGE_ALREADY_USED", "Conformance challenge was already submitted")
            if datetime.fromisoformat(row["expires_at"]) < datetime.now(timezone.utc):
                raise ServiceError(410, "CHALLENGE_EXPIRED", "Conformance challenge expired")
            connection.execute("UPDATE conformance_challenges SET used=1 WHERE challenge_id=?", (challenge_id,))
            secret_expected = json.loads(row["expected_json"])

        observed_outcomes = {item["case_id"]: item for item in outcomes}
        observed_traces = {item["trace_id"]: item for item in traces}
        verdict, counts, differences = compare_conformance_results(
            bundle,
            expected_initial=secret_expected["initial_state"],
            observed_initial=initial_state_observed,
            expected_cases=secret_expected["cases"],
            observed_outcomes=observed_outcomes,
            expected_traces=secret_expected["traces"],
            observed_traces=observed_traces,
        )
        return self._save_run(
            bundle=bundle,
            trust_level="external_challenge_verified",
            transport="external-challenge-v1",
            driver_language=driver_language,
            driver_entry=driver_entry,
            workspace_tree_hash=workspace_tree_hash,
            repo_commit_sha=repo_commit_sha,
            verdict=verdict,
            counts=counts,
            differences=differences,
        )

    async def run_host_driven_stdio(
        self,
        bundle: SpecBundle,
        workspace_sandbox,
        driver_command: list[str],
        *,
        workspace_tree_hash: str | None = None,
        repo_commit_sha: str | None = None,
        include_dynamic_cases: int = 30,
        max_static_cases: int = 500,
        include_regressions: bool = True,
        timeout_seconds: float = 120.0,
        seed: str | None = None,
    ) -> dict[str, Any]:
        """Запускает драйвер внутри песочницы по NDJSON stdin/stdout (эталон остаётся строго на хосте)."""
        seed = seed or uuid4().hex
        expected_cases, expected_traces = self._build_test_suite(
            bundle,
            max_static_cases=max_static_cases,
            include_dynamic_cases=include_dynamic_cases,
            include_regressions=include_regressions,
            seed=seed,
        )
        rng = random.Random(seed)
        shuffled = list(expected_cases)
        rng.shuffle(shuffled)

        requests: list[dict[str, Any]] = [
            {"protocol": CONFORMANCE_PROTOCOL, "op": "probe"},
            {"op": "initial_state"},
        ]
        for case in shuffled:
            requests.append({
                "op": "evaluate",
                "case_id": case["id"],
                "state": case["state"],
                "transition": case["transition"],
            })
        for trace in expected_traces:
            requests.append({
                "op": "replay_trace",
                "trace_id": trace["trace_id"],
                "steps": trace["steps"],
            })

        stdin_payload = ("\n".join(json.dumps(r, ensure_ascii=False) for r in requests) + "\n").encode("utf-8")
        exec_res = await workspace_sandbox.exec_stdio(
            driver_command,
            stdin_data=stdin_payload,
            timeout_seconds=timeout_seconds,
        )
        if exec_res.exit_code != 0:
            return self._save_run(
                bundle=bundle,
                trust_level="host_driven_sandbox",
                transport="stdio-jsonl-v1",
                driver_language="unknown",
                driver_entry=" ".join(driver_command)[:300],
                workspace_tree_hash=workspace_tree_hash,
                repo_commit_sha=repo_commit_sha,
                verdict="execution_error",
                counts={"total_cases": 1 + len(expected_cases) + len(expected_traces), "passed_cases": 0, "failed_cases": 0},
                differences=[{
                    "kind": "execution_error",
                    "case_id": "driver",
                    "message": f"Драйвер завершился с кодом {exec_res.exit_code}: {(exec_res.stderr or exec_res.stdout)[:500]}",
                    "requirement_ids": [],
                }],
            )

        parsed_lines: list[dict[str, Any]] = []
        for raw_line in exec_res.stdout.splitlines():
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                obj = json.loads(raw_line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                parsed_lines.append(obj)

        if not parsed_lines or parsed_lines[0].get("ok") is not True or parsed_lines[0].get("protocol") != CONFORMANCE_PROTOCOL:
            return self._save_run(
                bundle=bundle,
                trust_level="host_driven_sandbox",
                transport="stdio-jsonl-v1",
                driver_language="unknown",
                driver_entry=" ".join(driver_command)[:300],
                workspace_tree_hash=workspace_tree_hash,
                repo_commit_sha=repo_commit_sha,
                verdict="incompatible_driver",
                counts={"total_cases": 1 + len(expected_cases) + len(expected_traces), "passed_cases": 0, "failed_cases": 0},
                differences=[{
                    "kind": "incompatible_driver",
                    "case_id": "probe",
                    "message": "Драйвер не прошёл handshake proveryalka-conformance/1.0 (ожидался ok:true и protocol).",
                    "requirement_ids": [],
                }],
            )

        probe = parsed_lines[0]
        driver_language = str(probe.get("language") or "unknown")[:64]
        driver_entry = str(probe.get("target_entry") or " ".join(driver_command))[:300]

        observed_initial: dict[str, Any] | None = None
        observed_outcomes: dict[str, dict[str, Any]] = {}
        observed_traces: dict[str, dict[str, Any]] = {}
        for item in parsed_lines[1:]:
            if "case_id" in item:
                observed_outcomes[str(item["case_id"])] = item
            elif "trace_id" in item:
                observed_traces[str(item["trace_id"])] = item
            elif item.get("status") == "ok" and isinstance(item.get("state"), dict) and observed_initial is None:
                observed_initial = item["state"]

        verdict, counts, differences = compare_conformance_results(
            bundle,
            expected_initial=bundle.conformance["initial_state"],
            observed_initial=observed_initial,
            expected_cases=expected_cases,
            observed_outcomes=observed_outcomes,
            expected_traces=expected_traces,
            observed_traces=observed_traces,
        )
        # Retain only the compared fields from the actual driver, within a fixed budget.
        # For mismatches the differences already contain both sides.
        observations = {}
        if verdict == "matches":
            budget = 12000
            for row in _scenario_rows(bundle, counts["static_total"]):
                result = observed_outcomes[row["id"]]
                field = "next" if result["status"] == "applied" else "code"
                item = {"status": result["status"], field: result[field]}
                budget -= len(encode(item))
                if budget < 0:
                    break
                observations[row["id"]] = item
        return self._save_run(
            bundle=bundle,
            trust_level="host_driven_sandbox",
            observations=observations,
            transport="stdio-jsonl-v1",
            driver_language=driver_language,
            driver_entry=driver_entry,
            workspace_tree_hash=workspace_tree_hash,
            repo_commit_sha=repo_commit_sha,
            verdict=verdict,
            counts=counts,
            differences=differences,
        )

    def _save_run(
        self,
        *,
        bundle: SpecBundle,
        trust_level: str,
        transport: str,
        driver_language: str,
        driver_entry: str,
        workspace_tree_hash: str | None,
        repo_commit_sha: str | None,
        verdict: str,
        counts: dict[str, Any],
        differences: list[dict[str, Any]],
        observations: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        run_id = "crun_" + uuid4().hex
        created_at = now()
        capped_diffs = differences[:100]
        with self.store.transaction(write=True) as connection:
            connection.execute(
                """INSERT INTO conformance_runs(
                    conformance_run_id, session_id, model_id, version_id, version_number,
                    spec_hash, conformance_sha256, trust_level, transport, driver_language,
                    driver_entry, workspace_tree_hash, repo_commit_sha, verdict,
                    counts_json, differences_json, observations_json, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    run_id, bundle.version["session_id"], bundle.model_ref["model_id"],
                    bundle.model_ref["version_id"], bundle.model_ref["version_number"],
                    bundle.model_ref["spec_hash"], bundle.conformance_sha256,
                    trust_level, transport, driver_language, driver_entry,
                    workspace_tree_hash, repo_commit_sha, verdict,
                    encode(counts), encode(capped_diffs), encode(observations or {}), created_at,
                ),
            )
        return self.get_run(run_id)

    def get_run(self, conformance_run_id: str) -> dict[str, Any]:
        with self.store.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM conformance_runs WHERE conformance_run_id=?", (conformance_run_id,)
            ).fetchone()
            if row is None:
                raise ServiceError(404, "NOT_FOUND", "Conformance run not found")
            return self._row_to_dict(row)

    def list_runs(self, *, version_id: str | None = None, session_id: str | None = None) -> list[dict[str, Any]]:
        with self.store.transaction() as connection:
            if version_id is not None:
                rows = connection.execute(
                    "SELECT * FROM conformance_runs WHERE version_id=? ORDER BY created_at DESC", (version_id,)
                ).fetchall()
            elif session_id is not None:
                rows = connection.execute(
                    "SELECT * FROM conformance_runs WHERE session_id=? ORDER BY created_at DESC", (session_id,)
                ).fetchall()
            else:
                rows = connection.execute("SELECT * FROM conformance_runs ORDER BY created_at DESC LIMIT 50").fetchall()
            return [self._row_to_dict(r) for r in rows]

    @staticmethod
    def _row_to_dict(row) -> dict[str, Any]:
        return {
            "conformance_run_id": row["conformance_run_id"],
            "session_id": row["session_id"],
            "model_ref": {
                "model_id": row["model_id"],
                "version_number": row["version_number"],
                "version_id": row["version_id"],
                "spec_hash": row["spec_hash"],
            },
            "conformance_sha256": row["conformance_sha256"],
            "trust_level": row["trust_level"],
            "transport": row["transport"],
            "driver_language": row["driver_language"],
            "driver_entry": row["driver_entry"],
            "workspace_tree_hash": row["workspace_tree_hash"],
            "repo_commit_sha": row["repo_commit_sha"],
            "verdict": row["verdict"],
            "counts": json.loads(row["counts_json"]),
            "differences": json.loads(row["differences_json"]),
            "observations": json.loads(row["observations_json"]),
            "created_at": row["created_at"],
            "run_path": f"/api/conformance-runs/{row['conformance_run_id']}",
        }
