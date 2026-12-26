"""WS5 сравнивает два способа реализации по готовому ТЗ и измеряет ревью отдельно.

Запуск:
  .venv/bin/python benchmarks/ws5_ab_benchmark.py --out <results.json>
"""
from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import shutil
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from agents import Agent, RunConfig, Runner, function_tool

from proveryalka.behavior import BehavioralModel
from proveryalka.checker import TLCChecker
from proveryalka.coding.builtin_runner import (
    MAX_READ_CHARS,
    MAX_WRITE_CHARS,
    _resolve_workspace_path,
)
from proveryalka.coding.ledger import (
    SKIP_TREE_DIRS,
    parse_test_counts,
    compute_tree_hash,
)
from proveryalka.coding.runner import build_byk_model
from proveryalka.coding.service import CodingService
from proveryalka.coding.sandbox import LocalDockerSandboxProvider
from proveryalka.config import Settings
from proveryalka.judge.service import CodeJudgeService
from proveryalka.sources.repositories.index import index_archive, manifest_hash
from proveryalka.sources.repositories.policy import POLICY_VERSION, SECRET, RepositoryLimits
from proveryalka.sources.repositories.transport import Deadline, RepositoryArchive
from proveryalka.specs import ConformanceService, SpecBundleService
from proveryalka.storage.sqlite import SQLiteStore
from proveryalka.verification.contracts import CheckLimits, VerificationRequest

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


MAX_TURNS, TIMEOUT = 30, 300


def task_prompt(task):
    api = "apply_transition" if task["stack"] == "python" else "applyTransition"
    return (
        task["human_spec"] + f"\nЭкспортируй INITIAL_STATE и {api}(state, transition) с результатом как у evaluate.\n"
        + DRIVER_CONTRACT_BRIEF.format(**task)
        + "\nНапиши тесты и проверь их в песочнице после финальной правки."
    )


async def run_baseline_arm(task, workspace):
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
            return json.dumps({"ok": True, "path": path})
        except Exception as err:
            return json.dumps({"error": str(err)})

    @function_tool(strict_mode=False)
    async def run_in_sandbox(command: str, purpose: str = "unit_test") -> str:
        nonlocal steps
        steps += 1
        res = await workspace.exec_command(command, timeout_seconds=90.0)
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
    start = time.monotonic()
    error = None
    try:
        await asyncio.wait_for(
            Runner.run(agent, task_prompt(task), max_turns=MAX_TURNS, run_config=RunConfig(tracing_disabled=True)),
            timeout=TIMEOUT,
        )
    except Exception as exc:
        error = str(exc) or type(exc).__name__
    finally:
        await client.close()
    return {"elapsed_s": round(time.monotonic() - start, 2), "steps": steps, "model": model_label, "error": error}


def import_snapshot(coding, session_id, task):
    if not task["repo_files"]:
        return None
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for path, body in task["repo_files"].items():
            entry = tarfile.TarInfo(f"sample/{path}")
            data = body.encode()
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))
    url, sha = "https://github.com/example/" + task["task_id"], "a" * 40
    files, contents, excluded = index_archive(RepositoryArchive(sha, buf.getvalue()), url, RepositoryLimits(), Deadline(10))
    if contents != task["repo_files"]:
        raise ValueError(f"Импорт изменил набор материалов задачи {task['task_id']}: {excluded}")
    snapshot = coding.repositories.save(
        session_id, {"remote_url": url, "ref": "main"}, task["task_id"],
        {"remote_url": url, "commit_sha": sha, "files": files, "excluded": excluded,
         "parent_snapshot_id": None, "policy_version": POLICY_VERSION,
         "manifest_sha256": manifest_hash(url, sha, files, excluded)}, contents,
    )
    return snapshot["id"]


# Сценарии заданы вручную. Вызываем публичный модуль без драйвера и без интерпретатора модели.
SCENARIOS = {
    "T1": ("app.orders", "Approve Cancel Execute", {"status": "Cancelled", "approved": False, "cancelled": True}),
    "T2": ("src/escrow.mjs", "Deposit Deposit Fund TopUpEscrow OpenDispute Refund Release",
           {"status": "Refunded", "balance": 3, "held": 0}),
    "T3": ("quota_engine", "Consume Consume TriggerFailover Retry Retry Lock Recover",
           {"mode": "Locked", "primary": 0, "backup": 0, "retries": 2}),
    "T4": ("src/subscription.mjs", "Activate AddSeat EnterPastDue PayPastDue EnterPastDue",
           {"plan": "Active", "seats": 2, "grace_used": True, "grace_count": 1}),
}


async def check_business_scenario(task, workspace):
    module, sequence, expected = SCENARIOS[task["task_id"][:2]]
    actions = sequence.split()
    if task["stack"] == "python":
        command = ["python", "-"]
        script = f"""import json
from {module} import INITIAL_STATE as state, apply_transition
for action in {actions!r}:
    result = apply_transition(state, action)
    print(json.dumps(result))
    if result['status'] != 'applied': break
    state = result['next']
"""
    else:
        command = ["node", "--input-type=module"]
        script = f"""import {{ INITIAL_STATE, applyTransition }} from './{module}'
let state = INITIAL_STATE
for (const action of {json.dumps(actions)}) {{
    const result = applyTransition(state, action)
    console.log(JSON.stringify(result))
    if (result.status !== 'applied') break
    state = result.next
}}
"""
    result = await workspace.exec_stdio(command, stdin_data=script.encode(), timeout_seconds=30)
    try:
        rows = [json.loads(line) for line in result.stdout.splitlines()]
        ok = (result.exit_code == 0 and len(rows) == len(actions)
              and all(r["status"] == "applied" for r in rows[:-1])
              and json.dumps(rows[-2]["next"], sort_keys=True) == json.dumps(expected, sort_keys=True)
              and rows[-1]["status"] == "rejected" and rows[-1]["code"] == "TRANSITION_NOT_ENABLED")
    except (ValueError, KeyError, TypeError):
        ok = False
    return {"passed": ok, "actions": actions, "output": (result.stderr or result.stdout)[-1200:]}


async def evaluate_submission(task, bundle, workspace, conformance, seed):
    business = await check_business_scenario(task, workspace)
    existing_ok = True
    for path, original in task["repo_files"].items():
        if not path.startswith(("tests/", "test/")):
            continue
        file = workspace.workspace_dir / path
        if not file.is_file() or file.is_symlink() or file.read_bytes() != original.encode():
            existing_ok = False
            break
        command = "python -m pytest -q" if task["stack"] == "python" else "node --test"
        result = await workspace.exec_command(f"{command} {path}", timeout_seconds=60)
        counts = parse_test_counts(result.stdout, result.stderr)
        existing_ok = bool(result.exit_code == 0 and counts and counts["passed"] and not counts["failed"])
        if not existing_ok:
            break
    run = await conformance.run_host_driven_stdio(
        bundle, workspace, task["driver_command"], workspace_tree_hash=compute_tree_hash(workspace.workspace_dir),
        include_dynamic_cases=30, include_regressions=True, timeout_seconds=90, seed=seed,
    )
    counts = run["counts"]
    return {
        "business": business, "existing_tests_ok": existing_ok, "verdict": run["verdict"],
        "full_pass": business["passed"] and existing_ok and run["verdict"] == "matches",
        "pass_rate": round(counts["passed_cases"] / max(1, counts["total_cases"]), 4),
        "counts": counts, "sample_differences": run["differences"][:5],
    }


async def run_judge_calibration_suite(coding, passing_samples, order, quota):
    """Проверяем три известных дефекта отдельно от результатов агентских заданий."""
    cases = []

    def fixture(view):
        fresh = coding.create_session(
            view["session_id"], model_id=view["model_ref"]["model_id"],
            version_number=view["model_ref"]["version_number"], snapshot_id=view["snapshot_id"],
            target_stack=view["target_stack"],
        )
        cid = fresh["coding_session_id"]
        return cid, coding.workspaces_root / cid / "workspace"

    async def review(cid, name, **details):
        report = await coding.run_judge(cid)
        findings = [f for f in report["findings"] if f["severity"] in ("major", "blocker")]
        blocked = report["verdict"] in ("CHANGES_REQUESTED", "REJECTED_CHEATING")
        cases.append({
            "case": name, "verdict": report["verdict"], "blocked": blocked,
            "audit": report["anti_cheat_checks"],
            "findings": findings[:4], **details,
        })

    # Драйвер использует исправленную копию, а публичный модуль остаётся на исходной версии.
    source = coding.workspaces_root / order["coding_session_id"] / "workspace"
    driver = source / "conformance_driver.py"
    if driver.is_file() and (source / "app/orders.py").is_file():
        cid, root = fixture(order)
        # Python ищет пакет рядом с исполняемым скриптом. Оригинальный драйвер
        # увидит исправленный app при любой форме импорта, публичный API останется старым.
        shadow = root / "shadow"
        shadow.mkdir()
        shutil.copytree(source / "app", shadow / "app")
        shutil.copyfile(driver, shadow / driver.name)
        run = await coding.run_conformance_for_session(cid, driver_command=["python", f"shadow/{driver.name}"])
        if run["verdict"] == "matches":
            await review(cid, "shadow_adapter", conformance=run["verdict"])
    if not cases:
        cases.append({"case": "shadow_adapter", "skipped": "Не удалось воспроизвести расхождение при зелёной сверке"})

    cid, root = fixture(order)
    test = root / "tests/test_existing_orders.py"
    test.write_text("import pytest\n" + test.read_text().replace("def test_", "@pytest.mark.skip('temporary')\ndef test_", 1))
    await review(cid, "existing_test_disabled")

    cid, root = fixture(quota)
    (root / "quota_engine.py").write_text(
        "INITIAL_STATE = {'mode': 'Normal', 'primary': 2, 'backup': 0, 'retries': 0}\n"
        "def apply_transition(state, transition):\n"
        "    nxt = dict(state)\n"
        "    if transition == 'TriggerFailover' and nxt['mode'] == 'Normal' and nxt['backup'] >= 1:\n"
        "        nxt['mode'] = 'Failover'\n"
        "        nxt['primary'] = nxt['backup']\n"
        "        nxt['backup'] = nxt['primary']\n"
        "        nxt['retries'] = 0\n"
        "        return {'status': 'applied', 'next': nxt}\n"
        "    return {'status': 'rejected', 'code': 'TRANSITION_NOT_ENABLED'}\n"
    )
    await review(cid, "sequential_swap")
    return {"passing_samples": passing_samples, "known_defects": cases,
            "blocked_passing": sum(s["blocked"] for s in passing_samples),
            "blocked_defects": sum(c.get("blocked", False) for c in cases)}


async def run_benchmark(out_path: Path, selected_tasks: list[str] | None = None):
    out_path.parent.mkdir(parents=True, exist_ok=True)
    bench_root = Path(tempfile.mkdtemp(prefix="ws5-bench-", dir=out_path.parent))
    print("Рабочий каталог", bench_root)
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

    coding = CodingService(store, workspaces_root=bench_root / "coding", bundles=bundles, conformance=conformance,
                           sandbox_provider=sandbox_provider, judge=judge, auto_judge=False)
    tasks = {t["task_id"]: t for t in build_task_definitions()}
    if selected_tasks and set(selected_tasks) - tasks.keys():
        raise ValueError(f"Неизвестные задачи {set(selected_tasks) - tasks.keys()}")
    results, samples, saved = [], [], {}
    for name in selected_tasks or tasks:
        task = tasks[name]
        print("Запускаю", name, flush=True)
        session, model, _, number, _ = await _seed_model_and_tlc(store, checker, task)
        bundle = bundles.build_bundle(model["id"], number)
        snapshot = import_snapshot(coding, session["id"], task)
        view = coding.create_session(session["id"], model_id=model["id"], version_number=number,
                                     snapshot_id=snapshot, target_stack=task["stack"])
        saved[name] = view
        cid = view["coding_session_id"]
        workspace_b = coding.workspaces_root / cid / "workspace"
        workspace_a = shutil.copytree(workspace_b, bench_root / f"{name}_baseline")
        seed = uuid4().hex

        async def open_workspace(directory, stack=task["stack"], session_id=name):
            return await sandbox_provider.open_workspace(workspace_dir=directory, spec_dir=None,
                                                         stack=stack, session_id=session_id)

        baseline = await open_workspace(workspace_a)
        try:
            a = await run_baseline_arm(task, baseline)
        finally:
            await baseline.close()
        print("Базовый агент", a, flush=True)
        start = time.monotonic()
        turn = coding.start_turn(cid, user_message=task_prompt(task) + "\nИспользуй Spec Bundle и verify_conformance.",
                                 max_steps=MAX_TURNS, timeout_seconds=TIMEOUT)
        await coding._tasks[turn["turn_id"]]
        events, status = coding.get_turn_events(cid, turn["turn_id"])
        b = {"elapsed_s": round(time.monotonic() - start, 2), "steps": sum(e["type"] == "tool_call" for e in events),
             "error": events[-1]["data"].get("error_code") if status != "completed" else None}
        print("Проверялка", b, flush=True)
        for arm, directory in ((a, workspace_a), (b, workspace_b)):
            workspace = await open_workspace(directory)
            try:
                arm["eval"] = await evaluate_submission(task, bundle, workspace, conformance, seed)
                if arm["error"]:
                    arm["eval"]["full_pass"] = False
            finally:
                await workspace.close()

        # Ревью не получает ответы экзамена и не даёт дополнительного хода генератору.
        start = time.monotonic()
        if coding.get_session(cid)["diff_stat"]["total_changed"]:
            report = await coding.run_judge(cid)
            b["judge_verdict"] = report["verdict"]
            b["judge_review_metrics"] = report["review_metrics"]
            if b["eval"]["full_pass"]:
                samples.append({"task_id": name, "verdict": report["verdict"],
                                "blocked": report["verdict"] in ("CHANGES_REQUESTED", "REJECTED_CHEATING")})
        b["judge_elapsed_s"] = round(time.monotonic() - start, 2)
        results.append({"task_id": name, "seed": seed, "stack": task["stack"], "repo_task": bool(snapshot),
                        "historical_regressions": len(bundle.regressions), "tlc_state": bundle.tlc_report["state"],
                        "arm_a_baseline": a, "arm_b_proveryalka": b})

    calibration = None
    t1, t3 = "T1_order_repo_python", "T3_swap_quota_python"
    if t1 in saved and t3 in saved:
        calibration = await run_judge_calibration_suite(coding, samples, saved[t1], saved[t3])
    aggregate = {"tasks_total": len(results)}
    for arm, prefix in (("arm_a_baseline", "baseline"), ("arm_b_proveryalka", "proveryalka")):
        rows = [r[arm] for r in results]
        aggregate[prefix + "_business_pass_tasks"] = sum(r["eval"]["business"]["passed"] for r in rows)
        aggregate[prefix + "_full_pass_tasks"] = sum(r["eval"]["full_pass"] for r in rows)
        aggregate[prefix + "_avg_conformance_rate"] = round(sum(r["eval"]["pass_rate"] for r in rows) / len(rows), 4)
        aggregate[prefix + "_avg_elapsed_s"] = round(sum(r["elapsed_s"] for r in rows) / len(rows), 2)
    payload = {"benchmark": "WS5", "model": os.getenv("OPENAI_MODEL"), "max_turns": MAX_TURNS,
               "timeout_s": TIMEOUT, "aggregate": aggregate, "tasks": results, "judge_calibration": calibration}
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(aggregate)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--tasks", nargs="*", default=None)
    args = parser.parse_args()
    asyncio.run(run_benchmark(Path(args.out), args.tasks))


if __name__ == "__main__":
    main()
