"""Опциональный v2-адаптер OpenCodeRunner за единым протоколом CodingRunner (A1.3)."""
from __future__ import annotations

import asyncio
import os

from ..services import ServiceError
from .ledger import VerificationLedger
from .runner import CodingTurnRequest, CodingTurnResult, EventCallback
from .sandbox import WorkspaceSandbox


class OpenCodeRunner:
    """Каркас адаптера opencode serve (HTTP/SSE) для v2.

    Архитектурный контракт A1.3: внешний раннер исполняет правки, но финальная проверка
    конформанса (host-driven stdio-jsonl-v1) и независимый CodeJudge всегда запускаются
    нашим хостом, чтобы сохранить единую границу доверия.
    """

    name = "opencode-v2"

    def __init__(self, server_url: str | None = None):
        self.server_url = (server_url or os.getenv("PROVERYALKA_OPENCODE_SERVER_URL", "")).strip() or None

    async def run_turn(
        self,
        request: CodingTurnRequest,
        *,
        bundle,
        workspace: WorkspaceSandbox,
        conformance_service,
        ledger: VerificationLedger,
        emit: EventCallback,
        stop: asyncio.Event,
    ) -> CodingTurnResult:
        if os.getenv("PROVERYALKA_OPENCODE_RUNNER_ENABLED", "0") != "1" or not self.server_url:
            raise ServiceError(
                501,
                "RUNNER_NOT_ENABLED",
                "OpenCodeRunner (v2) не активирован. Используйте builtin-agents-v1 или задайте "
                "PROVERYALKA_OPENCODE_RUNNER_ENABLED=1 и PROVERYALKA_OPENCODE_SERVER_URL.",
            )
        raise ServiceError(
            501,
            "RUNNER_ADAPTER_STUB",
            "Адаптер opencode serve зарезервирован для v2; в текущей версии используйте builtin-agents-v1.",
        )
