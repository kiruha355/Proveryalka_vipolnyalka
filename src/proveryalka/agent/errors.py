import asyncio
import json
from dataclasses import replace
from uuid import uuid4

from agents import Agent, AgentOutputSchema, MaxTurnsExceeded, ModelSettings, RunConfig, Runner
from agents.exceptions import AgentsException
from openai import APIConnectionError, APIError, APIStatusError, APITimeoutError, RateLimitError

from .llm_config import reasoning


MAX_CONTEXT_CHARS = 400_000
MAX_RUN_SECONDS = 630.0


class AgentError(AgentsException):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def check_context(value, used_chars=0):
    content = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    if len(content) + used_chars > MAX_CONTEXT_CHARS:
        raise AgentError("CONTEXT_LIMIT", "Контекст слишком велик для одного запуска агента")
    return content


def fresh_request(text):
    """Делает запрос неповторяющимся: провайдер кеширует одинаковые запросы, и повтор вернул бы прежний ответ."""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return text
    return json.dumps({**data, "request_id": uuid4().hex}, ensure_ascii=False) if isinstance(data, dict) else text


class OutputSchema(AgentOutputSchema):
    """Структурированный ответ, в котором LLM могла оставить табуляцию или перенос строки без экранирования."""

    def validate_json(self, json_str):
        try:
            json_str = json.dumps(json.loads(json_str, strict=False), ensure_ascii=False)
        except ValueError:
            pass
        return super().validate_json(json_str)


async def run_agent(agent, input, **kwargs):
    check_context(input)
    input = fresh_request(input)
    if isinstance(agent, Agent):
        if isinstance(agent.output_type, type) and agent.output_type is not str:
            agent = agent.clone(output_type=OutputSchema(agent.output_type))
        if (effort := reasoning()) is not None:
            config = kwargs.get("run_config") or RunConfig()
            settings = (config.model_settings or ModelSettings()).resolve(ModelSettings(reasoning=effort))
            kwargs["run_config"] = replace(config, model_settings=settings)
    try:
        return await asyncio.wait_for(Runner.run(agent, input=input, **kwargs), timeout=MAX_RUN_SECONDS)
    except APITimeoutError as error:
        raise AgentError("PROVIDER_TIMEOUT", "Провайдер не ответил за отведённое время") from error
    except RateLimitError as error:
        raise AgentError("PROVIDER_RATE_LIMIT", "Провайдер ограничил запрос; проверьте лимит или доступную квоту") from error
    except APIConnectionError as error:
        raise AgentError("PROVIDER_UNAVAILABLE", "Не удалось подключиться к провайдеру") from error
    except APIStatusError as error:
        if error.status_code in (401, 403):
            raise AgentError("PROVIDER_AUTH", "Провайдер не принял ключ или не разрешил доступ") from error
        if error.status_code == 404:
            raise AgentError("PROVIDER_NOT_FOUND", "Модель или адрес API не найдены у провайдера") from error
        if error.status_code >= 500:
            raise AgentError("PROVIDER_UNAVAILABLE", f"Провайдер временно недоступен: код {error.status_code}") from error
        raise AgentError("PROVIDER_ERROR", f"Провайдер отклонил запрос с кодом {error.status_code}") from error
    except APIError as error:
        raise AgentError("PROVIDER_ERROR", "Провайдер вернул ошибку ответа") from error
    except MaxTurnsExceeded as error:
        raise AgentError("TURN_LIMIT", "Агент превысил лимит шагов") from error
    except (asyncio.TimeoutError, TimeoutError) as error:
        raise AgentError("RUN_TIMEOUT", "Запуск агента превысил допустимое время") from error
