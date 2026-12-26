"""Серверная книга верификации (Anti-Lying VerificationLedger), tree hash и вычисление diff."""
from __future__ import annotations

import difflib
import hashlib
import os
import re
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import Field, StrictBool, StrictInt, StrictStr

from ..contracts import Contract
from ..services import ServiceError
from ..sources.repositories.publish import FileChange
from ..storage.sqlite import now

SKIP_TREE_DIRS = frozenset({
    ".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    "node_modules", ".venv", "venv", "target", "dist", "build", ".next", ".cache",
})

LIMITATION_CATEGORIES = (
    "NO_NETWORK",
    "MISSING_CREDENTIAL",
    "MISSING_EXTERNAL_SERVICE",
    "MISSING_TOOLCHAIN",
    "BUILD_DEPENDENCY_UNAVAILABLE",
    "UNSUPPORTED_OS_OR_ARCH",
    "RESOURCE_LIMIT",
    "SANDBOX_UNAVAILABLE",
)

PurposeKind = Literal["build", "unit_test", "integration_test", "lint", "typecheck", "smoke", "inspect"]
LimitationCategory = Literal[
    "NO_NETWORK",
    "MISSING_CREDENTIAL",
    "MISSING_EXTERNAL_SERVICE",
    "MISSING_TOOLCHAIN",
    "BUILD_DEPENDENCY_UNAVAILABLE",
    "UNSUPPORTED_OS_OR_ARCH",
    "RESOURCE_LIMIT",
    "SANDBOX_UNAVAILABLE",
]


class CommandReceipt(Contract):
    receipt_id: StrictStr
    command: StrictStr
    purpose: PurposeKind
    exit_code: StrictInt
    duration_ms: StrictInt
    stdout_sha256: StrictStr
    stdout_excerpt: StrictStr = ""
    stderr_excerpt: StrictStr = ""
    network_mode: StrictStr = "none"
    sandbox_profile: StrictStr = "unknown"
    workspace_tree_hash: StrictStr
    stale: StrictBool = False
    parsed_tests: dict[str, int | None] | None = None
    verification_status: Literal[
        "verified_empirically", "inspected", "unconfirmed",
        "zero_tests_executed",
        "failed",
        "stale",
        "sandbox_unavailable",
    ] = "failed"
    created_at: StrictStr


class EnvLimitation(Contract):
    limitation_id: StrictStr
    category: LimitationCategory
    scope: StrictStr = Field(min_length=1, max_length=300)
    reason: StrictStr = Field(min_length=1, max_length=1000)
    attempted_receipt_id: StrictStr | None = None
    created_at: StrictStr


def workspace_files(workspace_dir: Path, *, strict: bool = False) -> dict[str, bytes]:
    root = Path(workspace_dir)
    result: dict[str, bytes] = {}

    def on_error(error):
        if strict:
            raise ServiceError(409, "WORKSPACE_UNREADABLE", "Не удалось прочитать все файлы проекта.") from error

    for directory, dirs, names in os.walk(root, onerror=on_error):
        dirs[:] = [name for name in dirs if name not in SKIP_TREE_DIRS]
        for name in names:
            path = Path(directory) / name
            if path.is_symlink() or not path.is_file():
                continue
            try:
                result[path.relative_to(root).as_posix()] = path.read_bytes()
            except OSError as error:
                on_error(error)
    return result


def compute_tree_hash(workspace_dir: Path) -> str:
    """Детерминированный SHA-256 дерева рабочего каталога."""
    return tree_hash(file_hashes(workspace_files(workspace_dir)))


def file_hashes(files: dict[str, bytes]) -> dict[str, str]:
    return {path: hashlib.sha256(data).hexdigest() for path, data in files.items()}


def tree_hash(hashes: dict[str, str]) -> str:
    parts = [f"{rel}:{digest}" for rel, digest in sorted(hashes.items())]
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def file_change(path: str, data: bytes, *, create: bool) -> FileChange:
    action = "create" if create else "update"
    try:
        return FileChange(action=action, path=path, content=data.decode())
    except UnicodeDecodeError:
        from base64 import b64encode
        return FileChange(action=action, path=path, content=b64encode(data).decode("ascii"), encoding="base64")


def publication_changes(previous: dict[str, str], files: dict[str, bytes], hashes: dict[str, str]) -> list[FileChange]:
    changes = [FileChange(action="delete", path=path) for path in sorted(previous.keys() - files.keys())]
    changes.extend(file_change(path, files[path], create=path not in previous)
                   for path in sorted(files) if previous.get(path) != hashes[path])
    return changes


def compute_workspace_diff(
    base_files: dict[str, bytes],
    workspace_dir: Path,
    *,
    max_diff_chars: int = 350_000,
) -> tuple[str, dict[str, Any], list[FileChange]]:
    """Строит unified diff, статистику и список FileChange для PR Publisher v2."""
    current = workspace_files(workspace_dir)
    text, stat = diff_files(base_files, current, max_diff_chars=max_diff_chars)
    return text, stat, publication_changes(file_hashes(base_files), current, file_hashes(current))


def diff_files(base_files: dict[str, bytes], current: dict[str, bytes], *, max_diff_chars: int = 350_000):
    all_paths = sorted(set(base_files) | set(current))
    diff_chunks: list[str] = []
    created, updated, deleted = [], [], []

    for rel in all_paths:
        old = base_files.get(rel)
        new = current.get(rel)
        if old == new:
            continue
        if new is None:
            deleted.append(rel)
        else:
            (created if old is None else updated).append(rel)
        try:
            diff_chunks.extend(difflib.unified_diff(
                (old or b"").decode().splitlines(keepends=True),
                (new or b"").decode().splitlines(keepends=True),
                fromfile=f"a/{rel}" if old is not None else "/dev/null",
                tofile=f"b/{rel}" if new is not None else "/dev/null",
            ))
        except UnicodeDecodeError:
            diff_chunks.append(f"Binary file {rel} changed\n")

    diff_text = "".join(diff_chunks)
    truncated = len(diff_text) > max_diff_chars
    if truncated:
        diff_text = diff_text[:max_diff_chars] + "\n... [diff truncated]\n"
    stat = {
        "created": created,
        "updated": updated,
        "deleted": deleted,
        "changed_files": sorted([*created, *updated, *deleted]),
        "total_changed": len(created) + len(updated) + len(deleted),
        "diff_sha256": hashlib.sha256(diff_text.encode("utf-8")).hexdigest(),
        "truncated": truncated,
    }
    return diff_text, stat


def parse_test_counts(stdout: str, stderr: str) -> dict[str, int | None] | None:
    """Извлекает итог из отчётов поддерживаемых тестовых фреймворков."""
    combined = f"{stdout}\n{stderr}"

    # unittest writes its summary to stderr, even on success. A bare OK proves nothing.
    unittest = re.findall(
        r"^Ran ([0-9]{1,9}) tests? in [0-9.]+s\s+"
        r"(OK|FAILED)(?: \(([^()\r\n]+)\))?\s*$", combined, re.M,
    )
    if unittest:
        if len(unittest) != 1:
            return None
        total, result, detail = unittest[0]
        fields = {}
        for item in detail.split(", ") if detail else ():
            name, _, value = item.partition("=")
            if name not in ("failures", "errors", "unexpected successes", "skipped", "expected failures") or not re.fullmatch(r"[0-9]{1,9}", value):
                return None
            fields[name] = int(value)
        failed = fields.get("errors", 0) + fields.get("failures", 0) + fields.get("unexpected successes", 0)
        skipped = fields.get("skipped", 0) + fields.get("expected failures", 0)
        if (result == "FAILED") != bool(failed) or failed + skipped > int(total):
            return None
        return {"passed": int(total) - failed - skipped, "failed": failed, "skipped": skipped}

    # node:test, TAP и spec reporter
    node = dict(re.findall(r"^(?:#|ℹ)\s+(tests|pass|fail|skipped)\s+(\d+)\s*$", combined, re.M))
    if "tests" in node and "pass" in node:
        return {key: int(node.get(label, 0)) for key, label in
                (("passed", "pass"), ("failed", "fail"), ("skipped", "skipped"))}

    # pytest: "5 passed", "3 passed, 1 failed", "no tests ran"
    if re.search(r"\bno tests ran\b|\bcollected 0 items\b", combined, re.I):
        return {"passed": 0, "failed": 0, "skipped": 0}
    m_py = re.findall(r"(\d+)\s+(passed|failed|error|errors|skipped)\b", combined)
    if m_py and ("pytest" in combined.lower() or "passed in" in combined.lower() or "==" in combined):
        counts = {"passed": 0, "failed": 0, "skipped": 0}
        for num, kind in m_py:
            n = int(num)
            if kind == "passed":
                counts["passed"] += n
            elif kind in ("failed", "error", "errors"):
                counts["failed"] += n
            elif kind == "skipped":
                counts["skipped"] += n
        return counts

    # cargo test может выводить по строке на каждый бинарник и doctest.
    m_rust = re.findall(r"test result:.*?(\d+)\s+passed;\s+(\d+)\s+failed;\s+(\d+)\s+ignored", combined)
    if m_rust:
        return dict(zip(("passed", "failed", "skipped"), (sum(map(int, col)) for col in zip(*m_rust))))

    # go test: "ok  pkg" or "--- PASS:" / "--- FAIL:" / "[no test files]"
    if ("[no test files]" in combined or "[no tests to run]" in combined) and not re.search(r"^ok\s+\S+\s+\S+\s*$|^--- PASS:", combined, re.M):
        return {"passed": 0, "failed": 0, "skipped": 0}
    go_pass = len(re.findall(r"^--- PASS:", combined, re.M))
    go_fail = len(re.findall(r"^--- FAIL:", combined, re.M))
    go_skip = len(re.findall(r"^--- SKIP:", combined, re.M))
    if go_pass or go_fail or go_skip:
        return {"passed": go_pass, "failed": go_fail, "skipped": go_skip}

    # vitest / jest: "Tests  12 passed (12)"
    m_js = re.search(r"Tests\s+(?:(\d+)\s+failed\s*\|\s*)?(\d+)\s+passed", combined)
    if m_js:
        return {"passed": int(m_js.group(2)), "failed": int(m_js.group(1) or 0), "skipped": 0}

    # Java / Maven Surefire: "Tests run: 5, Failures: 0, Errors: 0, Skipped: 0"
    m_mvn = re.search(r"Tests run:\s*(\d+),\s*Failures:\s*(\d+),\s*Errors:\s*(\d+),\s*Skipped:\s*(\d+)", combined)
    if m_mvn:
        total, fail, err, skip = (int(m_mvn.group(i)) for i in range(1, 5))
        return {"passed": max(0, total - fail - err - skip), "failed": fail + err, "skipped": skip}

    return None


class VerificationLedger:
    """Хранит серверные CommandReceipts и ограничения среды с инвалидацией по workspace_tree_hash."""

    def __init__(self, initial_tree_hash: str, receipts: list[CommandReceipt] | None = None,
                 limitations: list[EnvLimitation] | None = None):
        self.current_tree_hash = initial_tree_hash
        self.receipts: list[CommandReceipt] = list(receipts or [])
        self.limitations: list[EnvLimitation] = list(limitations or [])

    def mark_tree_changed(self, new_tree_hash: str) -> None:
        self.current_tree_hash = new_tree_hash
        updated: list[CommandReceipt] = []
        for r in self.receipts:
            if r.workspace_tree_hash != new_tree_hash and not r.stale:
                updated.append(r.model_copy(update={"stale": True, "verification_status": "stale"}))
            else:
                updated.append(r)
        self.receipts = updated

    def record_command(
        self,
        *,
        command: str,
        purpose: PurposeKind,
        exit_code: int,
        duration_ms: int,
        stdout: str,
        stderr: str,
        network_mode: str,
        sandbox_profile: str,
        workspace_tree_hash: str,
        sandbox_unavailable: bool = False,
    ) -> CommandReceipt:
        self.current_tree_hash = workspace_tree_hash
        parsed = parse_test_counts(stdout, stderr) if purpose in ("unit_test", "integration_test") else None
        if sandbox_unavailable:
            status = "sandbox_unavailable"
        elif purpose == "inspect":
            status = "inspected"
        elif exit_code or (parsed and parsed["failed"]):
            status = "failed"
        elif purpose in ("unit_test", "integration_test") and parsed is None:
            status = "unconfirmed"
        elif parsed and not parsed["passed"]:
            status = "zero_tests_executed"
        else:
            status = "verified_empirically"

        receipt = CommandReceipt(
            receipt_id="rcpt_" + uuid4().hex[:16],
            command=command[:500],
            purpose=purpose,
            exit_code=exit_code,
            duration_ms=max(0, int(duration_ms)),
            stdout_sha256=hashlib.sha256(stdout.encode("utf-8", "replace")).hexdigest(),
            stdout_excerpt=stdout[-4000:],
            stderr_excerpt=stderr[-4000:],
            network_mode=network_mode,
            sandbox_profile=sandbox_profile,
            workspace_tree_hash=workspace_tree_hash,
            stale=False,
            parsed_tests=parsed,
            verification_status=status,
            created_at=now(),
        )
        self.receipts.append(receipt)
        return receipt

    def record_limitation(
        self,
        *,
        category: LimitationCategory,
        scope: str,
        reason: str,
        attempted_receipt_id: str | None = None,
    ) -> EnvLimitation:
        # Дедупликация по (category, scope)
        for existing in self.limitations:
            if existing.category == category and existing.scope == scope:
                return existing
        item = EnvLimitation(
            limitation_id="lim_" + uuid4().hex[:12],
            category=category,
            scope=scope[:300],
            reason=reason[:1000],
            attempted_receipt_id=attempted_receipt_id,
            created_at=now(),
        )
        self.limitations.append(item)
        return item

    def fresh_receipts(self) -> list[CommandReceipt]:
        return [r for r in self.receipts if not r.stale and r.workspace_tree_hash == self.current_tree_hash]

    def latest_checks(self) -> list[CommandReceipt]:
        return list({(r.purpose, r.command): r for r in self.fresh_receipts() if r.purpose != "inspect"}.values())

    def summary(
        self,
        *,
        tlc_summary: dict[str, Any],
        conformance_run: dict[str, Any] | None,
        sandbox_available: bool | None,
        sandbox_tier: str | None = None,
        require_smoke: bool = False,
    ) -> dict[str, Any]:
        tlc_holds = tlc_summary.get("state") == "holds"
        verdict = "not_run"
        if conformance_run:
            verdict = (conformance_run["verdict"]
                       if conformance_run.get("workspace_tree_hash") == self.current_tree_hash else "stale")
        conformance_fresh = verdict == "matches"
        # Повтор той же команды заменяет её прошлый результат на том же дереве.
        fresh = self.latest_checks()
        empirical_passed = [r for r in fresh if r.verification_status == "verified_empirically"
                            and (r.purpose not in ("unit_test", "integration_test")
                                 or (r.parsed_tests or {}).get("passed"))]
        empirical_failed = [r for r in fresh if r.verification_status in ("failed", "zero_tests_executed")]
        unconfirmed = any(r.verification_status == "unconfirmed" for r in fresh)

        # Автоматически отделяем устаревшие транзиентные SANDBOX_UNAVAILABLE ограничения,
        # если песочница восстановилась и на финальном дереве уже прошли свежие проверки.
        stale_receipt_ids = {r.receipt_id for r in self.receipts if r.stale}
        runtime_recovered = bool(sandbox_available and (conformance_fresh or empirical_passed))
        active_limitations: list[EnvLimitation] = []
        resolved_limitations: list[EnvLimitation] = []
        for lim in self.limitations:
            superseded_transient = (
                lim.category == "SANDBOX_UNAVAILABLE"
                and runtime_recovered
                and (lim.attempted_receipt_id is None or lim.attempted_receipt_id in stale_receipt_ids)
            )
            if superseded_transient:
                resolved_limitations.append(lim)
            else:
                active_limitations.append(lim)

        lim_cats = {lim.category for lim in active_limitations}
        if sandbox_available is None:
            tier = "unknown"
        elif not sandbox_available or "SANDBOX_UNAVAILABLE" in lim_cats:
            tier = sandbox_tier if not sandbox_available and sandbox_tier else "Tier 4"
        elif "MISSING_TOOLCHAIN" in lim_cats or "UNSUPPORTED_OS_OR_ARCH" in lim_cats:
            tier = "Tier 3"
        elif "NO_NETWORK" in lim_cats or "BUILD_DEPENDENCY_UNAVAILABLE" in lim_cats:
            tier = "Tier 1"
        elif "MISSING_CREDENTIAL" in lim_cats or "MISSING_EXTERNAL_SERVICE" in lim_cats:
            tier = "Tier 2"
        else:
            tier = sandbox_tier or "Tier 0"

        tests_passed = any(r.purpose in ("unit_test", "integration_test", "smoke") for r in empirical_passed)
        smoke_passed = any(r.purpose == "smoke" for r in empirical_passed)
        runtime_verified = bool(sandbox_available and not empirical_failed and (not require_smoke or smoke_passed) and
                                (conformance_fresh or (verdict == "not_run" and tests_passed)))
        recommended_pr_draft = not (tlc_holds and conformance_fresh and runtime_verified) or bool(active_limitations) or unconfirmed

        return {
            "workspace_tree_hash": self.current_tree_hash,
            "capability_tier": tier,
            "verified_formally": tlc_holds,
            "tlc_state": tlc_summary.get("state", "not_checked"),
            "verified_by_conformance_oracle": conformance_fresh,
            "tests_passed": any(r.purpose in ("unit_test", "integration_test") for r in empirical_passed)
                            and not empirical_failed and not unconfirmed,
            "conformance_verdict": verdict,
            "verified_empirically": bool(empirical_passed) and not empirical_failed and not unconfirmed,
            "unconfirmed_tests": unconfirmed,
            "empirical_passed_count": len(empirical_passed),
            "empirical_failed_count": len(empirical_failed),
            "stale_receipts_count": sum(1 for r in self.receipts if r.stale),
            "unverified_due_to_env_limit": [lim.model_dump(mode="json") for lim in active_limitations],
            "resolved_limitations_count": len(resolved_limitations),
            "runtime_verified": runtime_verified,
            "recommended_pr_draft": recommended_pr_draft,
        }
