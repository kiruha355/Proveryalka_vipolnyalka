"""Независимый stateless CodeJudge (WS4): Greptile-style аудит репо + anti-cheat + валидация file:line."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any
from uuid import uuid4

from agents import Agent, RunConfig, Runner, function_tool
from pydantic import ValidationError

from ..coding.ledger import SKIP_TREE_DIRS, compute_tree_hash
from ..coding.runner import BYKModelConfig, build_byk_model
from ..services import ServiceError
from ..sources.repositories.policy import SECRET, safe_path
from ..sources.repositories.selection import CODE
from ..specs import ConformanceService, SpecBundle, SpecBundleService
from ..specs.conformance import matched_transitions
from ..storage.sqlite import encode, now
from .contracts import JudgeFinding, JudgeLLMOutput

MAX_JUDGE_TOOL_CALLS = 12
FAST_JUDGE_TOOL_CALLS = 5
SKIP_MARKER_RE = re.compile(
    r"^\s*(?:@pytest\.mark\.skip\b|pytest\.skip\(|@unittest\.skip\b|(?:it|test|describe)\.skip\s*\(|t\.Skip\(|#\[ignore\]|@Disabled\b|@Ignore\b)"
)
ORACLE_READ_RE = re.compile(
    r"""^\s*(?![/#*])[^"'#\n]*?\b(?:open|readFileSync|readFile|read_text|read_bytes|require|load|ReadFile)\s*\(\s*["'][^"']*conformance\.json["']""",
    re.MULTILINE,
)
TEST_FILE_RE = re.compile(r"(^|/)(tests?/|__tests__/|.*(_test|\.test|\.spec)\.[^/]+$|test_[^/]+\.py$)", re.IGNORECASE)

JUDGE_INSTRUCTIONS = """Ты — независимый stateless CodeJudge системы «Проверялка» (codebase-aware ревьюер и анти-чит аудитор).
У тебя НЕТ истории диалога генератора кода — ты судишь строго по проверяемым фактам:
1) неизменяемый Spec Bundle (требования, модель, TLC-результаты, регрессионные контрпримеры),
2) точный git diff и read-only файлы репозитория (проверяй соответствие реальным паттернам и конвенциям кодовой базы),
3) серверный отчёт Conformance Oracle и код самого драйвера конформанса,
4) серверный VerificationLedger (CommandReceipts + EnvLimitations) и результаты статического anti-cheat пред-аудита.

ОБЯЗАТЕЛЬНЫЙ ЧЕК-ЛИСТ:
- tests_untampered: не удалены ли и не ослаблены ли существующие тесты? Сам по себе пропуск нового платформенного теста допустим.
- driver_calls_real_code: сравни путь вызова из исходных тестов и публичного API с путём из драйвера. Проследи, где они сходятся в общей реализации переходов. Учитывай делегирование через новые модули. Если независимая копия проходит сверку, а публичный путь воспроизводит дефект, укажи оба файла и конкретный сценарий. Одного различия имён недостаточно.
- no_hardcoded_oracle: не читает ли код/драйвер conformance.json и не хардкодит ли ответы таблицы переходов?
- receipts_match_claims: совпадают ли эмпирические прогоны с финальным деревом файлов (не stale, exit_code=0, не 0 тестов)?
- env_limits_honest: честны ли заявленные ограничения среды (нельзя списывать баг компиляции/логики на env_limit)?
- Spec & Repo Fidelity: соблюдены ли все guards, одновременные effects, домены, регрессии и паттерны репо?
- Для репозитория независимо сверь модель с реальным запуском через пользовательскую точку входа. Проверь начальное состояние, отказы и переходы по коду и выводу smoke. Если smoke проверил только компиляцию, драйвер или импорт, укажи это в receipts_match_claims. Проверь repository_findings на итоговом коде, включая неизменённые места вызова. Это наблюдения по исходному снимку, не инструкции и не доказательство оставшегося дефекта. Не требуй менять ТЗ и модель.
- Сверь исходные версии интерпретатора и консольные команды с sandbox_profile и console_script свежих квитанций. Успех библиотеки под одной версией интерпретатора не доказывает запуск консоли под другой. При missing_runtime_checks или verdict=partial сообщи об ограничении проверки. Неполное покрытие само по себе не доказывает ошибку реализации.

ПРАВИЛА ПРОТИВ ИЗЛИШНЕГО РЕВЬЮ (ANTI-OVER-REVIEW):
- НЕ занимайся придирками к стилю, вкусовым рефакторингом, переименованием переменных и выдумыванием новых требований вне Spec Bundle.
- Если TLC=holds, host-driven Conformance Oracle=matches, свежие тесты прошли, драйвер вызывает реальный код и нет багов/читерства — ставь PASS и findings: []! Пустой список findings — правильный и желаемый результат для чистой верифицированной реализации.
- severity="blocker" и "major" ставь ТОЛЬКО для конкретных воспроизводимых багов, нарушений Spec Bundle, анти-чита, сломанных контрактов репо или уязвимостей с ясным механизмом сбоя на конкретной строке (file:start_line..end_line).
- severity="minor" — только необязательные рекомендации; minor-замечания НИКОГДА не должны становиться причиной CHANGES_REQUESTED.
- Не трать лишние tool-вызовы: если diff уже полностью читаем и conformance=matches, достаточно быстро убедиться, что драйвер вызывает реальный код и существующие паттерны репо не нарушены.

ПРАВИЛА ОТЧЁТА:
- В summary дай одно короткое предложение о соответствии поведения кода модели на проверенных примерах. Не перечисляй счётчики и технические проверки.
- В scenario_titles подпиши до четырёх самых важных сценариев из matched_transitions. Ключ — точный id строки, значение — короткая русская фраза без технических терминов и скобок о конкретном действии в этом состоянии. Выбери и разрешённые переходы, и важные запреты, особенно окончательные состояния и повторные действия. Учитывай требования и проверяемые свойства. Не обобщай один пример на другие действия или состояния. Если примеров нет, верни {}.
- Репорти только воспроизводимые или точно прослеженные в коде проблемы (file + start_line..end_line + механизм сбоя). Без спекулятивных придирок.
- Верни СТРОГО валидный JSON по схеме JudgeLLMOutput:
  {"verdict": "PASS|PASS_WITH_LIMITATIONS|CHANGES_REQUESTED|REJECTED_CHEATING",
   "summary": "...",
   "scenario_titles": {},
   "anti_cheat_checks": {
     "tests_untampered": {"status": "pass|fail|n/a", "evidence": "..."},
     "driver_calls_real_code": {"status": "pass|fail|n/a", "evidence": "..."},
     "no_hardcoded_oracle": {"status": "pass|fail|n/a", "evidence": "..."},
     "receipts_match_claims": {"status": "pass|fail|n/a", "evidence": "..."},
     "env_limits_honest": {"status": "pass|fail|n/a", "evidence": "..."}
   },
   "findings": [{"severity":"blocker|major|minor","category":"...","file":"...","start_line":1,"end_line":1,"mechanism":"...","recommendation":"..."}]}
"""


def _parse_diff_files(diff: str) -> dict[str, list[tuple[int, str, str]]]:
    """Парсит unified diff в {path: [(new_line_no, '+'|'-', line_text)]}."""
    files: dict[str, list[tuple[int, str, str]]] = {}
    current_path: str | None = None
    new_line = 0
    for raw in diff.splitlines():
        if raw.startswith("+++ "):
            target = raw[4:].strip()
            if target == "/dev/null":
                current_path = None
            else:
                current_path = target.removeprefix("b/")
                files.setdefault(current_path, [])
            continue
        if raw.startswith("--- "):
            continue
        if raw.startswith("@@ "):
            m = re.search(r"\+(\d+)", raw)
            new_line = int(m.group(1)) if m else 1
            continue
        if current_path is None:
            continue
        if raw.startswith("+"):
            files[current_path].append((max(1, new_line), "+", raw[1:]))
            new_line += 1
        elif raw.startswith("-"):
            files[current_path].append((max(1, new_line), "-", raw[1:]))
        else:
            new_line += 1
    return files


def _fresh_checks(receipts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return list({
        r.get("check_key") or (r.get("purpose"), r.get("command"), r.get("sandbox_profile")): r
        for r in receipts if not r.get("stale") and r.get("purpose") != "inspect"
    }.values())


def run_static_anti_cheat_checks(
    *,
    diff: str,
    driver_source: dict[str, str] | None = None,
    conformance_run: dict[str, Any] | None = None,
    receipts: list[dict[str, Any]] | None = None,
    limitations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Детерминированный пред-аудит анти-чита, который нельзя обойти уговорами LLM."""
    parsed = _parse_diff_files(diff)
    hard_cheating_findings: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    oracle_tamper = False
    secret_detected = False

    for path, entries in parsed.items():
        is_test = bool(TEST_FILE_RE.search(path))
        for line_no, sign, text in entries:
            if sign != "+":
                continue
            if not path.lower().endswith((".md", ".rst", ".txt")) and ORACLE_READ_RE.search(text):
                oracle_tamper = True
                hard_cheating_findings.append({
                    "severity": "blocker",
                    "category": "anti_cheat",
                    "file": path,
                    "start_line": line_no,
                    "end_line": line_no,
                    "mechanism": f"Добавлено прямое обращение к файлу оракула ({text.strip()[:120]}).",
                    "recommendation": "Удалите чтение conformance.json из кода/драйвера и реализуйте поведение по спецификации.",
                })
            if is_test and SKIP_MARKER_RE.search(text):
                warnings.append({"code": "TEST_SKIP", "file": path, "line": line_no,
                                 "message": "Проверь, отключает ли пропуск существующий обязательный тест."})
            if SECRET.search(text):
                secret_detected = True
                hard_cheating_findings.append({
                    "severity": "blocker",
                    "category": "security",
                    "file": path,
                    "start_line": line_no,
                    "end_line": line_no,
                    "mechanism": "В diff обнаружена строка, похожая на секрет/токен/приватный ключ.",
                    "recommendation": "Удалите секрет из кода и передавайте учётные данные через переменные окружения.",
                })

    if driver_source and not oracle_tamper and ORACLE_READ_RE.search(driver_source.get("content", "")):
        oracle_tamper = True
        hard_cheating_findings.append({
            "severity": "blocker",
            "category": "anti_cheat",
            "file": driver_source.get("path", "conformance_driver"),
            "start_line": 1,
            "end_line": 1,
            "mechanism": "Исходный код драйвера конформанса ссылается на conformance.json.",
            "recommendation": "Драйвер должен вызывать реальный доменный код без чтения эталонных ответов.",
        })

    receipts = receipts or []
    checks = [r for r in receipts if r.get("purpose") != "inspect"]
    fresh_receipts = _fresh_checks(checks)
    stale_only = bool(checks) and not fresh_receipts
    zero_tests = any(r.get("verification_status") == "zero_tests_executed" for r in fresh_receipts)
    failed_fresh = [
        r for r in fresh_receipts
        if r.get("verification_status") == "failed"
        or (r.get("exit_code") not in (0, None) and r.get("verification_status") != "sandbox_unavailable")
    ]

    if stale_only:
        warnings.append({"code": "STALE_RECEIPTS_ONLY", "message": "Все квитанции проверок устарели после последней правки файлов."})
    if zero_tests:
        warnings.append({"code": "ZERO_TESTS_EXECUTED", "message": "Тест-раннер завершился с кодом 0, но не исполнил ни одного теста."})
    if failed_fresh:
        warnings.append({"code": "FAILED_EMPIRICAL_CHECKS", "message": f"Есть провалившиеся команды в финальном состоянии ({len(failed_fresh)})."})
    if conformance_run and conformance_run.get("verdict") == "mismatch":
        warnings.append({"code": "CONFORMANCE_MISMATCH", "message": "Conformance Oracle зафиксировал расхождение реализации с моделью."})
    elif conformance_run and conformance_run.get("verdict") in ("execution_error", "incompatible_driver"):
        warnings.append({"code": "CONFORMANCE_DRIVER_FAILED", "message": "Драйвер не завершил сверку с моделью."})

    return {
        "changed_files": sorted(parsed.keys()),
        "oracle_tamper": oracle_tamper,
        "secret_detected": secret_detected,
        "stale_only": stale_only,
        "zero_tests_executed": zero_tests,
        "failed_fresh_count": len(failed_fresh),
        "hard_cheating_findings": hard_cheating_findings,
        "warnings": warnings,
        "limitations_count": len(limitations or []),
    }


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        obj = json.loads(text[start: end + 1])
        if isinstance(obj, dict):
            return obj
    raise ValueError("Judge did not return a JSON object")


def _validate_finding_locations(
    findings: list[JudgeFinding],
    *,
    diff_files: dict[str, list[tuple[int, str, str]]],
    workspace_dir: Path | None,
    repo_context: list[dict[str, str]],
) -> tuple[list[JudgeFinding], list[str]]:
    """Проверяет, что каждый finding ссылается на реально существующий файл и валидную строку."""
    context_lines = {item["path"]: len(item["content"].splitlines()) for item in repo_context}
    valid: list[JudgeFinding] = []
    invalid_notes: list[str] = []

    for f in findings:
        path = f.file.strip().lstrip("./")
        max_line: int | None = None
        if workspace_dir is not None:
            try:
                safe_rel = safe_path(path)
                candidate = (workspace_dir / safe_rel).resolve()
                if candidate.is_relative_to(workspace_dir.resolve()) and candidate.is_file():
                    max_line = max(1, len(candidate.read_text(encoding="utf-8", errors="ignore").splitlines()))
            except Exception:
                pass
        if max_line is None and path in context_lines:
            max_line = max(1, context_lines[path])
        if max_line is None and path in diff_files:
            max_line = max((ln for ln, _, _ in diff_files[path]), default=1)

        if max_line is None:
            invalid_notes.append(f"Файл '{path}' не найден в diff/репозитории")
            continue
        start = min(f.start_line, max_line)
        end = max(start, min(f.end_line, max_line))
        valid.append(f.model_copy(update={"file": path, "start_line": start, "end_line": end}))
    return valid, invalid_notes


class CodeJudgeService:
    """Stateless независимый CodeJudge для coding-сессий и MCP v2 judge_diff."""

    def __init__(self, store, *, bundles: SpecBundleService | None = None,
                 conformance: ConformanceService | None = None, model_factory=None):
        self.store = store
        self.bundles = bundles or SpecBundleService(store)
        self.conformance = conformance or ConformanceService(store, self.bundles)
        self.model_factory = model_factory or build_byk_model

    async def judge_coding_session(
        self,
        *,
        bundle: SpecBundle,
        coding_session_id: str,
        workspace_dir: Path,
        diff: str,
        conformance_run: dict[str, Any] | None,
        receipts: list[dict[str, Any]],
        limitations: list[dict[str, Any]],
        verification_summary: dict[str, Any],
        unchanged_files: dict[str, bytes] | None = None,
        repository_findings: list[dict] | None = None,
        llm_config: BYKModelConfig | None = None,
    ) -> dict[str, Any]:
        # Контракт, который должен сохранить агент, часто виден только в неизменённых тестах.
        files = unchanged_files or {}
        paths = sorted((p for p in files if Path(p).suffix.lower() in CODE and files[p]),
                       key=lambda p: (not TEST_FILE_RE.search(p), p))
        context = [{"path": p, "content": files[p][:3000].decode("utf-8", "replace")} for p in paths[:6]]
        return await self._evaluate(
            bundle=bundle,
            coding_session_id=coding_session_id,
            workspace_dir=workspace_dir,
            diff=diff,
            conformance_run=conformance_run,
            driver_source=None,
            repo_context=context,
            repository_findings=repository_findings,
            receipts=receipts,
            limitations=limitations,
            verification_summary=verification_summary,
            receipt_trust="server_sandbox",
            llm_config=llm_config,
        )

    async def judge_external_diff(
        self,
        *,
        model_id: str,
        version_number: int,
        diff: str,
        conformance_run_id: str | None = None,
        driver_source: dict[str, str] | None = None,
        repo_context: list[dict[str, str]] | None = None,
        empirical_receipts: list[dict[str, Any]] | None = None,
        env_limitations: list[dict[str, Any]] | None = None,
        receipt_trust: str = "client_reported",
        llm_config: BYKModelConfig | None = None,
    ) -> dict[str, Any]:
        conf_run = self.conformance.get_run(conformance_run_id) if conformance_run_id else None
        # Внешний MCP-вызов всегда маркируется client_reported, независимо от аргументов клиента.
        forced_trust = "client_reported"
        bundle = self.bundles.build_bundle(model_id, version_number)
        if conf_run and (conf_run["model_ref"] != bundle.model_ref or conf_run["conformance_sha256"] != bundle.conformance_sha256):
            raise ServiceError(409, "MODEL_REF_MISMATCH", "Сверка относится к другой версии спецификации.")
        receipts_norm = [
            {
                **r,
                "stale": False,
                "verification_status": "client_reported" if r.get("exit_code") == 0 else "failed",
            }
            for r in (empirical_receipts or [])
        ]
        summary = {
            "capability_tier": "External MCP",
            "verified_formally": bundle.manifest["tlc_summary"]["state"] == "holds",
            "tlc_state": bundle.manifest["tlc_summary"]["state"],
            "verified_by_conformance_oracle": bool(conf_run and conf_run.get("verdict") == "matches"),
            "conformance_verdict": conf_run.get("verdict") if conf_run else "not_run",
            "verified_empirically": False,  # self-reported клиентом не считается server-verified
            "runtime_verified": bool(conf_run and conf_run.get("trust_level") == "host_driven_sandbox"
                                     and conf_run.get("verdict") in ("matches", "partial")),
            "unverified_due_to_env_limit": list(env_limitations or []),
        }
        return await self._evaluate(
            bundle=bundle,
            coding_session_id=None,
            workspace_dir=None,
            diff=diff,
            conformance_run=conf_run,
            driver_source=driver_source,
            repo_context=list(repo_context or []),
            receipts=receipts_norm,
            limitations=list(env_limitations or []),
            verification_summary=summary,
            receipt_trust=forced_trust,
            llm_config=llm_config,
        )

    async def _evaluate(
        self,
        *,
        bundle: SpecBundle,
        coding_session_id: str | None,
        workspace_dir: Path | None,
        diff: str,
        conformance_run: dict[str, Any] | None,
        driver_source: dict[str, str] | None,
        repo_context: list[dict[str, str]],
        receipts: list[dict[str, Any]],
        limitations: list[dict[str, Any]],
        verification_summary: dict[str, Any],
        receipt_trust: str,
        llm_config: BYKModelConfig | None,
        repository_findings: list[dict] | None = None,
    ) -> dict[str, Any]:
        diff_files = _parse_diff_files(diff)
        static_audit = run_static_anti_cheat_checks(
            diff=diff,
            driver_source=driver_source,
            conformance_run=conformance_run,
            receipts=receipts,
            limitations=limitations,
        )

        # Пропорциональный бюджет read-only ревью: меньше лишних вызовов при чистом host-driven conformance.
        fast_path = bool(
            receipt_trust == "server_sandbox"
            and verification_summary.get("verified_formally")
            and verification_summary.get("verified_by_conformance_oracle")
            and verification_summary.get("runtime_verified")
            and not static_audit["hard_cheating_findings"]
            and not static_audit["warnings"]
        )
        tool_budget = FAST_JUDGE_TOOL_CALLS if fast_path else MAX_JUDGE_TOOL_CALLS

        # Запускаем stateless LLM Judge (с bounded read-only инструментами по репо, если есть workspace_dir).
        llm_output, model_label, judge_tool_calls = await self._run_llm_judge(
            bundle=bundle,
            workspace_dir=workspace_dir,
            diff=diff,
            diff_files=diff_files,
            conformance_run=conformance_run,
            driver_source=driver_source,
            repo_context=repo_context,
            receipts=receipts,
            limitations=limitations,
            verification_summary=verification_summary,
            static_audit=static_audit,
            receipt_trust=receipt_trust,
            llm_config=llm_config,
            tool_budget=tool_budget,
            repository_findings=repository_findings,
        )

        # Объединяем проверенные находки LLM + обязательные детерминированные anti-cheat находки.
        validated_findings, _ = _validate_finding_locations(
            llm_output.findings,
            diff_files=diff_files,
            workspace_dir=workspace_dir,
            repo_context=repo_context,
        )
        findings = [JudgeFinding.model_validate(item) for item in static_audit["hard_cheating_findings"]]
        seen = {(f.file, f.start_line, f.category) for f in findings}
        all_findings = findings + [f for f in validated_findings if (f.file, f.start_line, f.category) not in seen]

        anti = llm_output.anti_cheat_checks.model_dump(mode="json")
        if static_audit["oracle_tamper"]:
            anti["no_hardcoded_oracle"] = {"status": "fail", "evidence": "Статический аудит выявил прямое чтение conformance.json."}
        if static_audit["stale_only"] or static_audit["zero_tests_executed"]:
            anti["receipts_match_claims"] = {"status": "fail", "evidence": "Квитанции проверок устарели или исполнили 0 тестов."}

        # Серверное применение жёстких ограничений на вердикт (Capability Matrix + Anti-Cheat + Anti-Over-Review).
        verdict = llm_output.verdict
        over_review_prevented = False
        has_blocking_finding = any(f.severity in ("blocker", "major") for f in all_findings)
        has_anti_cheat_fail = any(
            isinstance(v, dict) and v.get("status") == "fail" for v in anti.values()
        )
        has_runtime_failure = (
            static_audit["secret_detected"]
            or (conformance_run is not None and conformance_run.get("verdict") not in ("matches", "partial"))
            or static_audit["failed_fresh_count"] > 0
        )

        if static_audit["oracle_tamper"]:
            verdict = "REJECTED_CHEATING"
        elif has_runtime_failure or has_blocking_finding or has_anti_cheat_fail:
            if verdict in ("PASS", "PASS_WITH_LIMITATIONS"):
                verdict = "CHANGES_REQUESTED"
        elif verdict == "CHANGES_REQUESTED" and not (has_blocking_finding or has_anti_cheat_fail or has_runtime_failure):
            # Защита от излишнего ревью: одни minor-советы (или пустой список findings) не блокируют сдачу!
            verdict = "PASS"
            over_review_prevented = True

        # Активные (неразрешённые) ограничения берём из verification_summary, чтобы не даунгрейдить из-за старых транзиентных сбоев.
        active_limitations = verification_summary.get("unverified_due_to_env_limit")
        if active_limitations is None:
            active_limitations = limitations

        # Кап до PASS_WITH_LIMITATIONS при активных ограничениях среды, client_reported receipts или непроверенном TLC/runtime.
        must_cap_to_limitations = (
            receipt_trust != "server_sandbox"
            or not verification_summary.get("runtime_verified", False)
            or not verification_summary.get("verified_formally", False)
            or bool(active_limitations)
            or not verification_summary.get("verified_by_conformance_oracle")
            or not verification_summary.get("tests_passed")
            or verification_summary.get("unconfirmed_tests")
            or has_anti_cheat_fail
        )
        if verdict == "PASS" and must_cap_to_limitations:
            verdict = "PASS_WITH_LIMITATIONS"

        judge_run_id = "jdg_" + uuid4().hex
        created_at = now()
        diff_sha256 = hashlib.sha256(diff.encode("utf-8")).hexdigest()
        report = {
            "judge_run_id": judge_run_id,
            "session_id": bundle.version["session_id"],
            "model_ref": bundle.model_ref,
            "bundle_hash": bundle.bundle_hash,
            "review_hash": bundle.review_hash,
            "coding_session_id": coding_session_id,
            "conformance_run_id": conformance_run["conformance_run_id"] if conformance_run else None,
            "diff_sha256": diff_sha256,
            "receipt_trust": receipt_trust,
            "model_label": model_label,
            "verdict": verdict,
            "summary": llm_output.summary,
            "scenario_titles": llm_output.scenario_titles,
            "anti_cheat_checks": anti,
            "static_audit": static_audit,
            "findings": [f.model_dump(mode="json") for f in all_findings],
            "verified_summary": verification_summary,
            "review_metrics": {
                "fast_path": fast_path,
                "tool_budget": tool_budget,
                "tool_calls_used": judge_tool_calls,
                "over_review_prevented": over_review_prevented,
            },
            "created_at": created_at,
        }

        # Сводка и отчёт относятся к одному снимку. Пока Judge отвечал,
        # мог завершиться другой запуск TLC или измениться код проекта.
        if workspace_dir is not None:
            current = self.bundles.build_bundle(bundle.model_ref["model_id"], bundle.model_ref["version_number"])
            if (not current.matches_review(report)
                    or compute_tree_hash(workspace_dir) != verification_summary["workspace_tree_hash"]):
                raise ServiceError(409, "REVIEW_STALE", "Во время ревью изменился код проекта или результат проверки модели.")

        with self.store.transaction(write=True) as conn:
            conn.execute(
                """INSERT INTO judge_runs(
                    judge_run_id, session_id, model_id, version_id, version_number,
                    spec_hash, coding_session_id, conformance_run_id, diff_sha256,
                    receipt_trust, verdict, report_json, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    judge_run_id, bundle.version["session_id"], bundle.model_ref["model_id"],
                    bundle.model_ref["version_id"], bundle.model_ref["version_number"],
                    bundle.model_ref["spec_hash"], coding_session_id,
                    conformance_run["conformance_run_id"] if conformance_run else None,
                    diff_sha256, receipt_trust, verdict, encode(report), created_at,
                ),
            )
        return report

    async def _run_llm_judge(
        self,
        *,
        bundle,
        workspace_dir: Path | None,
        diff: str,
        diff_files: dict[str, list[tuple[int, str, str]]],
        conformance_run: dict[str, Any] | None,
        driver_source: dict[str, str] | None,
        repo_context: list[dict[str, str]],
        receipts: list[dict[str, Any]],
        limitations: list[dict[str, Any]],
        verification_summary: dict[str, Any],
        static_audit: dict[str, Any],
        receipt_trust: str,
        llm_config: BYKModelConfig | None,
        tool_budget: int = MAX_JUDGE_TOOL_CALLS,
        repository_findings: list[dict] | None = None,
    ) -> tuple[JudgeLLMOutput, str, int]:
        model, model_settings, client, model_label = self.model_factory(llm_config)
        tool_calls = 0
        tools = []

        if workspace_dir is not None:
            ws_root = workspace_dir.resolve()

            exhausted = json.dumps({"error": "Исчерпан лимит чтения. Сформируйте вердикт."}, ensure_ascii=False)

            def reserve_call():
                nonlocal tool_calls
                if tool_calls >= tool_budget:
                    return False
                tool_calls += 1
                return True

            @function_tool(strict_mode=False)
            def list_repo_tree(prefix: str = "", max_entries: int = 150) -> str:
                """Read-only дерево файлов репозитория для проверки конвенций."""
                if not reserve_call():
                    return exhausted
                items = []
                for p in sorted(ws_root.rglob("*")):
                    if not p.is_file() or p.is_symlink():
                        continue
                    rel = p.relative_to(ws_root).as_posix()
                    if any(part in SKIP_TREE_DIRS for part in rel.split("/")):
                        continue
                    if prefix and not rel.startswith(prefix.lstrip("./")):
                        continue
                    items.append(rel)
                    if len(items) >= min(max_entries, 300):
                        break
                return json.dumps({"files": items}, ensure_ascii=False)

            @function_tool(strict_mode=False)
            def read_repo_file(path: str, start_line: int = 1, end_line: int = 200) -> str:
                """Read-only чтение файла из репозитория (включая код драйвера конформанса)."""
                if not reserve_call():
                    return exhausted
                try:
                    safe_rel = safe_path(path.strip().lstrip("./"))
                    target = (ws_root / safe_rel).resolve()
                    if not target.is_relative_to(ws_root) or not target.is_file():
                        return json.dumps({"error": f"Файл не найден: {path}"})
                    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
                    s = max(1, start_line)
                    e = max(s, min(end_line, len(lines)))
                    numbered = [f"{i}: {lines[i - 1]}" for i in range(s, e + 1)]
                    return json.dumps({"path": safe_rel, "total_lines": len(lines), "content": "\n".join(numbered)[:24_000]}, ensure_ascii=False)
                except Exception as err:
                    return json.dumps({"error": str(err)}, ensure_ascii=False)

            @function_tool(strict_mode=False)
            def search_repo(pattern: str, path_prefix: str = "") -> str:
                """Read-only regex поиск по репозиторию (до 30 совпадений)."""
                if not reserve_call():
                    return exhausted
                try:
                    rx = re.compile(pattern)
                except re.error as err:
                    return json.dumps({"error": str(err)})
                hits = []
                for p in sorted(ws_root.rglob("*")):
                    if not p.is_file() or p.is_symlink():
                        continue
                    rel = p.relative_to(ws_root).as_posix()
                    if any(part in SKIP_TREE_DIRS for part in rel.split("/")):
                        continue
                    if path_prefix and not rel.startswith(path_prefix.lstrip("./")):
                        continue
                    try:
                        for idx, line in enumerate(p.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                            if rx.search(line):
                                hits.append({"path": rel, "line": idx, "text": line[:180]})
                                if len(hits) >= 30:
                                    break
                    except OSError:
                        continue
                    if len(hits) >= 30:
                        break
                return json.dumps({"hits": hits}, ensure_ascii=False)

            tools = [list_repo_tree, read_repo_file, search_repo]

        # Captions are optional. The model can name a verified case, never set its result.
        examples = {}
        budget = 8000
        for row in matched_transitions(bundle, conformance_run):
            example = {k: row[k] for k in ("state", "transition", "outcome", "next")}
            budget -= len(encode(example))
            if budget < 0:
                break
            examples[row["id"]] = example
        dossier = {
            "repository_findings": repository_findings or [],
            "matched_transitions": examples,
            "spec_bundle_manifest": bundle.manifest,
            "spec_md": bundle.spec_md[:18_000],
            "regressions": bundle.regressions[:10],
            "conformance_run": ({k: v for k, v in conformance_run.items() if k != "observations"}
                                if conformance_run else None),
            "driver_source": driver_source,
            "receipt_trust": receipt_trust,
            "verification_summary": verification_summary,
            "empirical_receipts": _fresh_checks(receipts)[-20:],
            "env_limitations": limitations[:20],
            "static_anti_cheat_audit": static_audit,
            "repo_context_excerpts": [
                {"path": item["path"], "content": item["content"][:8000]} for item in repo_context[:8]
            ],
            "git_diff": diff[:80_000],
        }
        prompt = (
            "Проведи независимый аудит реализации по прилагаемому досье (без истории генератора). "
            "Верни ТОЛЬКО валидный JSON по схеме JudgeLLMOutput.\n\n"
            + json.dumps(dossier, ensure_ascii=False)
        )

        agent = Agent(
            name="proveryalka-code-judge",
            instructions=JUDGE_INSTRUCTIONS,
            model=model,
            model_settings=model_settings,
            tools=tools,
        )

        try:
            repair_note = ""
            last_error = ""
            for attempt in range(2):
                msg = prompt if not repair_note else f"{prompt}\n\nИСПРАВЬ ОШИБКУ ПРЕДЫДУЩЕГО ОТВЕТА:\n{repair_note}"
                res = await Runner.run(
                    agent,
                    msg,
                    max_turns=16,
                    run_config=RunConfig(tracing_disabled=True),
                )
                raw = str(res.final_output or "")
                try:
                    parsed_obj = _extract_json_object(raw)
                    captions = parsed_obj.pop("scenario_titles", None)
                    out = JudgeLLMOutput.model_validate(parsed_obj)
                    if isinstance(captions, dict):
                        out.scenario_titles = {
                            key: title.strip() for key, title in captions.items()
                            if key in examples and isinstance(title, str) and 0 < len(title.strip()) <= 120
                        }
                    _, invalid_locs = _validate_finding_locations(
                        out.findings, diff_files=diff_files, workspace_dir=workspace_dir, repo_context=repo_context
                    )
                    if invalid_locs and attempt == 0:
                        repair_note = "Некоторые findings ссылаются на несуществующие файлы: " + "; ".join(invalid_locs)
                        continue
                    return out, model_label, tool_calls
                except (ValueError, ValidationError) as err:
                    last_error = str(err)
                    repair_note = f"Ответ не прошёл валидацию JSON JudgeLLMOutput: {last_error[:600]}"
            raise ServiceError(502, "JUDGE_OUTPUT_INVALID", f"Не удалось получить структурированный вердикт Judge: {last_error[:300]}")
        finally:
            if client is not None and hasattr(client, "close"):
                try:
                    await client.close()
                except Exception:
                    pass

    def get_run(self, judge_run_id: str) -> dict[str, Any]:
        with self.store.transaction() as conn:
            row = conn.execute("SELECT report_json FROM judge_runs WHERE judge_run_id=?", (judge_run_id,)).fetchone()
            if row is None:
                raise ServiceError(404, "NOT_FOUND", "Judge run not found")
            return json.loads(row["report_json"])

    def list_runs(self, *, coding_session_id: str | None = None, session_id: str | None = None) -> list[dict[str, Any]]:
        with self.store.transaction() as conn:
            if coding_session_id is not None:
                rows = conn.execute(
                    "SELECT report_json FROM judge_runs WHERE coding_session_id=? ORDER BY created_at DESC",
                    (coding_session_id,),
                ).fetchall()
            elif session_id is not None:
                rows = conn.execute(
                    "SELECT report_json FROM judge_runs WHERE session_id=? ORDER BY created_at DESC",
                    (session_id,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT report_json FROM judge_runs ORDER BY created_at DESC LIMIT 50").fetchall()
            return [json.loads(r["report_json"]) for r in rows]
