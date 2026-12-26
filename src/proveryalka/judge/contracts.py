"""Контракты независимого stateless CodeJudge (WS4)."""
from __future__ import annotations

from typing import Literal

from pydantic import Field, StrictInt, StrictStr

from ..contracts import Contract


class AntiCheatItem(Contract):
    status: Literal["pass", "fail", "n/a"]
    evidence: StrictStr = Field(max_length=1000)


class AntiCheatAudit(Contract):
    tests_untampered: AntiCheatItem
    driver_calls_real_code: AntiCheatItem
    no_hardcoded_oracle: AntiCheatItem
    receipts_match_claims: AntiCheatItem
    env_limits_honest: AntiCheatItem


class JudgeFinding(Contract):
    severity: Literal["blocker", "major", "minor"]
    category: Literal[
        "spec_violation",
        "anti_cheat",
        "repo_pattern",
        "bug",
        "test_gap",
        "env_limit_evasion",
        "security",
    ]
    file: StrictStr = Field(min_length=1, max_length=300)
    start_line: StrictInt = Field(ge=1)
    end_line: StrictInt = Field(ge=1)
    mechanism: StrictStr = Field(min_length=1, max_length=1500)
    recommendation: StrictStr = Field(min_length=1, max_length=1000)


class JudgeLLMOutput(Contract):
    verdict: Literal["PASS", "PASS_WITH_LIMITATIONS", "CHANGES_REQUESTED", "REJECTED_CHEATING"]
    summary: StrictStr = Field(min_length=1, max_length=3000)
    scenario_titles: dict[str, str] = Field(default_factory=dict)
    anti_cheat_checks: AntiCheatAudit
    findings: list[JudgeFinding] = Field(default_factory=list, max_length=50)
