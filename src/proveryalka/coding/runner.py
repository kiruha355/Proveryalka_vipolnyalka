"""Протокол CodingRunner и фабрика BYK-моделей (Responses API + Chat Completions API)."""
from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal, Protocol

from agents import ModelSettings, OpenAIChatCompletionsModel, OpenAIResponsesModel
from dotenv import load_dotenv
from pydantic import Field, SecretStr, StrictInt, StrictStr

from ..agent.llm_config import model_reasoning, openai_client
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


def build_byk_model(config: BYKModelConfig | None = None):
    """Создаёт (agents.Model, ModelSettings, AsyncOpenAI, label) без сохранения ключа на диск."""
    load_dotenv(Path(__file__).resolve().parents[3] / ".env")
    cfg = config or BYKModelConfig()

    base_url = (cfg.base_url or os.getenv("OPENAI_BASE_URL", "")).strip()
    api_key = (cfg.api_key.get_secret_value() if cfg.api_key else os.getenv("OPENAI_API_KEY", "")).strip()
    model_name = (cfg.model or os.getenv("OPENAI_MODEL", "deepseek-v4.1-flash")).strip()
    api_mode, effort = cfg.api_mode, cfg.reasoning_effort
    if cfg.provider == "default_env":
        if "api_mode" not in cfg.model_fields_set:
            api_mode = os.getenv("PROVERYALKA_CODING_API_MODE", "").strip() or api_mode
        effort = effort or os.getenv("OPENAI_REASONING_EFFORT", "").strip()

    if not base_url or not api_key:
        raise ServiceError(
            503,
            "LLM_NOT_CONFIGURED",
            "Не заданы OPENAI_BASE_URL / OPENAI_API_KEY или BYK-настройки модели.",
        )

    client = openai_client(base_url, api_key)
    chat = api_mode == "chat_completions"
    model_class = OpenAIChatCompletionsModel if chat else OpenAIResponsesModel
    model = model_class(model=model_name, openai_client=client)
    settings = ModelSettings(
        max_tokens=cfg.max_tokens,
        reasoning=None if chat else model_reasoning(base_url, model_name, effort),
    )
    return model, settings, client, f"{api_mode}:{model_name}"


@dataclass
class CodingEvent:
    event_type: str
    data: dict[str, Any]


@dataclass
class CodingAttachment:
    """Decoded for one turn, including its repair. Only the label is saved in history."""
    filename: str
    content: str | bytes = field(repr=False)  # Extracted document text or canonical PNG.
    skipped: list[dict[str, str]] = field(default_factory=list)

    def summary(self):
        return {
            "filename": self.filename,
            "kind": "image" if isinstance(self.content, bytes) else "document",
            **({"skipped": self.skipped} if self.skipped else {}),
        }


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
    attachments: tuple[CodingAttachment, ...] = ()
    repository_findings: list[dict[str, Any]] = field(default_factory=list)
    feedback: str = ""
    python2_workspace: WorkspaceSandbox | None = None


@dataclass
class CodingTurnResult:
    assistant_reply: str
    conformance_run: dict[str, Any] | None = None
    model_label: str = ""
    steps_used: int = 0
    extra: dict[str, Any] = field(default_factory=dict)


EventCallback = Callable[[CodingEvent], Awaitable[None]]


async def run_until_stopped(operation, stop: asyncio.Event, timeout: float):
    """Wait for the coder or Judge and finish cancellation before releasing the workspace."""
    task = asyncio.create_task(operation)
    cancelled = asyncio.create_task(stop.wait())
    try:
        done, _ = await asyncio.wait(
            (task, cancelled), timeout=timeout, return_when=asyncio.FIRST_COMPLETED,
        )
        if stop.is_set():
            raise asyncio.CancelledError
        if task not in done:
            raise asyncio.TimeoutError
        return await task
    finally:
        cancelled.cancel()
        task.cancel()
        await asyncio.gather(task, cancelled, return_exceptions=True)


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
