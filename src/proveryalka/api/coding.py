"""HTTP + SSE роутер для кодинг-агента, чата корректировок, независимого Judge и PR Publisher v2."""
from __future__ import annotations

import asyncio
import json
from typing import Optional

from fastapi import APIRouter, Header, Query
from fastapi.responses import StreamingResponse
from pydantic import Field, SecretStr, StrictBool, StrictInt, StrictStr, field_validator

from ..coding.runner import BYKModelConfig
from ..coding.service import TERMINAL_TURN, CodingService
from ..contracts import Contract, ErrorResponse


class CodingSessionCreate(Contract):
    model_id: StrictStr = Field(min_length=1, max_length=128)
    version_number: StrictInt = Field(ge=1)
    snapshot_id: Optional[StrictStr] = Field(default=None, min_length=1, max_length=128)
    target_stack: Optional[StrictStr] = Field(default=None, max_length=120)
    runner_name: StrictStr = Field(default="builtin-agents-v1", max_length=64)
    remote_url: Optional[StrictStr] = Field(default=None, max_length=500)


class CodingTurnCreate(Contract):
    message: StrictStr = Field(min_length=1, max_length=20_000)
    llm_config: Optional[BYKModelConfig] = None
    max_steps: StrictInt = Field(default=30, ge=4, le=80)
    timeout_seconds: float = Field(default=480.0, gt=5.0, le=1800.0)


class CodingConformanceCreate(Contract):
    driver_command: list[StrictStr] = Field(min_length=1, max_length=16)
    include_dynamic_cases: StrictInt = Field(default=30, ge=0, le=100)
    timeout_seconds: float = Field(default=120.0, gt=5.0, le=300.0)


class CodingJudgeCreate(Contract):
    llm_config: Optional[BYKModelConfig] = None


class CodingPRPublishCreate(Contract):
    remote_url: StrictStr = Field(min_length=1, max_length=500)
    token: SecretStr = Field(min_length=10, max_length=4096)
    branch: StrictStr = Field(
        min_length=1,
        max_length=100,
        pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.-]*(/[A-Za-z0-9_][A-Za-z0-9_.-]*)*$",
    )
    base_branch: Optional[StrictStr] = Field(default=None, max_length=100)
    commit_message: Optional[StrictStr] = Field(default=None, max_length=4000)
    pr_title: Optional[StrictStr] = Field(default=None, max_length=256)
    create_pr: StrictBool = True
    draft: Optional[StrictBool] = None
    update_existing_branch: Optional[StrictBool] = None

    @field_validator("token")
    @classmethod
    def printable(cls, value):
        if any(ord(char) < 33 or ord(char) > 126 for char in value.get_secret_value()):
            raise ValueError("Token must be printable ASCII without whitespace")
        return value

    @field_validator("branch")
    @classmethod
    def git_name(cls, value):
        if ".." in value or any(part.endswith((".", ".lock")) for part in value.split("/")):
            raise ValueError("Branch name is not allowed by Git")
        return value


def create_coding_router(coding: CodingService) -> APIRouter:
    router = APIRouter(tags=["coding-agent"])
    errors = {code: {"model": ErrorResponse} for code in (403, 404, 409, 422, 429, 501, 502, 503, 504)}

    @router.get("/api/coding/sandbox-status", responses=errors)
    async def sandbox_status(stack: str = Query("python")):
        caps = await coding.sandbox_provider.probe(stack)
        return {"provider": coding.sandbox_provider.name, "capabilities": caps.to_dict(), "runners": sorted(coding.runners)}

    @router.post("/api/sessions/{session_id}/coding-sessions", status_code=201, responses=errors)
    def create_coding_session(session_id: str, body: CodingSessionCreate):
        return coding.create_session(
            session_id,
            model_id=body.model_id,
            version_number=body.version_number,
            snapshot_id=body.snapshot_id,
            target_stack=body.target_stack,
            runner_name=body.runner_name,
            remote_url=body.remote_url,
        )

    @router.get("/api/sessions/{session_id}/coding-sessions", responses=errors)
    def list_coding_sessions(session_id: str):
        return {"coding_sessions": coding.list_sessions(session_id)}

    @router.get("/api/coding-sessions/{coding_session_id}", responses=errors)
    def get_coding_session(coding_session_id: str):
        return coding.get_session(coding_session_id)

    @router.get("/api/coding-sessions/{coding_session_id}/diff", responses=errors)
    def get_coding_diff(coding_session_id: str):
        return coding.get_diff(coding_session_id)

    @router.get("/api/coding-sessions/{coding_session_id}/files/{path:path}", responses=errors)
    def get_coding_file(coding_session_id: str, path: str):
        return coding.read_workspace_file(coding_session_id, path)

    @router.post("/api/coding-sessions/{coding_session_id}/turns", status_code=202, responses=errors)
    async def start_coding_turn(coding_session_id: str, body: CodingTurnCreate):
        return coding.start_turn(
            coding_session_id,
            user_message=body.message,
            llm_config=body.llm_config,
            max_steps=body.max_steps,
            timeout_seconds=body.timeout_seconds,
        )

    @router.post("/api/coding-sessions/{coding_session_id}/turns/{turn_id}/cancel", status_code=202, responses=errors)
    def cancel_coding_turn(coding_session_id: str, turn_id: str):
        return coding.cancel_turn(coding_session_id, turn_id)

    @router.get("/api/coding-sessions/{coding_session_id}/turns/{turn_id}/events", responses=errors)
    async def stream_coding_turn_events(
        coding_session_id: str,
        turn_id: str,
        last_event_id: Optional[int] = Header(None, ge=0),
    ):
        cursor = last_event_id or 0
        # Проверяем существование хода до старта стрима.
        coding.get_turn_events(coding_session_id, turn_id, after=cursor)

        async def gen():
            nonlocal cursor
            while True:
                events, status = await asyncio.to_thread(coding.get_turn_events, coding_session_id, turn_id, cursor)
                for ev in events:
                    cursor = ev["id"]
                    payload = json.dumps(ev, ensure_ascii=False)
                    yield f"id: {ev['id']}\nevent: {ev['type']}\ndata: {payload}\n\n"
                if status in TERMINAL_TURN:
                    break
                await asyncio.sleep(0.15)

        return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})

    @router.post("/api/coding-sessions/{coding_session_id}/conformance", responses=errors)
    async def run_coding_conformance(coding_session_id: str, body: CodingConformanceCreate):
        return await coding.run_conformance_for_session(
            coding_session_id,
            driver_command=list(body.driver_command),
            include_dynamic_cases=body.include_dynamic_cases,
            timeout_seconds=body.timeout_seconds,
        )

    @router.post("/api/coding-sessions/{coding_session_id}/judge", responses=errors)
    async def run_coding_judge(coding_session_id: str, body: CodingJudgeCreate | None = None):
        return await coding.run_judge(coding_session_id, llm_config=body.llm_config if body else None)

    @router.post("/api/coding-sessions/{coding_session_id}/publish-pr", status_code=201, responses=errors)
    def publish_coding_pr(coding_session_id: str, body: CodingPRPublishCreate):
        return coding.publish_pr(
            coding_session_id,
            remote_url=body.remote_url,
            token=body.token.get_secret_value(),
            branch=body.branch,
            base_branch=body.base_branch,
            commit_message=body.commit_message,
            pr_title=body.pr_title,
            create_pr=body.create_pr,
            draft=body.draft,
            update_existing_branch=body.update_existing_branch,
        )

    @router.get("/api/judge-runs/{judge_run_id}", responses=errors)
    def get_judge_run(judge_run_id: str):
        return coding.judge.get_run(judge_run_id)

    router.coding = coding
    return router
