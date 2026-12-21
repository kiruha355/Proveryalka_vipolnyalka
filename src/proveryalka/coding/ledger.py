"""Серверная книга верификации (Anti-Lying VerificationLedger), tree hash и вычисление diff."""
from __future__ import annotations

import difflib
import hashlib
import re
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import Field, StrictBool, StrictInt, StrictStr

from ..contracts import Contract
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
        "verified_empirically",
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


def _iter_workspace_files(workspace_dir: Path) -> dict[str, bytes]:
    root = Path(workspace_dir)
    if not root.exists():
        return {}
    result: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(root).as_posix()
        if any(part in SKIP_TREE_DIRS for part in rel.split("/")):
            continue
        try:
            result[rel] = path.read_bytes()
        except OSError:
            continue
    return result


def compute_tree_hash(workspace_dir: Path) -> str:
    """Детерминированный SHA-256 дерева рабочего каталога."""
    files = _iter_workspace_files(workspace_dir)
    parts = [f"{rel}:{hashlib.sha256(content).hexdigest()}" for rel, content in sorted(files.items())]
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def compute_workspace_diff(
    base_files: dict[str, bytes],
    workspace_dir: Path,
    *,
    max_diff_chars: int = 350_000,
) -> tuple[str, dict[str, Any], list[FileChange]]:
    """Строит unified diff, статистику и список FileChange для PR Publisher v2."""
    current = _iter_workspace_files(workspace_dir)
    all_paths = sorted(set(base_files) | set(current))
    diff_chunks: list[str] = []
    changes: list[FileChange] = []
    created, updated, deleted = [], [], []

    for rel in all_paths:
        old_bytes = base_files.get(rel)
        new_bytes = current.get(rel)
        if old_bytes == new_bytes:
            continue
        if old_bytes is None and new_bytes is not None:
            created.append(rel)
            try:
                new_text = new_bytes.decode("utf-8")
                changes.append(FileChange(action="create", path=rel, content=new_text, encoding="utf-8"))
                diff_chunks.extend(difflib.unified_diff(
                    [], new_text.splitlines(keepends=True), fromfile="/dev/null", tofile=f"b/{rel}"
                ))
            except UnicodeDecodeError:
                import base64
                changes.append(FileChange(
                    action="create", path=rel, content=base64.b64encode(new_bytes).decode("ascii"), encoding="base64"
                ))
                diff_chunks.append(f"Binary file b/{rel} added ({len(new_bytes)} bytes)\n")
        elif old_bytes is not None and new_bytes is None:
            deleted.append(rel)
            changes.append(FileChange(action="delete", path=rel))
            try:
                old_text = old_bytes.decode("utf-8")
                diff_chunks.extend(difflib.unified_diff(
                    old_text.splitlines(keepends=True), [], fromfile=f"a/{rel}", tofile="/dev/null"
                ))
            except UnicodeDecodeError:
                diff_chunks.append(f"Binary file a/{rel} deleted\n")
        else:
            assert old_bytes is not None and new_bytes is not None
            updated.append(rel)
            try:
                old_text = old_bytes.decode("utf-8")
                new_text = new_bytes.decode("utf-8")
                changes.append(FileChange(action="update", path=rel, content=new_text, encoding="utf-8"))
                diff_chunks.extend(difflib.unified_diff(
                    old_text.splitlines(keepends=True), new_text.splitlines(keepends=True),
                    fromfile=f"a/{rel}", tofile=f"b/{rel}",
                ))
            except UnicodeDecodeError:
                import base64
                changes.append(FileChange(
                    action="update", path=rel, content=base64.b64encode(new_bytes).decode("ascii"), encoding="base64"
                ))
                diff_chunks.append(f"Binary file a/{rel} -> b/{rel} updated\n")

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
    return diff_text, stat, changes


def parse_test_counts(stdout: str, stderr: str) -> dict[str, int | None] | None:
    """Извлекает число пройденных/проваленных тестов из вывода pytest, vitest/jest, go test, cargo test, junit."""
    combined = f"{stdout}\n{stderr}"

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

    # cargo test: "test result: ok. 4 passed; 0 failed; 0 ignored"
    m_rust = re.search(r"test result:.*?(\d+)\s+passed;\s+(\d+)\s+failed;\s+(\d+)\s+ignored", combined)
    if m_rust:
        return {"passed": int(m_rust.group(1)), "failed": int(m_rust.group(2)), "skipped": int(m_rust.group(3))}

    # go test: "ok  pkg" or "--- PASS:" / "--- FAIL:" / "[no test files]"
    if "[no test files]" in combined and "--- PASS:" not in combined:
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
        elif exit_code == 0:
            if purpose in ("unit_test", "integration_test") and parsed is not None and (parsed.get("passed") or 0) == 0:
                status = "zero_tests_executed"
            else:
                status = "verified_empirically"
        else:
            status = "failed"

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

    def summary(
        self,
        *,
        tlc_summary: dict[str, Any],
        conformance_run: dict[str, Any] | None,
        sandbox_available: bool,
    ) -> dict[str, Any]:
        tlc_holds = tlc_summary.get("state") == "holds"
        conformance_fresh = (
            conformance_run is not None
            and conformance_run.get("verdict") == "matches"
            and (
                conformance_run.get("workspace_tree_hash") in (None, self.current_tree_hash)
            )
        )
        fresh = self.fresh_receipts()
        empirical_passed = [r for r in fresh if r.verification_status == "verified_empirically"]
        empirical_failed = [r for r in fresh if r.verification_status in ("failed", "zero_tests_executed")]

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
        if not sandbox_available or "SANDBOX_UNAVAILABLE" in lim_cats:
            tier = "Tier 4"
        elif "MISSING_TOOLCHAIN" in lim_cats or "UNSUPPORTED_OS_OR_ARCH" in lim_cats:
            tier = "Tier 3"
        elif "NO_NETWORK" in lim_cats or "BUILD_DEPENDENCY_UNAVAILABLE" in lim_cats:
            tier = "Tier 1"
        elif "MISSING_CREDENTIAL" in lim_cats or "MISSING_EXTERNAL_SERVICE" in lim_cats:
            tier = "Tier 2"
        else:
            tier = "Tier 0"

        runtime_verified = bool(sandbox_available and (conformance_fresh or empirical_passed))
        recommended_pr_draft = (not tlc_holds) or (not runtime_verified) or bool(empirical_failed)

        return {
            "workspace_tree_hash": self.current_tree_hash,
            "capability_tier": tier,
            "verified_formally": tlc_holds,
            "tlc_state": tlc_summary.get("state", "not_checked"),
            "verified_by_conformance_oracle": conformance_fresh,
            "conformance_verdict": conformance_run.get("verdict") if conformance_run else "not_run",
            "verified_empirically": bool(empirical_passed) and not empirical_failed,
            "empirical_passed_count": len(empirical_passed),
            "empirical_failed_count": len(empirical_failed),
            "stale_receipts_count": sum(1 for r in self.receipts if r.stale),
            "unverified_due_to_env_limit": [lim.model_dump(mode="json") for lim in active_limitations],
            "resolved_limitations_count": len(resolved_limitations),
            "runtime_verified": runtime_verified,
            "recommended_pr_draft": recommended_pr_draft,
        }
