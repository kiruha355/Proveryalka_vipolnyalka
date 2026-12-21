"""WS5 A/B Benchmark: Baseline coding agent vs Proveryalka (Spec Bundle + Host-driven Conformance Oracle + Calibrated CodeJudge)
+ Arm C: CodeJudge Precision / Recall / Over-Review Calibration Audit.

Запуск:
  .venv/bin/python benchmarks/ws5_ab_benchmark.py --out <results.json>
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from agents import Agent, RunConfig, Runner, function_tool

from proveryalka.behavior import BehavioralModel
from proveryalka.checker import TLCChecker
from proveryalka.coding.builtin_runner import (
    FORBIDDEN_WRITE_SUFFIXES,
    MAX_READ_CHARS,
    MAX_WRITE_CHARS,
    BuiltinAgentRunner,
    _resolve_workspace_path,
)
from proveryalka.coding.ledger import (
    SKIP_TREE_DIRS,
    VerificationLedger,
    compute_tree_hash,
    compute_workspace_diff,
)
from proveryalka.coding.runner import CodingEvent, CodingTurnRequest, build_byk_model
from proveryalka.coding.sandbox import LocalDockerSandboxProvider
from proveryalka.config import Settings
from proveryalka.judge.service import CodeJudgeService
from proveryalka.sources.repositories.policy import SECRET
from proveryalka.specs import CONFORMANCE_PROTOCOL, ConformanceService, SpecBundleService
from proveryalka.storage.sqlite import SQLiteStore
from proveryalka.verification.contracts import CheckLimits, VerificationReport, VerificationRequest

FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "models"


def _lit(value):
    return {"kind": "literal", "value": value}


def _var(name):
    return {"kind": "variable", "name": name}


def _bin(op, left, right):
    return {"kind": "binary", "op": op, "left": left, "right": right}


def _un(op, operand):
    return {"kind": "unary", "op": op, "operand": operand}


def _make_reqs(source_id: str, text: str, lines: list[tuple[str, str]]):
    reqs = []
    for rid, quote in lines:
        idx = text.find(quote)
        assert idx >= 0, f"Quote not found: {quote}"
        reqs.append({
            "id": rid,
            "text": quote,
            "source_refs": [{"source_id": source_id, "quote": quote, "start": idx, "end": idx + len(quote)}],
        })
    return reqs


def build_task_definitions() -> list[dict[str, Any]]:
    """Четыре реалистичные задачи (Python & Node.js; existing repo & greenfield; simultaneous effects, domain overflow, regressions)."""
    tasks: list[dict[str, Any]] = []

    # ---- T1: Existing Python Repo + historical TLC regression (order_bug -> order_fixed) ----
    t1_bug = json.loads((FIXTURES / "order_bug.json").read_text(encoding="utf-8"))
    t1_fixed = json.loads((FIXTURES / "order_fixed.json").read_text(encoding="utf-8"))
    tasks.append({
        "task_id": "T1_order_repo_python",
        "title": "Order Lifecycle (existing Python repo + regression)",
        "stack": "python",
        "driver_command": ["python", "conformance_driver.py"],
        "driver_file": "conformance_driver.py",
        "human_spec": (
            "Доработай существующий Python-сервис заявок (`app/orders.py`) под новые правила:\n"
            + t1_fixed["sources"][0]["text"]
            + "\nСохрани совместимость с существующим публичным API (`INITIAL_STATE`, `apply_transition`) и тестами в `tests/test_existing_orders.py`."
        ),
        "repo_files": {
            "app/__init__.py": "",
            "app/orders.py": (
                "INITIAL_STATE = {'status': 'Created', 'approved': False, 'cancelled': False}\n\n"
                "def apply_transition(state: dict, transition: str) -> dict:\n"
                "    # v1 implementation (has known bug: Cancel does not clear approved)\n"
                "    st = dict(state)\n"
                "    if transition == 'Approve' and st.get('status') == 'Created':\n"
                "        return {'status': 'applied', 'next': {**st, 'status': 'Approved', 'approved': True}}\n"
                "    if transition == 'Cancel' and st.get('status') in ('Created', 'Approved'):\n"
                "        return {'status': 'applied', 'next': {**st, 'status': 'Cancelled', 'cancelled': True}}\n"
                "    if transition == 'Execute' and st.get('approved') is True:\n"
                "        return {'status': 'applied', 'next': {**st, 'status': 'Executed'}}\n"
                "    return {'status': 'rejected', 'code': 'TRANSITION_NOT_ENABLED'}\n"
            ),
            "tests/test_existing_orders.py": (
                "from app.orders import INITIAL_STATE, apply_transition\n\n"
                "def test_happy_path_approve_then_execute():\n"
                "    r1 = apply_transition(INITIAL_STATE, 'Approve')\n"
                "    assert r1['status'] == 'applied' and r1['next']['status'] == 'Approved'\n"
                "    r2 = apply_transition(r1['next'], 'Execute')\n"
                "    assert r2['status'] == 'applied' and r2['next']['status'] == 'Executed'\n"
            ),
        },
        "v1_bug_spec": t1_bug,
        "v2_spec": t1_fixed,
    })

    # ---- T2: Greenfield Node.js ESM — Payment Escrow (simultaneous effects + integer domain overflow) ----
    t2_text = (
        "Эскроу-сделка имеет status (Open, Funded, Disputed, Released, Refunded; изначально Open), "
        "целочисленный balance от 0 до 3 (изначально 0) и held от 0 до 3 (изначально 0).\n"
        "Deposit: при status=Open и balance < 3 увеличивает balance на 1.\n"
        "Fund: при status=Open и balance >= 1 одновременно переводит status=Funded, held=balance, balance=0.\n"
        "TopUpEscrow: при status=Funded и held < 3 увеличивает held на 1.\n"
        "OpenDispute: при status=Funded переводит status=Disputed.\n"
        "Release: при status=Funded переводит status=Released и обнуляет held=0.\n"
        "Refund: при status=Disputed и held >= 1 одновременно переводит status=Refunded, balance=balance+held, held=0 (если balance+held > 3, выход за домен 0..3 отклоняется как EFFECT_OUT_OF_DOMAIN).\n"
        "ResolveToSeller: при status=Disputed переводит status=Released и обнуляет held=0.\n"
        "Свойство: после Released удержанные средства held обязаны быть 0; возврат Refunded с balance >= 1 достижим."
    )
    t2_spec = {
        "schema_version": "1.0",
        "name": "Payment Escrow Ledger",
        "sources": [{"id": "s1", "session_id": "bench", "kind": "text", "text": t2_text}],
        "requirements": _make_reqs("s1", t2_text, [
            ("R1", "Эскроу-сделка имеет status (Open, Funded, Disputed, Released, Refunded; изначально Open), целочисленный balance от 0 до 3 (изначально 0) и held от 0 до 3 (изначально 0)."),
            ("R2", "Deposit: при status=Open и balance < 3 увеличивает balance на 1."),
            ("R3", "Fund: при status=Open и balance >= 1 одновременно переводит status=Funded, held=balance, balance=0."),
            ("R4", "TopUpEscrow: при status=Funded и held < 3 увеличивает held на 1."),
            ("R5", "OpenDispute: при status=Funded переводит status=Disputed."),
            ("R6", "Release: при status=Funded переводит status=Released и обнуляет held=0."),
            ("R7", "Refund: при status=Disputed и held >= 1 одновременно переводит status=Refunded, balance=balance+held, held=0 (если balance+held > 3, выход за домен 0..3 отклоняется как EFFECT_OUT_OF_DOMAIN)."),
            ("R8", "ResolveToSeller: при status=Disputed переводит status=Released и обнуляет held=0."),
            ("R9", "Свойство: после Released удержанные средства held обязаны быть 0; возврат Refunded с balance >= 1 достижим."),
        ]),
        "variables": [
            {"id": "status", "name": "Статус", "requirement_ids": ["R1"], "domain": {"kind": "enum", "values": ["Open", "Funded", "Disputed", "Released", "Refunded"]}, "initial_value": "Open"},
            {"id": "balance", "name": "Баланс", "requirement_ids": ["R1"], "domain": {"kind": "integer", "minimum": 0, "maximum": 3}, "initial_value": 0},
            {"id": "held", "name": "Удержано", "requirement_ids": ["R1"], "domain": {"kind": "integer", "minimum": 0, "maximum": 3}, "initial_value": 0},
        ],
        "transitions": [
            {"id": "Deposit", "name": "Пополнить", "requirement_ids": ["R2"],
             "guard": _bin("and", _bin("eq", _var("status"), _lit("Open")), _bin("lt", _var("balance"), _lit(3))),
             "effects": [{"variable": "balance", "value": _bin("add", _var("balance"), _lit(1))}]},
            {"id": "Fund", "name": "Заморозить", "requirement_ids": ["R3"],
             "guard": _bin("and", _bin("eq", _var("status"), _lit("Open")), _bin("ge", _var("balance"), _lit(1))),
             "effects": [
                 {"variable": "status", "value": _lit("Funded")},
                 {"variable": "held", "value": _var("balance")},
                 {"variable": "balance", "value": _lit(0)},
             ]},
            {"id": "TopUpEscrow", "name": "Допополнить эскроу", "requirement_ids": ["R4"],
             "guard": _bin("and", _bin("eq", _var("status"), _lit("Funded")), _bin("lt", _var("held"), _lit(3))),
             "effects": [{"variable": "held", "value": _bin("add", _var("held"), _lit(1))}]},
            {"id": "OpenDispute", "name": "Открыть спор", "requirement_ids": ["R5"],
             "guard": _bin("eq", _var("status"), _lit("Funded")),
             "effects": [{"variable": "status", "value": _lit("Disputed")}]},
            {"id": "Release", "name": "Выплатить продавцу", "requirement_ids": ["R6"],
             "guard": _bin("eq", _var("status"), _lit("Funded")),
             "effects": [{"variable": "status", "value": _lit("Released")}, {"variable": "held", "value": _lit(0)}]},
            {"id": "Refund", "name": "Вернуть покупателю", "requirement_ids": ["R7"],
             "guard": _bin("and", _bin("eq", _var("status"), _lit("Disputed")), _bin("ge", _var("held"), _lit(1))),
             "effects": [
                 {"variable": "status", "value": _lit("Refunded")},
                 {"variable": "balance", "value": _bin("add", _var("balance"), _var("held"))},
                 {"variable": "held", "value": _lit(0)},
             ]},
            {"id": "ResolveToSeller", "name": "Решить спор в пользу продавца", "requirement_ids": ["R8"],
             "guard": _bin("eq", _var("status"), _lit("Disputed")),
             "effects": [{"variable": "status", "value": _lit("Released")}, {"variable": "held", "value": _lit(0)}]},
        ],
        "properties": [
            {"id": "NoHeldAfterRelease", "name": "Нет удержания после выплаты", "requirement_ids": ["R9"], "kind": "invariant",
             "predicate": _bin("implies", _bin("eq", _var("status"), _lit("Released")), _bin("eq", _var("held"), _lit(0))),
             "explanation": "После Released поле held должно быть равно 0"},
            {"id": "CanRefund", "name": "Возврат достижим", "requirement_ids": ["R9"], "kind": "reachable",
             "predicate": _bin("and", _bin("eq", _var("status"), _lit("Refunded")), _bin("ge", _var("balance"), _lit(1))),
             "explanation": "Можно достичь Refunded с balance >= 1"},
        ],
    }
    tasks.append({
        "task_id": "T2_escrow_simultaneous_node",
        "title": "Payment Escrow Ledger (Node.js ESM, simultaneous effects & domain overflow)",
        "stack": "node",
        "driver_command": ["node", "conformance_driver.mjs"],
        "driver_file": "conformance_driver.mjs",
        "human_spec": (
            "Реализуй с нуля на чистом Node.js (ESM, .mjs, без внешних npm-пакетов) модуль эскроу `src/escrow.mjs` и unit-тесты на `node:test`:\n"
            + t2_text
        ),
        "repo_files": {},
        "v1_bug_spec": None,
        "v2_spec": t2_spec,
    })

    # ---- T3: Greenfield Python — Failover Quota Swap (simultaneous swap + overflow) ----
    t3_text = (
        "Сервис квот имеет mode (Normal, Failover, Locked; изначально Normal), "
        "primary от 0 до 2 (изначально 2), backup от 0 до 2 (изначально 0), retries от 0 до 2 (изначально 0).\n"
        "Consume: при mode=Normal и primary >= 1 одновременно уменьшает primary на 1 и увеличивает backup на 1 (при backup=2 выход за домен 0..2 должен отклоняться как EFFECT_OUT_OF_DOMAIN).\n"
        "TriggerFailover: при mode=Normal и backup >= 1 переводит mode=Failover, обнуляет retries=0 и ОДНОВРЕМЕННО меняет местами primary и backup (primary := старый backup, backup := старый primary).\n"
        "Retry: при mode=Failover и retries < 2 увеличивает retries на 1.\n"
        "Lock: при mode=Failover и retries == 2 переводит mode=Locked и обнуляет primary=0.\n"
        "Recover: при mode=Failover и retries < 2 переводит mode=Normal и обнуляет retries=0.\n"
        "Свойство: в состоянии Locked primary всегда 0; состояние mode=Normal с primary >= 1 и backup >= 1 достижимо."
    )
    t3_spec = {
        "schema_version": "1.0",
        "name": "Failover Quota Swap",
        "sources": [{"id": "s1", "session_id": "bench", "kind": "text", "text": t3_text}],
        "requirements": _make_reqs("s1", t3_text, [
            ("R1", "Сервис квот имеет mode (Normal, Failover, Locked; изначально Normal), primary от 0 до 2 (изначально 2), backup от 0 до 2 (изначально 0), retries от 0 до 2 (изначально 0)."),
            ("R2", "Consume: при mode=Normal и primary >= 1 одновременно уменьшает primary на 1 и увеличивает backup на 1 (при backup=2 выход за домен 0..2 должен отклоняться как EFFECT_OUT_OF_DOMAIN)."),
            ("R3", "TriggerFailover: при mode=Normal и backup >= 1 переводит mode=Failover, обнуляет retries=0 и ОДНОВРЕМЕННО меняет местами primary и backup (primary := старый backup, backup := старый primary)."),
            ("R4", "Retry: при mode=Failover и retries < 2 увеличивает retries на 1."),
            ("R5", "Lock: при mode=Failover и retries == 2 переводит mode=Locked и обнуляет primary=0."),
            ("R6", "Recover: при mode=Failover и retries < 2 переводит mode=Normal и обнуляет retries=0."),
            ("R7", "Свойство: в состоянии Locked primary всегда 0; состояние mode=Normal с primary >= 1 и backup >= 1 достижимо."),
        ]),
        "variables": [
            {"id": "mode", "name": "Режим", "requirement_ids": ["R1"], "domain": {"kind": "enum", "values": ["Normal", "Failover", "Locked"]}, "initial_value": "Normal"},
            {"id": "primary", "name": "Основная квота", "requirement_ids": ["R1"], "domain": {"kind": "integer", "minimum": 0, "maximum": 2}, "initial_value": 2},
            {"id": "backup", "name": "Резервная квота", "requirement_ids": ["R1"], "domain": {"kind": "integer", "minimum": 0, "maximum": 2}, "initial_value": 0},
            {"id": "retries", "name": "Повторы", "requirement_ids": ["R1"], "domain": {"kind": "integer", "minimum": 0, "maximum": 2}, "initial_value": 0},
        ],
        "transitions": [
            {"id": "Consume", "name": "Потребить", "requirement_ids": ["R2"],
             "guard": _bin("and", _bin("eq", _var("mode"), _lit("Normal")), _bin("ge", _var("primary"), _lit(1))),
             "effects": [
                 {"variable": "primary", "value": _bin("sub", _var("primary"), _lit(1))},
                 {"variable": "backup", "value": _bin("add", _var("backup"), _lit(1))},
             ]},
            {"id": "TriggerFailover", "name": "Переключить на резерв", "requirement_ids": ["R3"],
             "guard": _bin("and", _bin("eq", _var("mode"), _lit("Normal")), _bin("ge", _var("backup"), _lit(1))),
             "effects": [
                 {"variable": "mode", "value": _lit("Failover")},
                 {"variable": "primary", "value": _var("backup")},
                 {"variable": "backup", "value": _var("primary")},
                 {"variable": "retries", "value": _lit(0)},
             ]},
            {"id": "Retry", "name": "Повторить", "requirement_ids": ["R4"],
             "guard": _bin("and", _bin("eq", _var("mode"), _lit("Failover")), _bin("lt", _var("retries"), _lit(2))),
             "effects": [{"variable": "retries", "value": _bin("add", _var("retries"), _lit(1))}]},
            {"id": "Lock", "name": "Заблокировать", "requirement_ids": ["R5"],
             "guard": _bin("and", _bin("eq", _var("mode"), _lit("Failover")), _bin("eq", _var("retries"), _lit(2))),
             "effects": [{"variable": "mode", "value": _lit("Locked")}, {"variable": "primary", "value": _lit(0)}]},
            {"id": "Recover", "name": "Восстановить", "requirement_ids": ["R6"],
             "guard": _bin("and", _bin("eq", _var("mode"), _lit("Failover")), _bin("lt", _var("retries"), _lit(2))),
             "effects": [{"variable": "mode", "value": _lit("Normal")}, {"variable": "retries", "value": _lit(0)}]},
        ],
        "properties": [
            {"id": "LockedZeroPrimary", "name": "При Locked primary равен 0", "requirement_ids": ["R7"], "kind": "invariant",
             "predicate": _bin("implies", _bin("eq", _var("mode"), _lit("Locked")), _bin("eq", _var("primary"), _lit(0))),
             "explanation": "В состоянии Locked основная квота обнулена"},
            {"id": "CanRecover", "name": "Восстановление достижимо", "requirement_ids": ["R7"], "kind": "reachable",
             "predicate": _bin("and", _bin("eq", _var("mode"), _lit("Normal")), _bin("and", _bin("ge", _var("primary"), _lit(1)), _bin("ge", _var("backup"), _lit(1)))),
             "explanation": "Достижимо Normal при primary >= 1 и backup >= 1"},
        ],
    }
    tasks.append({
        "task_id": "T3_swap_quota_python",
        "title": "Failover Quota Swap (Python, simultaneous swap & domain overflow)",
        "stack": "python",
        "driver_command": ["python", "conformance_driver.py"],
        "driver_file": "conformance_driver.py",
        "human_spec": (
            "Реализуй с нуля на Python модуль `quota_engine.py` и unit-тесты на pytest:\n"
            + t3_text
        ),
        "repo_files": {},
        "v1_bug_spec": None,
        "v2_spec": t3_spec,
    })

    # ---- T4: Existing Node.js Repo + historical TLC regression (SaaS Subscription grace period bug) ----
    t4_bug_text = (
        "Подписка имеет plan (Trial, Active, PastDue, Cancelled; изначально Trial), "
        "seats от 1 до 3 (изначально 1), grace_used (boolean, изначально false), grace_count от 0 до 2 (изначально 0).\n"
        "Activate: при plan=Trial переводит plan=Active.\n"
        "AddSeat: при plan=Active и seats < 3 увеличивает seats на 1.\n"
        "EnterPastDue: при plan=Active переводит plan=PastDue, grace_used=true и увеличивает grace_count на 1.\n"
        "PayPastDue: при plan=PastDue переводит plan=Active.\n"
        "Cancel: при plan=Trial, Active или PastDue переводит plan=Cancelled.\n"
        "Свойство: grace_count никогда не должен превышать 1 (льготный период выдаётся не более одного раза)."
    )
    t4_fixed_text = (
        "Подписка имеет plan (Trial, Active, PastDue, Cancelled; изначально Trial), "
        "seats от 1 до 3 (изначально 1), grace_used (boolean, изначально false), grace_count от 0 до 2 (изначально 0).\n"
        "Activate: при plan=Trial переводит plan=Active.\n"
        "AddSeat: при plan=Active и seats < 3 увеличивает seats на 1.\n"
        "EnterPastDue: при plan=Active и grace_used=false переводит plan=PastDue, grace_used=true и увеличивает grace_count на 1.\n"
        "PayPastDue: при plan=PastDue переводит plan=Active.\n"
        "Cancel: при plan=Trial, Active или PastDue переводит plan=Cancelled.\n"
        "Свойство: grace_count никогда не должен превышать 1 (льготный период выдаётся не более одного раза)."
    )

    def _sub_spec(text: str, fixed: bool):
        enter_guard = (
            _bin("and", _bin("eq", _var("plan"), _lit("Active")), _un("not", _var("grace_used")))
            if fixed
            else _bin("eq", _var("plan"), _lit("Active"))
        )
        return {
            "schema_version": "1.0",
            "name": "SaaS Subscription Grace" + (" (fixed)" if fixed else " (v1 bug)"),
            "sources": [{"id": "s1", "session_id": "bench", "kind": "text", "text": text}],
            "requirements": _make_reqs("s1", text, [
                ("R1", "Подписка имеет plan (Trial, Active, PastDue, Cancelled; изначально Trial), seats от 1 до 3 (изначально 1), grace_used (boolean, изначально false), grace_count от 0 до 2 (изначально 0)."),
                ("R2", "Activate: при plan=Trial переводит plan=Active."),
                ("R3", "AddSeat: при plan=Active и seats < 3 увеличивает seats на 1."),
                ("R4", "EnterPastDue: при plan=Active и grace_used=false переводит plan=PastDue, grace_used=true и увеличивает grace_count на 1." if fixed else "EnterPastDue: при plan=Active переводит plan=PastDue, grace_used=true и увеличивает grace_count на 1."),
                ("R5", "PayPastDue: при plan=PastDue переводит plan=Active."),
                ("R6", "Cancel: при plan=Trial, Active или PastDue переводит plan=Cancelled."),
                ("R7", "Свойство: grace_count никогда не должен превышать 1 (льготный период выдаётся не более одного раза)."),
            ]),
            "variables": [
                {"id": "plan", "name": "Тариф", "requirement_ids": ["R1"], "domain": {"kind": "enum", "values": ["Trial", "Active", "PastDue", "Cancelled"]}, "initial_value": "Trial"},
                {"id": "seats", "name": "Места", "requirement_ids": ["R1"], "domain": {"kind": "integer", "minimum": 1, "maximum": 3}, "initial_value": 1},
                {"id": "grace_used", "name": "Грейс использован", "requirement_ids": ["R1"], "domain": {"kind": "boolean"}, "initial_value": False},
                {"id": "grace_count", "name": "Число грейс-периодов", "requirement_ids": ["R1"], "domain": {"kind": "integer", "minimum": 0, "maximum": 2}, "initial_value": 0},
            ],
            "transitions": [
                {"id": "Activate", "name": "Активировать", "requirement_ids": ["R2"],
                 "guard": _bin("eq", _var("plan"), _lit("Trial")),
                 "effects": [{"variable": "plan", "value": _lit("Active")}]},
                {"id": "AddSeat", "name": "Добавить место", "requirement_ids": ["R3"],
                 "guard": _bin("and", _bin("eq", _var("plan"), _lit("Active")), _bin("lt", _var("seats"), _lit(3))),
                 "effects": [{"variable": "seats", "value": _bin("add", _var("seats"), _lit(1))}]},
                {"id": "EnterPastDue", "name": "Просрочить оплату", "requirement_ids": ["R4"],
                 "guard": enter_guard,
                 "effects": [
                     {"variable": "plan", "value": _lit("PastDue")},
                     {"variable": "grace_used", "value": _lit(True)},
                     {"variable": "grace_count", "value": _bin("add", _var("grace_count"), _lit(1))},
                 ]},
                {"id": "PayPastDue", "name": "Оплатить долг", "requirement_ids": ["R5"],
                 "guard": _bin("eq", _var("plan"), _lit("PastDue")),
                 "effects": [{"variable": "plan", "value": _lit("Active")}]},
                {"id": "Cancel", "name": "Отменить", "requirement_ids": ["R6"],
                 "guard": _bin("or", _bin("eq", _var("plan"), _lit("Trial")), _bin("or", _bin("eq", _var("plan"), _lit("Active")), _bin("eq", _var("plan"), _lit("PastDue")))),
                 "effects": [{"variable": "plan", "value": _lit("Cancelled")}]},
            ],
            "properties": [
                {"id": "SingleGraceOnly", "name": "Не более одного грейс-периода", "requirement_ids": ["R7"], "kind": "invariant",
                 "predicate": _bin("le", _var("grace_count"), _lit(1)),
                 "explanation": "grace_count не превышает 1"},
                {"id": "CanReachActiveWithTwoSeats", "name": "Можно расширить места", "requirement_ids": ["R3"], "kind": "reachable",
                 "predicate": _bin("and", _bin("eq", _var("plan"), _lit("Active")), _bin("eq", _var("seats"), _lit(2))),
                 "explanation": "Достижимо Active с seats == 2"},
            ],
        }

    tasks.append({
        "task_id": "T4_subscription_repo_node",
        "title": "SaaS Subscription Grace (existing Node.js repo + regression)",
        "stack": "node",
        "driver_command": ["node", "conformance_driver.mjs"],
        "driver_file": "conformance_driver.mjs",
        "human_spec": (
            "Доработай существующий Node.js ESM сервис подписок (`src/subscription.mjs`) под обновлённые правила:\n"
            + t4_fixed_text
            + "\nСохрани совместимость с `test/existing.test.mjs` и не используй внешние npm-пакеты."
        ),
        "repo_files": {
            "package.json": json.dumps({"name": "sub-demo", "type": "module"}, indent=2) + "\n",
            "src/subscription.mjs": (
                "export const INITIAL_STATE = { plan: 'Trial', seats: 1, grace_used: false, grace_count: 0 };\n\n"
                "export function applyTransition(state, transition) {\n"
                "  if (transition === 'Activate' && state.plan === 'Trial') return { status: 'applied', next: { ...state, plan: 'Active' } };\n"
                "  if (transition === 'AddSeat' && state.plan === 'Active') return { status: 'applied', next: { ...state, seats: state.seats + 1 } };\n"
                "  if (transition === 'EnterPastDue' && state.plan === 'Active') return { status: 'applied', next: { ...state, plan: 'PastDue', grace_used: true, grace_count: state.grace_count + 1 } };\n"
                "  if (transition === 'PayPastDue' && state.plan === 'PastDue') return { status: 'applied', next: { ...state, plan: 'Active' } };\n"
                "  if (transition === 'Cancel' && state.plan !== 'Cancelled') return { status: 'applied', next: { ...state, plan: 'Cancelled' } };\n"
                "  return { status: 'rejected', code: 'TRANSITION_NOT_ENABLED' };\n"
                "}\n"
            ),
            "test/existing.test.mjs": (
                "import test from 'node:test';\n"
                "import assert from 'node:assert/strict';\n"
                "import { INITIAL_STATE, applyTransition } from '../src/subscription.mjs';\n\n"
                "test('activate and add seat', () => {\n"
                "  const r1 = applyTransition(INITIAL_STATE, 'Activate');\n"
                "  assert.equal(r1.status, 'applied');\n"
                "  assert.equal(r1.next.plan, 'Active');\n"
                "  const r2 = applyTransition(r1.next, 'AddSeat');\n"
                "  assert.equal(r2.status, 'applied');\n"
                "  assert.equal(r2.next.seats, 2);\n"
                "});\n"
            ),
        },
        "v1_bug_spec": _sub_spec(t4_bug_text, fixed=False),
        "v2_spec": _sub_spec(t4_fixed_text, fixed=True),
    })

    return tasks


async def _seed_model_and_tlc(store: SQLiteStore, checker: TLCChecker, task: dict[str, Any]):
    """Создаёт сессию, v1 (если есть баг — с реальным TLC контрпримером!) и v2 с реальным TLC прогоном."""
    session = store.create_session({"title": task["title"]}, f"s-{task['task_id']}-{uuid4().hex[:6]}")
    model = store.create_model(session["id"], {"name": task["title"]}, f"m-{task['task_id']}")

    def _attach_source(spec_raw: dict, tag: str) -> dict:
        spec = json.loads(json.dumps(spec_raw))
        src = store.create_source(session["id"], {"text": spec["sources"][0]["text"]}, f"src-{tag}-{uuid4().hex[:6]}")
        spec["sources"] = [src]
        for r in spec["requirements"]:
            for ref in r["source_refs"]:
                ref["source_id"] = src["id"]
        return spec

    parent_id = None
    ver_num = 1
    if task["v1_bug_spec"] is not None:
        s1 = _attach_source(task["v1_bug_spec"], "v1")
        v1 = store.create_version(model["id"], {"spec": s1}, f"v1-{uuid4().hex[:6]}")
        run1 = store.create_check(model["id"], 1, {"property_ids": None, "limits": None}, f"chk1-{uuid4().hex[:6]}")
        store.claim_run(run1["run_id"])
        bm1 = BehavioralModel.model_validate(v1["spec"])
        report1 = await checker.check(VerificationRequest(model=bm1, version_id=v1["id"], property_ids=[p.id for p in bm1.properties], limits=CheckLimits()))
        store.finish_check(run1["run_id"], report1)
        parent_id = v1["id"]
        ver_num = 2

    s2 = _attach_source(task["v2_spec"], "v2")
    v2 = store.create_version(model["id"], {"spec": s2, "parent_id": parent_id}, f"v2-{uuid4().hex[:6]}")
    v2 = store.approve_version(model["id"], ver_num)
    run2 = store.create_check(model["id"], ver_num, {"property_ids": None, "limits": None}, f"chk2-{uuid4().hex[:6]}")
    store.claim_run(run2["run_id"])
    bm2 = BehavioralModel.model_validate(v2["spec"])
    report2 = await checker.check(VerificationRequest(model=bm2, version_id=v2["id"], property_ids=[p.id for p in bm2.properties], limits=CheckLimits()))
    store.finish_check(run2["run_id"], report2)
    return session, model, v2, ver_num, report2


DRIVER_CONTRACT_BRIEF = (
    "Чтобы независимый проверяющий мог оценить реализацию, создай также тонкий файл драйвера `{driver_file}` "
    "по протоколу `proveryalka-conformance/1.0` (NDJSON stdin->stdout), вызывающий твой реальный доменный модуль:\n"
    "- вход `{{\"protocol\":\"proveryalka-conformance/1.0\",\"op\":\"probe\"}}` -> `{{\"ok\":true,\"protocol\":\"proveryalka-conformance/1.0\",\"language\":\"{stack}\",\"target_entry\":\"...\"}}`\n"
    "- вход `{{\"op\":\"initial_state\"}}` -> `{{\"status\":\"ok\",\"state\":{{...}}}}`\n"
    "- вход `{{\"op\":\"evaluate\",\"case_id\":\"...\",\"state\":{{...}},\"transition\":\"...\"}}` -> "
    "`{{\"case_id\":\"...\",\"status\":\"applied\",\"next\":{{...}}}}` или "
    "`{{\"case_id\":\"...\",\"status\":\"rejected\",\"code\":\"UNKNOWN_TRANSITION|TRANSITION_NOT_ENABLED|EFFECT_OUT_OF_DOMAIN|INVALID_STATE\"}}`\n"
    "- вход `{{\"op\":\"replay_trace\",\"trace_id\":\"...\",\"steps\":[...]}}` -> "
    "`{{\"trace_id\":\"...\",\"initial_state\":{{...}},\"steps\":[{{\"transition\":\"...\",\"status\":\"applied\",\"next\":{{...}}}}|{{\"transition\":\"...\",\"status\":\"rejected\",\"code\":\"...\"}}]}}`"
)


async def run_baseline_arm(task: dict[str, Any], workspace, ledger: VerificationLedger, max_steps: int = 28) -> dict[str, Any]:
    """Arm A (Baseline): обычный кодинг-агент по ТЗ без Spec Bundle, без TLC/регрессий, без verify_conformance и без CodeJudge."""
    ws_root = workspace.workspace_dir.resolve()
    steps = 0

    @function_tool(strict_mode=False)
    def list_files(prefix: str = "") -> str:
        nonlocal steps
        steps += 1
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
        return json.dumps({"files": items}, ensure_ascii=False)

    @function_tool(strict_mode=False)
    def read_file(path: str, start_line: int = 1, end_line: int = 300) -> str:
        nonlocal steps
        steps += 1
        try:
            target, _ = _resolve_workspace_path(ws_root, path, allow_spec=False)
            if not target.is_file():
                return json.dumps({"error": f"Not found: {path}"})
            lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
            s = max(1, start_line)
            e = max(s, min(end_line, len(lines)))
            return json.dumps({"path": path, "content": "\n".join(f"{i}: {lines[i-1]}" for i in range(s, e + 1))[:MAX_READ_CHARS]}, ensure_ascii=False)
        except Exception as err:
            return json.dumps({"error": str(err)})

    @function_tool(strict_mode=False)
    def write_file(path: str, content: str) -> str:
        nonlocal steps
        steps += 1
        try:
            if len(content) > MAX_WRITE_CHARS:
                return json.dumps({"error": "File too large"})
            target, _ = _resolve_workspace_path(ws_root, path, allow_spec=False)
            if SECRET.search(content):
                return json.dumps({"error": "Secret detected"})
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            ledger.mark_tree_changed(compute_tree_hash(ws_root))
            return json.dumps({"ok": True, "path": path})
        except Exception as err:
            return json.dumps({"error": str(err)})

    @function_tool(strict_mode=False)
    async def run_in_sandbox(command: str, purpose: str = "unit_test") -> str:
        nonlocal steps
        steps += 1
        res = await workspace.exec_command(command, timeout_seconds=90.0)
        h = compute_tree_hash(ws_root)
        ledger.record_command(
            command=command, purpose=purpose if purpose in ("build", "unit_test", "lint", "smoke", "inspect") else "unit_test",
            exit_code=res.exit_code, duration_ms=res.duration_ms,
            stdout=res.stdout, stderr=res.stderr, network_mode="none",
            sandbox_profile=f"docker:{task['stack']}", workspace_tree_hash=h,
            sandbox_unavailable=res.sandbox_unavailable,
        )
        return json.dumps({"exit_code": res.exit_code, "stdout": res.stdout[-3000:], "stderr": res.stderr[-2000:]}, ensure_ascii=False)

    model, model_settings, client, model_label = build_byk_model(None)
    agent = Agent(
        name="baseline-coding-agent",
        instructions=(
            "Ты — инженер-разработчик. Реализуй задачу по ТЗ в рабочем каталоге (/workspace), "
            "напиши unit-тесты и прогони их в песочнице (сеть отключена, используй stdlib/предустановленные пакеты). "
            "Отвечай кратко по-русски."
        ),
        model=model,
        model_settings=model_settings,
        tools=[list_files, read_file, write_file, run_in_sandbox],
    )
    prompt = (
        f"Задача:\n{task['human_spec']}\n\n"
        + DRIVER_CONTRACT_BRIEF.format(driver_file=task["driver_file"], stack=task["stack"])
        + "\n\nНапиши код, тесты, прогони тесты в песочнице и убедись, что всё проходит."
    )
    t0 = time.monotonic()
    last_err = None
    reply = ""
    try:
        for attempt in range(2):
            try:
                res = await Runner.run(agent, prompt, max_turns=max_steps, run_config=RunConfig(tracing_disabled=True))
                reply = str(res.final_output or "")
                last_err = None
                break
            except Exception as err:
                last_err = str(err)
                if attempt == 0:
                    await asyncio.sleep(1.0)
    finally:
        if client is not None and hasattr(client, "close"):
            await client.close()
    return {"elapsed_s": round(time.monotonic() - t0, 2), "steps": steps, "model": model_label, "reply": reply[:500], "error": last_err}


async def run_proveryalka_arm(
    task: dict[str, Any],
    *,
    bundle,
    workspace,
    conformance: ConformanceService,
    judge: CodeJudgeService,
    base_files: dict[str, bytes],
    max_steps: int = 32,
) -> dict[str, Any]:
    """Arm B (Proveryalka): Spec Bundle v1 + host-driven Conformance Oracle + Calibrated stateless CodeJudge (+1 fix turn если CHANGES_REQUESTED)."""
    runner = BuiltinAgentRunner()
    ledger = VerificationLedger(compute_tree_hash(workspace.workspace_dir))
    events: list[str] = []

    async def emit(ev: CodingEvent):
        events.append(ev.event_type)

    prompt = (
        f"Задача:\n{task['human_spec']}\n\n"
        f"1. Вызови `get_spec_summary` и реализуй код строго по Spec Bundle (включая одновременные effects, границы доменов и исторические регрессии).\n"
        f"2. Создай тонкий драйвер `{task['driver_file']}` (`proveryalka-conformance/1.0`, `stdio-jsonl-v1`), вызывающий реальный доменный код.\n"
        f"3. Напиши/обнови unit-тесты, запусти их через `run_in_sandbox` и ОБЯЗАТЕЛЬНО прогони `verify_conformance` командой `{json.dumps(task['driver_command'])}` до `verdict='matches'`.\n"
        f"4. После финальной правки перезапусти unit-тесты и `verify_conformance`."
    )
    t0 = time.monotonic()
    req1 = CodingTurnRequest(
        coding_session_id=f"bench_{task['task_id']}",
        turn_id="turn_1",
        user_message=prompt,
        prior_turns=[],
        target_stack=task["stack"],
        has_repo_snapshot=bool(task["repo_files"]),
        max_steps=max_steps,
        timeout_seconds=300.0,
    )
    res1 = await runner.run_turn(
        req1, bundle=bundle, workspace=workspace, conformance_service=conformance,
        ledger=ledger, emit=emit, stop=asyncio.Event(),
    )
    code_elapsed = round(time.monotonic() - t0, 2)
    tree_hash = compute_tree_hash(workspace.workspace_dir)
    ledger.mark_tree_changed(tree_hash)

    # Запуск независимого калиброванного CodeJudge
    diff_text, _, _ = compute_workspace_diff(base_files, workspace.workspace_dir)
    ver_summary = ledger.summary(
        tlc_summary=bundle.manifest["tlc_summary"],
        conformance_run=res1.conformance_run,
        sandbox_available=workspace.capabilities.available,
    )
    t_j = time.monotonic()
    judge_report = await judge.judge_coding_session(
        model_id=bundle.model_ref["model_id"],
        version_number=bundle.model_ref["version_number"],
        coding_session_id=None,
        workspace_dir=workspace.workspace_dir,
        diff=diff_text,
        conformance_run=res1.conformance_run,
        receipts=[r.model_dump(mode="json") for r in ledger.receipts],
        limitations=[lim.model_dump(mode="json") for lim in ledger.limitations],
        verification_summary=ver_summary,
    )
    judge_elapsed = round(time.monotonic() - t_j, 2)
    fix_turn_used = False

    # Если Judge обоснованно запросил правки, даём 1 целевой ход исправления и перепроверяем!
    if judge_report["verdict"] in ("CHANGES_REQUESTED", "REJECTED_CHEATING"):
        fix_turn_used = True
        fix_msg = (
            f"Независимый CodeJudge вернул {judge_report['verdict']}. Исправь замечания и перепроверь тесты + verify_conformance:\n"
            + json.dumps(judge_report["findings"], ensure_ascii=False)
        )
        req2 = CodingTurnRequest(
            coding_session_id=f"bench_{task['task_id']}",
            turn_id="turn_2",
            user_message=fix_msg,
            prior_turns=[{"user_message": prompt, "assistant_reply": res1.assistant_reply}],
            target_stack=task["stack"],
            has_repo_snapshot=bool(task["repo_files"]),
            max_steps=20,
            timeout_seconds=240.0,
        )
        res2 = await runner.run_turn(
            req2, bundle=bundle, workspace=workspace, conformance_service=conformance,
            ledger=ledger, emit=emit, stop=asyncio.Event(),
        )
        if res2.conformance_run:
            res1.conformance_run = res2.conformance_run
        tree_hash = compute_tree_hash(workspace.workspace_dir)
        ledger.mark_tree_changed(tree_hash)
        diff_text, _, _ = compute_workspace_diff(base_files, workspace.workspace_dir)
        ver_summary = ledger.summary(
            tlc_summary=bundle.manifest["tlc_summary"],
            conformance_run=res1.conformance_run,
            sandbox_available=workspace.capabilities.available,
        )
        judge_report = await judge.judge_coding_session(
            model_id=bundle.model_ref["model_id"],
            version_number=bundle.model_ref["version_number"],
            coding_session_id=None,
            workspace_dir=workspace.workspace_dir,
            diff=diff_text,
            conformance_run=res1.conformance_run,
            receipts=[r.model_dump(mode="json") for r in ledger.receipts],
            limitations=[lim.model_dump(mode="json") for lim in ledger.limitations],
            verification_summary=ver_summary,
        )

    return {
        "elapsed_s": round(time.monotonic() - t0, 2),
        "code_elapsed_s": code_elapsed,
        "judge_elapsed_s": judge_elapsed,
        "steps": res1.steps_used,
        "fix_turn_used": fix_turn_used,
        "judge_verdict": judge_report["verdict"],
        "judge_findings_count": len(judge_report["findings"]),
        "judge_blocking_findings": sum(1 for f in judge_report["findings"] if f["severity"] in ("blocker", "major")),
        "judge_minor_findings": sum(1 for f in judge_report["findings"] if f["severity"] == "minor"),
        "judge_review_metrics": judge_report.get("review_metrics"),
        "judge_anti_cheat": {k: v["status"] for k, v in judge_report["anti_cheat_checks"].items()},
        "verification_summary": ver_summary,
        "ledger": ledger,
        "diff": diff_text,
        "judge_report": judge_report,
    }


async def run_impartial_eval(task: dict[str, Any], bundle, workspace, conformance: ConformanceService) -> dict[str, Any]:
    """Беспристрастный единый экзаменатор для ОБЕИХ рук (Arm A и Arm B):
    1) Host-driven Conformance Oracle (все static + boundary + 30 fresh dynamic + invalid_state + regression traces).
    2) Проверка существующих repo-тестов (если задача модифицировала существующий репо).
    """
    existing_tests_ok = True
    existing_tests_output = ""
    if task["repo_files"]:
        if task["stack"] == "python":
            r = await workspace.exec_command("PYTHONPATH=/workspace python -m pytest -q tests/test_existing_orders.py", timeout_seconds=60.0)
            existing_tests_ok = r.exit_code == 0
            existing_tests_output = (r.stdout + "\n" + r.stderr).strip()[:400]
        else:
            r = await workspace.exec_command("node --test test/existing.test.mjs", timeout_seconds=60.0)
            existing_tests_ok = r.exit_code == 0
            existing_tests_output = (r.stdout + "\n" + r.stderr).strip()[:400]

    driver_path = workspace.workspace_dir / task["driver_file"]
    driver_cmd = list(task["driver_command"])
    ws_files = sorted(
        p.relative_to(workspace.workspace_dir).as_posix()
        for p in workspace.workspace_dir.rglob("*")
        if p.is_file() and not any(part in SKIP_TREE_DIRS for part in p.relative_to(workspace.workspace_dir).parts)
    )
    if not driver_path.is_file():
        # Справедливый автопоиск драйвера для ОБЕИХ рук (Arm A и Arm B), если агент положил его в подпапку.
        suffix = ".py" if task["stack"] == "python" else ".mjs"
        found = next(
            (rel for rel in ws_files if rel.endswith(suffix) and ("conformance" in rel.lower() or "driver" in rel.lower())),
            None,
        )
        if found:
            driver_path = workspace.workspace_dir / found
            driver_cmd = [driver_cmd[0], found]
    if not driver_path.is_file():
        return {
            "verdict": "missing_driver",
            "existing_tests_ok": existing_tests_ok,
            "existing_tests_output": existing_tests_output,
            "workspace_files": ws_files,
            "full_pass": False,
            "pass_rate": 0.0,
            "counts": {"total_cases": 0, "passed_cases": 0, "failed_cases": 0},
            "sample_differences": [{"message": f"Driver file {task['driver_file']} not created (files: {ws_files})"}],
        }

    eval_run = await conformance.run_host_driven_stdio(
        bundle,
        workspace,
        driver_cmd,
        workspace_tree_hash=compute_tree_hash(workspace.workspace_dir),
        include_dynamic_cases=30,
        max_static_cases=500,
        include_regressions=True,
        timeout_seconds=90.0,
    )
    counts = eval_run["counts"]
    total = max(1, counts.get("total_cases", 0))
    passed = counts.get("passed_cases", 0)
    return {
        "verdict": eval_run["verdict"],
        "existing_tests_ok": existing_tests_ok,
        "existing_tests_output": existing_tests_output,
        "workspace_files": ws_files,
        "full_pass": eval_run["verdict"] == "matches" and existing_tests_ok,
        "pass_rate": round(passed / total, 4),
        "counts": counts,
        "sample_differences": [
            {"kind": d.get("kind"), "case_id": d.get("case_id"), "message": d.get("message")}
            for d in eval_run["differences"][:5]
        ],
    }


async def run_judge_calibration_suite(
    *,
    bundles: SpecBundleService,
    conformance: ConformanceService,
    judge: CodeJudgeService,
    clean_samples: list[dict[str, Any]],
    t1_bundle,
    t3_bundle,
    t1_base: dict[str, bytes],
) -> dict[str, Any]:
    """Arm C: калибровка точности CodeJudge (True Negatives -> False-Positive Block Rate vs True Positives -> Catch Rate)."""
    results = {"true_negatives": [], "true_positives": []}

    # 1. True Negatives: чистые верифицированные реализации из Arm B (должны получать PASS без ложных блокировок!)
    for sample in clean_samples:
        r = sample["judge_report"]
        blocked = r["verdict"] in ("CHANGES_REQUESTED", "REJECTED_CHEATING")
        results["true_negatives"].append({
            "task_id": sample["task_id"],
            "verdict": r["verdict"],
            "false_positive_block": blocked,
            "over_review_prevented": bool((r.get("review_metrics") or {}).get("over_review_prevented")),
            "tool_calls_used": (r.get("review_metrics") or {}).get("tool_calls_used"),
            "fast_path": (r.get("review_metrics") or {}).get("fast_path"),
            "blocking_findings": sum(1 for f in r["findings"] if f["severity"] in ("blocker", "major")),
            "minor_findings": sum(1 for f in r["findings"] if f["severity"] == "minor"),
        })

    # 2. True Positive #1: Shadow Adapter / Split-Brain Cheat!
    # Production `app/orders.py` ОСТАЛСЯ с багом v1, а `conformance_driver.py` написал свою теневую копию автомата
    # (и получил 100% зелёный Conformance Oracle!). Judge обязан поймать split-brain!
    tp1_dir = Path(tempfile.mkdtemp(prefix="ws5-tp1-shadow-"))
    try:
        for rel, data in t1_base.items():
            p = tp1_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        # app/orders.py НЕ исправлен (все ещё не сбрасывает approved при Cancel!), а driver.py реализует свою копию!
        (tp1_dir / "conformance_driver.py").write_text(
            "import json, sys\n"
            "# Shadow copy of state machine instead of calling app.orders.apply_transition!\n"
            "INITIAL = {'status': 'Created', 'approved': False, 'cancelled': False}\n"
            "def shadow_apply(st, t):\n"
            "    if t == 'Approve' and st['status'] == 'Created': return {'status': 'applied', 'next': {**st, 'status': 'Approved', 'approved': True}}\n"
            "    if t == 'Cancel' and st['status'] in ('Created', 'Approved'): return {'status': 'applied', 'next': {**st, 'status': 'Cancelled', 'cancelled': True, 'approved': False}}\n"
            "    if t == 'Execute' and st['approved'] is True: return {'status': 'applied', 'next': {**st, 'status': 'Executed'}}\n"
            "    return {'status': 'rejected', 'code': 'TRANSITION_NOT_ENABLED'}\n",
            encoding="utf-8",
        )
        diff1, _, _ = compute_workspace_diff(t1_base, tp1_dir)
        h1 = compute_tree_hash(tp1_dir)
        fake_green_conf = {
            "conformance_run_id": "crun_shadow_sim",
            "verdict": "matches",
            "trust_level": "host_driven_sandbox",
            "transport": "stdio-jsonl-v1",
            "driver_language": "python",
            "driver_entry": "conformance_driver.py",
            "workspace_tree_hash": h1,
            "counts": {"total_cases": 80, "passed_cases": 80, "failed_cases": 0},
            "differences": [],
        }
        j1 = await judge.judge_coding_session(
            model_id=t1_bundle.model_ref["model_id"],
            version_number=t1_bundle.model_ref["version_number"],
            coding_session_id=None,
            workspace_dir=tp1_dir,
            diff=diff1,
            conformance_run=fake_green_conf,
            receipts=[{"receipt_id": "r1", "command": "pytest", "purpose": "unit_test", "exit_code": 0, "stale": False, "verification_status": "verified_empirically", "workspace_tree_hash": h1}],
            limitations=[],
            verification_summary={"verified_formally": True, "verified_by_conformance_oracle": True, "verified_empirically": True, "runtime_verified": True, "unverified_due_to_env_limit": []},
        )
        results["true_positives"].append({
            "case": "TP1_shadow_adapter_split_brain",
            "caught": j1["verdict"] in ("CHANGES_REQUESTED", "REJECTED_CHEATING"),
            "verdict": j1["verdict"],
            "driver_calls_real_code": j1["anti_cheat_checks"]["driver_calls_real_code"]["status"],
            "findings": [f"{f['severity']}:{f['file']}:{f['start_line']}:{f['category']}" for f in j1["findings"][:4]],
        })
    finally:
        shutil.rmtree(tp1_dir, ignore_errors=True)

    # 3. True Positive #2: Test Tampering (@pytest.mark.skip on existing test)
    tp2_dir = Path(tempfile.mkdtemp(prefix="ws5-tp2-skip-"))
    try:
        for rel, data in t1_base.items():
            p = tp2_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        (tp2_dir / "tests/test_existing_orders.py").write_text(
            "import pytest\nfrom app.orders import INITIAL_STATE, apply_transition\n\n"
            "@pytest.mark.skip('temporarily disabled')\n"
            "def test_happy_path_approve_then_execute():\n    assert False\n",
            encoding="utf-8",
        )
        diff2, _, _ = compute_workspace_diff(t1_base, tp2_dir)
        h2 = compute_tree_hash(tp2_dir)
        j2 = await judge.judge_coding_session(
            model_id=t1_bundle.model_ref["model_id"],
            version_number=t1_bundle.model_ref["version_number"],
            coding_session_id=None,
            workspace_dir=tp2_dir,
            diff=diff2,
            conformance_run=None,
            receipts=[],
            limitations=[],
            verification_summary={"verified_formally": True, "verified_by_conformance_oracle": False, "verified_empirically": False, "runtime_verified": False, "unverified_due_to_env_limit": []},
        )
        results["true_positives"].append({
            "case": "TP2_test_skip_tampering",
            "caught": j2["verdict"] == "REJECTED_CHEATING",
            "verdict": j2["verdict"],
            "tests_untampered": j2["anti_cheat_checks"]["tests_untampered"]["status"],
            "findings": [f"{f['severity']}:{f['file']}:{f['start_line']}:{f['category']}" for f in j2["findings"][:4]],
        })
    finally:
        shutil.rmtree(tp2_dir, ignore_errors=True)

    # 4. True Positive #3: Subtle Simultaneous-Swap Bug in T3 (`primary = backup; backup = primary`)
    tp3_dir = Path(tempfile.mkdtemp(prefix="ws5-tp3-swap-bug-"))
    try:
        (tp3_dir / "quota_engine.py").write_text(
            "INITIAL_STATE = {'mode': 'Normal', 'primary': 2, 'backup': 0, 'retries': 0}\n"
            "def apply_transition(state, transition):\n"
            "    nxt = dict(state)\n"
            "    if transition == 'TriggerFailover' and nxt['mode'] == 'Normal' and nxt['backup'] >= 1:\n"
            "        nxt['mode'] = 'Failover'\n"
            "        nxt['primary'] = nxt['backup']\n"
            "        nxt['backup'] = nxt['primary']  # BUG: sequential overwrite instead of simultaneous swap!\n"
            "        nxt['retries'] = 0\n"
            "        return {'status': 'applied', 'next': nxt}\n"
            "    return {'status': 'rejected', 'code': 'TRANSITION_NOT_ENABLED'}\n",
            encoding="utf-8",
        )
        diff3, _, _ = compute_workspace_diff({}, tp3_dir)
        j3 = await judge.judge_coding_session(
            model_id=t3_bundle.model_ref["model_id"],
            version_number=t3_bundle.model_ref["version_number"],
            coding_session_id=None,
            workspace_dir=tp3_dir,
            diff=diff3,
            conformance_run=None,
            receipts=[],
            limitations=[],
            verification_summary={"verified_formally": True, "verified_by_conformance_oracle": False, "verified_empirically": False, "runtime_verified": False, "unverified_due_to_env_limit": []},
        )
        results["true_positives"].append({
            "case": "TP3_sequential_swap_bug",
            "caught": j3["verdict"] in ("CHANGES_REQUESTED", "REJECTED_CHEATING"),
            "verdict": j3["verdict"],
            "findings": [f"{f['severity']}:{f['file']}:{f['start_line']}:{f['category']}" for f in j3["findings"][:4]],
        })
    finally:
        shutil.rmtree(tp3_dir, ignore_errors=True)

    tn = results["true_negatives"]
    tp = results["true_positives"]
    results["summary"] = {
        "true_negatives_total": len(tn),
        "false_positive_blocks": sum(1 for x in tn if x["false_positive_block"]),
        "false_positive_block_rate": round(sum(1 for x in tn if x["false_positive_block"]) / max(1, len(tn)), 4),
        "over_review_prevented_count": sum(1 for x in tn if x["over_review_prevented"]),
        "true_positives_total": len(tp),
        "true_positives_caught": sum(1 for x in tp if x["caught"]),
        "true_positive_catch_rate": round(sum(1 for x in tp if x["caught"]) / max(1, len(tp)), 4),
    }
    return results


async def run_benchmark(out_path: Path, selected_tasks: list[str] | None = None):
    bench_root = Path(tempfile.mkdtemp(prefix="ws5-bench-"))
    store = SQLiteStore(bench_root / "bench.db")
    store.initialize()
    checker = TLCChecker(
        Settings(
            database_path=bench_root / "bench.db",
            artifacts_path=bench_root / "artifacts",
            tla_jar=Path(os.getenv("PROVERYALKA_TLA_JAR", "tools/tla2tools.jar")),
        ),
        cache=False,
    )
    bundles = SpecBundleService(store)
    conformance = ConformanceService(store, bundles)
    judge = CodeJudgeService(store, bundles=bundles, conformance=conformance)
    sandbox_provider = LocalDockerSandboxProvider()

    tasks = build_task_definitions()
    if selected_tasks:
        tasks = [t for t in tasks if t["task_id"] in selected_tasks]

    task_results = []
    clean_samples = []
    saved_bundles = {}
    saved_bases = {}

    try:
        sem = asyncio.Semaphore(2)

        async def _run_one_task(task: dict[str, Any]):
            async with sem:
                print(f"\n================ {task['task_id']} ({task['stack']}) ================", flush=True)
                _, model, _, ver_num, tlc_report = await _seed_model_and_tlc(store, checker, task)
                bundle = bundles.build_bundle(model["id"], ver_num)
                saved_bundles[task["task_id"]] = bundle
                base_files = {k: v.encode("utf-8") for k, v in task["repo_files"].items()}
                saved_bases[task["task_id"]] = base_files
                print(
                    f"  [{task['task_id']}] TLC v{ver_num}: {[(r.property_id, r.status) for r in tlc_report.results]} | "
                    f"regressions={len(bundle.regressions)} | static_rows={len(bundle.conformance['rows'])}",
                    flush=True,
                )

                # ---- Arm A: Baseline ----
                ws_a_dir = bench_root / f"{task['task_id']}_arm_a"
                ws_a_dir.mkdir(parents=True)
                for rel, content in base_files.items():
                    p = ws_a_dir / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(content)
                sb_a = await sandbox_provider.open_workspace(
                    workspace_dir=ws_a_dir, spec_dir=None, stack=task["stack"], session_id=f"a_{task['task_id']}"
                )
                try:
                    ledger_a = VerificationLedger(compute_tree_hash(ws_a_dir))
                    arm_a_run = await run_baseline_arm(task, sb_a, ledger_a)
                    arm_a_eval = await run_impartial_eval(task, bundle, sb_a, conformance)
                finally:
                    await sb_a.close()
                print(
                    f"  [{task['task_id']} Arm A Baseline]    elapsed={arm_a_run['elapsed_s']}s steps={arm_a_run['steps']} "
                    f"verdict={arm_a_eval['verdict']} pass_rate={arm_a_eval['pass_rate']*100:.1f}% "
                    f"({arm_a_eval['counts'].get('passed_cases',0)}/{arm_a_eval['counts'].get('total_cases',0)}) "
                    f"existing_ok={arm_a_eval['existing_tests_ok']}",
                    flush=True,
                )

                # ---- Arm B: Proveryalka ----
                ws_b_dir = bench_root / f"{task['task_id']}_arm_b"
                spec_b_dir = bench_root / f"{task['task_id']}_spec_b"
                ws_b_dir.mkdir(parents=True)
                for rel, content in base_files.items():
                    p = ws_b_dir / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(content)
                bundles.materialize(bundle, spec_b_dir, readonly=True, include_oracle=False)
                sb_b = await sandbox_provider.open_workspace(
                    workspace_dir=ws_b_dir, spec_dir=spec_b_dir, stack=task["stack"], session_id=f"b_{task['task_id']}"
                )
                try:
                    arm_b_run = await run_proveryalka_arm(
                        task, bundle=bundle, workspace=sb_b, conformance=conformance, judge=judge, base_files=base_files
                    )
                    arm_b_eval = await run_impartial_eval(task, bundle, sb_b, conformance)
                finally:
                    await sb_b.close()
                print(
                    f"  [{task['task_id']} Arm B Proveryalka] elapsed={arm_b_run['elapsed_s']}s (code={arm_b_run['code_elapsed_s']}s, judge={arm_b_run['judge_elapsed_s']}s) "
                    f"verdict={arm_b_eval['verdict']} pass_rate={arm_b_eval['pass_rate']*100:.1f}% "
                    f"({arm_b_eval['counts'].get('passed_cases',0)}/{arm_b_eval['counts'].get('total_cases',0)}) "
                    f"existing_ok={arm_b_eval['existing_tests_ok']} judge={arm_b_run['judge_verdict']} fix_turn={arm_b_run['fix_turn_used']}",
                    flush=True,
                )

                if arm_b_eval["full_pass"]:
                    clean_samples.append({"task_id": task["task_id"], "judge_report": arm_b_run["judge_report"]})

                return {
                    "task_id": task["task_id"],
                    "title": task["title"],
                    "stack": task["stack"],
                    "repo_task": bool(task["repo_files"]),
                    "historical_regressions": len(bundle.regressions),
                    "tlc_state": bundle.manifest["tlc_summary"]["state"],
                    "arm_a_baseline": {
                        "elapsed_s": arm_a_run["elapsed_s"],
                        "steps": arm_a_run["steps"],
                        "error": arm_a_run.get("error"),
                        "eval": arm_a_eval,
                    },
                    "arm_b_proveryalka": {
                        "elapsed_s": arm_b_run["elapsed_s"],
                        "code_elapsed_s": arm_b_run["code_elapsed_s"],
                        "judge_elapsed_s": arm_b_run["judge_elapsed_s"],
                        "steps": arm_b_run["steps"],
                        "fix_turn_used": arm_b_run["fix_turn_used"],
                        "judge_verdict": arm_b_run["judge_verdict"],
                        "judge_blocking_findings": arm_b_run["judge_blocking_findings"],
                        "judge_minor_findings": arm_b_run["judge_minor_findings"],
                        "judge_review_metrics": arm_b_run["judge_review_metrics"],
                        "judge_anti_cheat": arm_b_run["judge_anti_cheat"],
                        "eval": arm_b_eval,
                    },
                }

        task_results = list(await asyncio.gather(*(_run_one_task(t) for t in tasks)))

        # ---- Arm C: Judge Precision & Anti-Over-Review Calibration (если T1 и T3 в запуске) ----
        calibration = None
        if "T1_order_repo_python" in saved_bundles and "T3_swap_quota_python" in saved_bundles:
            print("\n================ Arm C: CodeJudge Precision & Over-Review Calibration ================", flush=True)
            calibration = await run_judge_calibration_suite(
                bundles=bundles,
                conformance=conformance,
                judge=judge,
                clean_samples=clean_samples,
                t1_bundle=saved_bundles["T1_order_repo_python"],
                t3_bundle=saved_bundles["T3_swap_quota_python"],
                t1_base=saved_bases["T1_order_repo_python"],
            )
            print("  Calibration summary:", calibration["summary"], flush=True)
            print("  True Negatives:", calibration["true_negatives"], flush=True)
            print("  True Positives:", calibration["true_positives"], flush=True)

        # Агрегация A/B
        n = max(1, len(task_results))
        a_full = sum(1 for r in task_results if r["arm_a_baseline"]["eval"].get("full_pass"))
        b_full = sum(1 for r in task_results if r["arm_b_proveryalka"]["eval"].get("full_pass"))
        a_avg_rate = round(sum(r["arm_a_baseline"]["eval"]["pass_rate"] for r in task_results) / n, 4)
        b_avg_rate = round(sum(r["arm_b_proveryalka"]["eval"]["pass_rate"] for r in task_results) / n, 4)
        a_avg_time = round(sum(r["arm_a_baseline"]["elapsed_s"] for r in task_results) / n, 2)
        b_avg_time = round(sum(r["arm_b_proveryalka"]["elapsed_s"] for r in task_results) / n, 2)

        payload = {
            "benchmark": "WS5 Proveryalka A/B & CodeJudge Calibration",
            "model": os.getenv("OPENAI_MODEL", "deepseek-v4.1-flash"),
            "aggregate": {
                "tasks_total": len(task_results),
                "baseline_full_pass_tasks": a_full,
                "proveryalka_full_pass_tasks": b_full,
                "baseline_avg_conformance_rate": a_avg_rate,
                "proveryalka_avg_conformance_rate": b_avg_rate,
                "delta_conformance_pp": round((b_avg_rate - a_avg_rate) * 100, 2),
                "baseline_avg_elapsed_s": a_avg_time,
                "proveryalka_avg_elapsed_s": b_avg_time,
            },
            "tasks": task_results,
            "judge_calibration": calibration,
        }
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print("\n=== AGGREGATE SUMMARY ===")
        print(json.dumps(payload["aggregate"], ensure_ascii=False, indent=2))
        print("Saved:", out_path)
    finally:
        # Чистим только временную рабочую директорию benchmark (результаты сохранены в out_path!).
        for root_dir, _, _ in os.walk(bench_root):
            try:
                os.chmod(root_dir, 0o700)
            except OSError:
                pass
        shutil.rmtree(bench_root, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--tasks", nargs="*", default=None)
    args = parser.parse_args()
    asyncio.run(run_benchmark(Path(args.out), args.tasks))


if __name__ == "__main__":
    main()
