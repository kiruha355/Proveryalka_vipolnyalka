"""Explicit user/project-scoped MCP tokens (v1 model_ids + v2 session/owner_all scopes)."""
import hmac
import json
import secrets
from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import Field, model_validator

from ..contracts import Contract
from ..mcp.policy import READ_ONLY_TOOLS, TOOLS
from ..services import ServiceError
from .access import require_owner_in_transaction
from .router import COOKIE, require_read_session
from .service import csrf_token, digest

TOOL_PROFILES = {
    "read_only": sorted(READ_ONLY_TOOLS),
    "verify": sorted(READ_ONLY_TOOLS | {"check_behavior", "verify_conformance", "compare_with_code"}),
    "full": sorted(TOOLS),
}


class TokenCreate(Contract):
    scope: Literal["models", "session", "owner_all"] = "models"
    model_ids: list[str] = Field(default_factory=list, max_length=100)
    session_id: str | None = Field(default=None, min_length=1, max_length=128)
    tool_profile: Literal["read_only", "verify", "full"] | None = None
    tools: list[str] | None = Field(default=None, max_length=20)
    expires_in: int = Field(default=3600, ge=60, le=2592000)

    @model_validator(mode="after")
    def validate_scope(self):
        if self.scope == "models" and not self.model_ids:
            raise ValueError("model_ids is required when scope='models'")
        if self.scope != "models" and self.model_ids:
            raise ValueError("model_ids requires scope='models'")
        if self.scope == "session" and not self.session_id:
            raise ValueError("session_id is required when scope='session'")
        if self.scope != "session" and self.session_id is not None:
            raise ValueError("session_id requires scope='session'")
        if self.tools is not None:
            if self.tool_profile is not None:
                raise ValueError("Choose either tools or tool_profile")
            unknown = set(self.tools) - TOOLS
            if unknown:
                raise ValueError(f"Unknown MCP tools: {', '.join(sorted(unknown))}")
        return self


def create_token_router(auth):
    router = APIRouter(prefix="/api/auth/mcp-tokens", tags=["authentication"])

    def user(request, *, check_csrf: bool = True):
        token = request.cookies.get(COOKIE, "")
        result = auth.authenticate(token)
        if result["kind"] != "cookie":
            raise ServiceError(401, "AUTH_REQUIRED", "Browser session required")
        if not check_csrf:
            require_read_session(request, token)
        elif (
            request.headers.get("origin") != auth.settings.origin
            or not hmac.compare_digest(request.headers.get("x-csrf-token", ""), csrf_token(token))
        ):
            raise ServiceError(403, "CSRF_INVALID", "Invalid Origin or CSRF token")
        return result

    @router.get("")
    def list_tokens(request: Request):
        owner = user(request, check_csrf=False)
        now_ts = auth.clock()
        with auth.store.transaction() as c:
            rows = c.execute(
                "SELECT s.token_hash, s.expires, s.created AS created_at, p.scope_kind, p.session_id, p.tools_json "
                "FROM user_sessions s LEFT JOIN mcp_token_policies p ON p.token_hash=s.token_hash "
                "WHERE s.user_id=? AND s.kind='mcp' AND s.expires>? ORDER BY s.created DESC",
                (owner["id"], now_ts),
            ).fetchall()
            items = []
            for row in rows:
                grants = [
                    r[0] for r in c.execute(
                        "SELECT model_id FROM mcp_grants WHERE token_hash=? ORDER BY model_id", (row["token_hash"],)
                    ).fetchall()
                ]
                items.append({
                    "token_id": row["token_hash"],
                    "scope": row["scope_kind"] or "models",
                    "session_id": row["session_id"] if row["scope_kind"] == "session" else None,
                    "model_ids": grants,
                    "tools": json.loads(row["tools_json"]) if row["tools_json"] else None,
                    "expires_at": row["expires"],
                    "created_at": row["created_at"],
                })
        return JSONResponse({"tokens": items}, headers={"Cache-Control": "no-store"})

    @router.post("", status_code=201)
    def create(body: TokenCreate, request: Request):
        owner = user(request)
        model_ids = sorted(set(body.model_ids))
        selected_tools = body.tools if body.tools is not None else (
            TOOL_PROFILES[body.tool_profile] if body.tool_profile is not None else None
        )
        token = secrets.token_urlsafe(32)
        hashed = digest(token)
        with auth.store.transaction(write=True) as c:
            # A concurrent chat deletion must precede the checks or revoke the new token.
            if body.scope == "session":
                require_owner_in_transaction(c, "session_id", body.session_id, owner)
            for model in model_ids:
                require_owner_in_transaction(c, "model_id", model, owner)
            created = auth.clock()
            expires = created + body.expires_in
            c.execute("INSERT INTO user_sessions VALUES (?,?,?,?,?)", (hashed, owner["id"], expires, created, "mcp"))
            if model_ids:
                c.executemany("INSERT INTO mcp_grants VALUES (?,?)", [(hashed, m) for m in model_ids])
            c.execute(
                "INSERT INTO mcp_token_policies(token_hash, scope_kind, session_id, tools_json) VALUES (?,?,?,?)",
                (hashed, body.scope, body.session_id, json.dumps(selected_tools) if selected_tools is not None else None),
            )
        return JSONResponse(
            {
                "token": token,
                "token_id": hashed,
                "expires_at": expires,
                "scope": body.scope,
                "session_id": body.session_id,
                "model_ids": model_ids,
                "tools": selected_tools,
            },
            status_code=201,
            headers={"Cache-Control": "no-store"},
        )

    @router.delete("/{token_id}", status_code=204)
    def revoke(token_id: str, request: Request):
        owner = user(request)
        with auth.store.transaction(write=True) as c:
            c.execute("DELETE FROM user_sessions WHERE token_hash=? AND user_id=? AND kind='mcp'", (token_id, owner["id"]))

    return router
