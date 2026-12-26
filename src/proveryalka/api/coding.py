"""HTTP + SSE роутер для кодинг-агента, чата корректировок, независимого Judge и PR Publisher v2."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import PurePath
from typing import Optional

from fastapi import APIRouter, Header, Query, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import Field, SecretStr, StrictBool, StrictInt, StrictStr, field_validator
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException

from ..coding.runner import BYKModelConfig, CodingAttachment
from ..coding.service import TERMINAL_TURN, CodingService
from ..contracts import Contract, ErrorResponse
from ..images.ingest import FORMATS, ingest_image
from ..services import ServiceError
from ..sources.documents import extract_document, upload_charset

MAX_ATTACHMENTS = 8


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
    expected_publication_revision: StrictStr | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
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
    def create_coding_session(session_id: str, body: CodingSessionCreate,
                              idempotency_key: str | None = Header(None, min_length=1, max_length=128)):
        return coding.create_session(
            session_id,
            key=idempotency_key,
            model_id=body.model_id,
            version_number=body.version_number,
            snapshot_id=body.snapshot_id,
            target_stack=body.target_stack,
            runner_name=body.runner_name,
            remote_url=body.remote_url,
        )

    @router.get("/api/sessions/{session_id}/coding-sessions", responses=errors)
    def list_coding_sessions(session_id: str, summary: bool = False):
        return {"coding_sessions": coding.list_sessions(session_id, summary=summary)}

    @router.get("/api/coding-sessions/{coding_session_id}", responses=errors)
    def get_coding_session(coding_session_id: str):
        return coding.get_session(coding_session_id)

    @router.get("/api/coding-sessions/{coding_session_id}/project.zip", response_class=Response, responses=errors)
    def download_project(coding_session_id: str, expected_tree: Optional[str] = None):
        return Response(coding.project_zip(coding_session_id, expected_tree=expected_tree), media_type="application/zip", headers={
            "Content-Disposition": 'attachment; filename="project.zip"', "Cache-Control": "no-store",
        })

    @router.get("/api/coding-sessions/{coding_session_id}/diff", responses=errors)
    def get_coding_diff(coding_session_id: str):
        return coding.get_diff(coding_session_id)

    @router.get("/api/coding-sessions/{coding_session_id}/files", responses=errors)
    def list_coding_files(coding_session_id: str):
        return coding.list_workspace_files(coding_session_id)

    @router.get("/api/coding-sessions/{coding_session_id}/files/{path:path}", responses=errors)
    def get_coding_file(coding_session_id: str, path: str):
        return coding.read_workspace_file(coding_session_id, path)

    @router.post("/api/coding-sessions/{coding_session_id}/turns", status_code=202, responses=errors)
    async def start_coding_turn(coding_session_id: str, body: CodingTurnCreate,
                                idempotency_key: str | None = Header(None, min_length=1, max_length=128)):
        return coding.start_turn(
            coding_session_id,
            key=idempotency_key,
            user_message=body.message,
            llm_config=body.llm_config,
            max_steps=body.max_steps,
            timeout_seconds=body.timeout_seconds,
        )

    @router.post("/api/coding-sessions/{coding_session_id}/turns-with-files", status_code=202,
        responses={**errors, **{c: {"model": ErrorResponse} for c in (411, 413, 415)}},
        openapi_extra={"requestBody": {"required": True, "content": {"multipart/form-data": {"schema": {
            "type": "object", "required": ["message", "files"], "additionalProperties": False,
            "properties": {
                "message": {"type": "string", "minLength": 1, "maxLength": 20000},
                "max_steps": {"type": "integer", "minimum": 4, "maximum": 80},
                "files": {"type": "array", "minItems": 1, "maxItems": MAX_ATTACHMENTS,
                          "items": {"type": "string", "format": "binary"}},
            },
        }}}}})
    async def start_with_files(coding_session_id: str, request: Request,
                               idempotency_key: str | None = Header(None, min_length=1, max_length=128)):
        # A regular /documents upload would also attach the file to the next requirements message.
        # Decode the entire selection before creating a turn. No files enter the project or chat.
        settings = request.app.state.settings
        limits = request.app.state.images.limits
        length = request.headers.get("content-length", "")
        if not length.isdigit():
            raise ServiceError(411, "LENGTH_REQUIRED", "Для загрузки нужен Content-Length.")
        if int(length) > settings.max_document_bytes + limits.max_bytes + 128 * 1024:
            raise ServiceError(413, "DOCUMENT_TOO_LARGE", "Общий размер вложений превышает лимит.")
        try:
            async with request.form(max_files=MAX_ATTACHMENTS, max_fields=2) as form:
                message, steps = form.get("message"), form.get("max_steps", "30")
                files = form.getlist("files")
                if (set(form) - {"message", "max_steps", "files"} or not files
                        or len(form.getlist("message")) != 1
                        or not isinstance(message, str) or not message.strip() or len(message) > 20_000
                        or not isinstance(steps, str) or not steps.isdecimal() or len(steps) > 2
                        or not 4 <= int(steps) <= 80 or not all(isinstance(f, UploadFile) for f in files)):
                    raise ServiceError(422, "INVALID_REQUEST", "Нужны текст задачи и вложения.")
                attachments, uploads = [], []
                chars, image_bytes = 0, 0
                for file in files:
                    if PurePath(file.filename or "").suffix.lower() in FORMATS:
                        if os.getenv("PROVERYALKA_OPENAI_VISION") != "1":
                            raise ServiceError(422, "PROVIDER_IMAGE_UNSUPPORTED", "Поддержка изображений не включена.")
                        meta, png = await asyncio.to_thread(
                            ingest_image, file.filename, await file.read(limits.max_bytes + 1), file.content_type, limits,
                        )
                        image_bytes += len(png)
                        if image_bytes > limits.max_canonical_bytes:
                            raise ServiceError(413, "IMAGE_TOO_LARGE", "Уменьшите суммарный размер изображений.")
                        attachments.append(CodingAttachment(meta["filename"], png))
                    else:
                        text, meta = await asyncio.to_thread(
                            extract_document, file.filename, await file.read(settings.max_document_bytes + 1),
                            settings.max_document_bytes, settings.max_input_chars, charset=upload_charset(file.content_type),
                        )
                        chars += len(text)
                        if chars > settings.max_input_chars:
                            raise ServiceError(422, "INPUT_LIMIT", "Уменьшите суммарный объём текста документов.")
                        attachments.append(CodingAttachment(meta["filename"], text, meta["skipped"]))
                    uploads.append((meta["sha256"], upload_charset(file.content_type)))
        except HTTPException as error:
            raise ServiceError(422, "INVALID_REQUEST", "Не удалось прочитать вложения.") from error
        return coding.start_turn(
            coding_session_id, user_message=message, max_steps=int(steps), attachments=tuple(attachments),
            key=idempotency_key, uploads=tuple(uploads),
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
            expected_publication_revision=body.expected_publication_revision,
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
