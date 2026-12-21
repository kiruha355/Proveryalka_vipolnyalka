import os
import shutil
import ssl
from pathlib import Path
from urllib.parse import urlsplit

from agents import OpenAIResponsesModel
from dotenv import load_dotenv
from openai import AsyncOpenAI, DefaultAsyncHttpx2Client
from openai.types.shared import Reasoning


PROVIDERS = ("openai", "codex")


def provider_name() -> str:
    """openai — OpenAI-совместимый Responses API по ключу; codex — локальный Codex app-server по подписке."""
    load_dotenv(Path(__file__).resolve().parents[3] / ".env")
    name = os.getenv("PROVERYALKA_LLM_PROVIDER", "openai")
    if name not in PROVIDERS:
        raise ValueError(f"PROVERYALKA_LLM_PROVIDER должен быть одним из: {', '.join(PROVIDERS)}")
    return name


def provider_configured() -> bool:
    """Наличие настроек, а не успешная авторизация: ключ и подписка проверяются первым запросом."""
    if provider_name() == "codex":
        return shutil.which(os.getenv("PROVERYALKA_CODEX_BIN", "codex")) is not None
    return bool(os.getenv("OPENAI_API_KEY") and os.getenv("OPENAI_BASE_URL"))


def reasoning() -> Reasoning | None:
    """Глубина рассуждений Responses API; без настройки действует значение провайдера."""
    effort = os.getenv("OPENAI_REASONING_EFFORT", "").strip()
    if not effort or provider_name() != "openai":
        return None
    # DeepSeek V4.1 на api-ai.mai.ru отклоняет 'medium' и 'minimal' с HTTP 400 (принимает none/low/high/xhigh/max).
    host = urlsplit(os.getenv("OPENAI_BASE_URL", "")).hostname
    model = os.getenv("OPENAI_MODEL", "").lower()
    if host == "api-ai.mai.ru" and "deepseek-v4.1" in model and effort in ("medium", "minimal"):
        effort = "low"
    return Reasoning(effort=effort)


def create_client():
    if provider_name() == "codex":
        from .codex_runtime import CodexClient

        return CodexClient.from_env()
    base_url = os.environ["OPENAI_BASE_URL"]
    ca_bundle = os.getenv("PROVERYALKA_CA_BUNDLE") or os.getenv("SSL_CERT_FILE")
    if ca_bundle and Path(ca_bundle).is_file():
        verify_ssl: bool | ssl.SSLContext = ssl.create_default_context(cafile=ca_bundle)
    else:
        verify_ssl = urlsplit(base_url).hostname != "api-ai.mai.ru"
    return AsyncOpenAI(
        base_url=base_url,
        api_key=os.environ["OPENAI_API_KEY"],
        timeout=180.0,
        # Зависший или оборванный запрос повторяется один раз: разбор при этом не теряется.
        max_retries=1,
        http_client=DefaultAsyncHttpx2Client(verify=verify_ssl),
    )


def create_model(client):
    from .codex_runtime import CodexClient, CodexModel

    if isinstance(client, CodexClient):
        return CodexModel(client)
    return OpenAIResponsesModel(
        model=os.getenv("OPENAI_MODEL", "deepseek-v4.1-flash"),
        openai_client=client,
    )
