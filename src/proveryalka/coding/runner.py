"""Протокол CodingRunner и фабрика BYK-моделей (Responses API + Chat Completions API)."""
from __future__ import annotations

import asyncio
import os
import ssl
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal, Protocol
from urllib.parse import urlsplit

from agents import ModelSettings, OpenAIChatCompletionsModel, OpenAIResponsesModel
from dotenv import load_dotenv
from openai import AsyncOpenAI, DefaultAsyncHttpx2Client
from openai.types.shared import Reasoning
from pydantic import Field, SecretStr, StrictInt, StrictStr

from ..contracts import Contract
from ..services import ServiceError
from .ledger import VerificationLedger
from .sandbox import WorkspaceSandbox


class BYKModelConfig(Contract):
    """Bring-Your-Own-Key конфигурация модели. api_key живёт только в памяти запроса и никогда не сохраняется."""
    provider: Literal["default_env", "openai_compatible"] = "default_env"
    api_mode: Literal["responses", "chat_completions"] = "responses"
    base_url: StrictStr | None = Field(default=None, max_length=500)
    model: StrictStr | None = Field(default=None, max_length=200)
    api_key: SecretStr | None = Field(default=None, max_length=4096)
    reasoning_effort: Literal["none", "low", "medium", "high", "xhigh", "max"] | None = None
    max_tokens: StrictInt | None = Field(default=None, ge=256, le=65536)


def _normalize_reasoning(base_url: str, model_name: str, effort: str | None) -> Reasoning | None:
    if not effort:
        return None
    host = urlsplit(base_url).hostname
    if host == "api-ai.mai.ru" and "deepseek-v4.1" in model_name.lower() and effort in ("medium", "minimal"):
        effort = "low"
    return Reasoning(effort=effort)


def build_byk_model(config: BYKModelConfig | None = None):
    """Создаёт (agents.Model, ModelSettings, AsyncOpenAI, label) без сохранения ключа на диск."""
    load_dotenv(Path(__file__).resolve().parents[3] / ".env")
    cfg = config or BYKModelConfig()

    if cfg.provider == "openai_compatible":
        base_url = (cfg.base_url or os.getenv("OPENAI_BASE_URL", "")).strip()
        api_key = cfg.api_key.get_secret_value().strip() if cfg.api_key else os.getenv("OPENAI_API_KEY", "").strip()
        model_name = (cfg.model or os.getenv("OPENAI_MODEL", "deepseek-v4.1-flash")).strip()
        api_mode = cfg.api_mode
        effort = cfg.reasoning_effort
    else:
        base_url = (cfg.base_url or os.getenv("OPENAI_BASE_URL", "")).strip()
        api_key = (cfg.api_key.get_secret_value().strip() if cfg.api_key else "") or os.getenv("OPENAI_API_KEY", "").strip()
        model_name = (cfg.model or os.getenv("OPENAI_MODEL", "deepseek-v4.1-flash")).strip()
        api_mode = cfg.api_mode or os.getenv("PROVERYALKA_CODING_API_MODE", "responses").strip() or "responses"
        effort = cfg.reasoning_effort or os.getenv("OPENAI_REASONING_EFFORT", "").strip() or None

    if not base_url or not api_key:
        raise ServiceError(
            503,
            "LLM_NOT_CONFIGURED",
            "Не заданы OPENAI_BASE_URL / OPENAI_API_KEY или BYK-настройки модели.",
        )

    ca_bundle = os.getenv("PROVERYALKA_CA_BUNDLE") or os.getenv("SSL_CERT_FILE")
    if ca_bundle and Path(ca_bundle).is_file():
        verify_ssl: bool | ssl.SSLContext = ssl.create_default_context(cafile=ca_bundle)
    else:
        verify_ssl = urlsplit(base_url).hostname != "api-ai.mai.ru"

    client = AsyncOpenAI(
        base_url=base_url,
        api_key=api_key,
        timeout=180.0,
        max_retries=1,
        http_client=DefaultAsyncHttpx2Client(verify=verify_ssl),
    )

    if api_mode == "chat_completions":
        model = OpenAIChatCompletionsModel(model=model_name, openai_client=client)
        settings = ModelSettings(max_tokens=cfg.max_tokens) if cfg.max_tokens is not None else ModelSettings()
    else:
        model = OpenAIResponsesModel(model=model_name, openai_client=client)
        r = _normalize_reasoning(base_url, model_name, effort)
        kwargs: dict[str, Any] = {}
        if r is not None:
            kwargs["reasoning"] = r
        if cfg.max_tokens is not None:
            kwargs["max_tokens"] = cfg.max_tokens
        settings = ModelSettings(**kwargs)

    return model, settings, client, f"{api_mode}:{model_name}"


@dataclass
class CodingEvent:
    event_type: str
    data: dict[str, Any]


@dataclass
class CodingTurnRequest:
    coding_session_id: str
    turn_id: str
    user_message: str
    prior_turns: list[dict[str, str]]
    target_stack: str
    has_repo_snapshot: bool
    llm_config: BYKModelConfig | None = None
    max_steps: int = 30
    timeout_seconds: float = 480.0


@dataclass
class CodingTurnResult:
    assistant_reply: str
    conformance_run: dict[str, Any] | None = None
    model_label: str = ""
    steps_used: int = 0
    extra: dict[str, Any] = field(default_factory=dict)


EventCallback = Callable[[CodingEvent], Awaitable[None]]


class CodingRunner(Protocol):
    name: str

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
    ) -> CodingTurnResult: ...
