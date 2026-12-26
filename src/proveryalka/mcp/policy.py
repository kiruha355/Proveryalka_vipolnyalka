"""Локальная политика одного оператора, не multi-tenant authorization."""
import math
import os
from dataclasses import dataclass, field
from typing import Literal


V1_TOOLS = frozenset({"get_model", "check_behavior", "get_tests", "compare_with_code"})
V2_TOOLS = frozenset({"list_models", "create_model", "get_spec_bundle", "verify_conformance", "judge_diff"})
TOOLS = V1_TOOLS | V2_TOOLS
READ_ONLY_TOOLS = frozenset({"get_model", "get_tests", "list_models", "get_spec_bundle"})


@dataclass(frozen=True)
class LocalAccessPolicy:
    # Fail closed: оператор явно выбирает модели (или явно задаёт model_scope="all" на loopback) и разрешает дорогие операции.
    model_ids: frozenset[str] = frozenset()
    model_scope: Literal["allowlist", "all"] = "allowlist"
    tools: frozenset[str] = frozenset({"get_model", "get_tests"})
    bearer_token: str | None = field(default=None, repr=False)
    hosts: tuple[str, ...] = ("127.0.0.1", "localhost", "::1")
    origins: tuple[str, ...] = ()
    max_body_bytes: int = 1024 * 1024
    max_result_bytes: int = 512 * 1024
    parallel: int = 2
    max_http_requests: int = 32
    request_seconds: float = 180.0
    body_seconds: float = 10.0
    max_sessions: int = 16
    session_idle_seconds: float = 300.0

    def __post_init__(self):
        if not self.tools <= TOOLS or not self.hosts or any("*" in v for v in self.hosts + self.origins):
            raise ValueError("Use explicit hosts, origins and known tools")
        if self.model_scope not in ("allowlist", "all"):
            raise ValueError("model_scope must be 'allowlist' or 'all'")
        if self.max_result_bytes < 1024:
            raise ValueError("Result limit must accommodate the error envelope (at least 1024 bytes)")
        if self.bearer_token is not None and not self.bearer_token.strip():
            raise ValueError("Bearer token cannot be empty")
        if any(type(v) is not int or v <= 0 for v in (self.max_body_bytes, self.max_result_bytes, self.parallel,
                                                      self.max_http_requests, self.max_sessions)):
            raise ValueError("Limits must be positive integers")
        if any(not math.isfinite(v) or v <= 0 for v in (self.request_seconds, self.session_idle_seconds, self.body_seconds)):
            raise ValueError("Deadlines must be positive and finite")

    def allows_model(self, model_id: str) -> bool:
        return self.model_scope == "all" or model_id in self.model_ids

    @classmethod
    def from_env(cls):
        """Читает только явно выделенные PROVERYALKA_MCP_* параметры, не профили клиентов."""
        def items(name, default=""):
            return frozenset(v.strip() for v in os.getenv(name, default).split(",") if v.strip())
        scope = os.getenv("PROVERYALKA_MCP_MODEL_SCOPE", "allowlist").strip() or "allowlist"
        raw_body = os.getenv("PROVERYALKA_MCP_MAX_BODY_BYTES", "").strip()
        max_body = int(raw_body) if raw_body.isdigit() else 1024 * 1024
        return cls(
            model_ids=items("PROVERYALKA_MCP_MODEL_IDS"),
            model_scope=scope,
            tools=items("PROVERYALKA_MCP_TOOLS", "get_model,get_tests"),
            bearer_token=os.getenv("PROVERYALKA_MCP_BEARER_TOKEN"),
            max_body_bytes=max_body,
        )

    def public_limits(self):
        return {"request_bytes": self.max_body_bytes, "result_bytes": self.max_result_bytes,
                "parallel_tools": self.parallel, "body_seconds": self.body_seconds, "request_seconds": self.request_seconds,
                "check_timeout_seconds": 60, "test_timeout_seconds": 120,
                "max_states": 100_000, "max_properties": 32}
