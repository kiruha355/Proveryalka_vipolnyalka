from contextlib import asynccontextmanager
from http import HTTPStatus
from typing import Optional, Type

from fastapi import FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import iter_route_contexts
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field, StrictStr, create_model
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException

from ..config import Settings
from ..behavior import BehavioralModel
from ..verification import VerificationResult
from ..contracts import (
    AgentRunTracePage, CheckCreate, Contract, DialogueView, DocumentUpload, ErrorResponse, Event, ExplanationView,
    MessageCreate, Run, Session, SessionCreate, SessionDetail, SessionDocumentUpload, Source, TextSourceCreate,
)
from ..services import Backend, ServiceError
from ..storage.sqlite import SQLiteStore
from .backend import ApplicationBackend


def create_app(
    settings: Optional[Settings] = None,
    backend: Optional[Backend] = None,
    behavioral_model: Type[BaseModel] = BehavioralModel,
    verification_result: Type[BaseModel] = VerificationResult,
    checker=None,
    analyst=None,
    explainer=None,
    codegen_settings=None,
    codegen_sandbox=None,
    image_limits=None,
    image_provider=None,
    repository_limits=None,
    repository_host_policy=None,
    repository_credential_provider=None,
    mcp_policy=None,
    auth_settings=None,
    auth_delivery=None,
    codegen_planner=None,
    coding_sandbox_provider=None,
    coding_runners=None,
    judge_model_factory=None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    store = SQLiteStore(settings.database_path) if backend is None else None
    adapter = backend if backend is not None else ApplicationBackend(store, settings, checker, analyst, explainer)
    from ..sources.repositories import RepositoryService
    repositories = RepositoryService(
        store, limits=repository_limits, host_policy=repository_host_policy,
        credential_provider=repository_credential_provider,
    ) if store is not None else None

    @asynccontextmanager
    async def lifespan(app):
        if store is not None:
            store.initialize()
            repositories.initialize()
            await adapter.start()
            if getattr(app.state, "coding", None) is not None:
                await app.state.coding.start()
        try:
            yield
        finally:
            if store is not None:
                if getattr(app.state, "coding", None) is not None:
                    await app.state.coding.close()
                await adapter.close()

    app = FastAPI(title="Проверялка API", version="0.1.0", lifespan=lifespan)
    from ..auth.config import AuthSettings
    from ..auth.service import AuthService
    from ..auth.router import create_auth_router
    auth_settings = auth_settings or AuthSettings.from_env()
    if auth_settings.enabled and store is None:
        raise ValueError("User authentication requires the persistent application backend")
    app.state.auth = AuthService(store, auth_settings, auth_delivery) if auth_settings.enabled else None
    if app.state.auth is not None:
        from fastapi import Depends
        from ..auth.middleware import authorize_resource
        app.router.dependencies.append(Depends(authorize_resource))
        app.include_router(create_auth_router(app.state.auth))
        from ..auth.middleware import OwnershipMiddleware
        from ..auth.tokens import create_token_router
        app.include_router(create_token_router(app.state.auth))
        from ..auth.connections import ConnectionService, create_connections_router
        app.state.connections = ConnectionService(store)
        app.include_router(create_connections_router(app.state.connections))
        repositories.credential_provider = app.state.connections
        app.add_middleware(OwnershipMiddleware, auth=app.state.auth)
    app.state.settings = settings
    app.state.backend = adapter
    app.state.repositories = repositories
    if repositories is not None:
        from .repositories import create_repository_router
        from .reviews import create_reviews_router
        app.include_router(create_repository_router(repositories, adapter))
        app.include_router(create_reviews_router(store, repositories, adapter))
    Spec = behavioral_model
    Result = verification_result
    VersionCreate = create_model("VersionCreate", __base__=Contract, spec=(Spec, ...), parent_id=(Optional[str], None))
    Version = create_model(
        "ModelVersion", __base__=Contract, id=(str, ...), model_id=(str, ...),
        session_id=(str, ...), number=(int, ...), parent_id=(Optional[str], None),
        spec=(Spec, ...), spec_hash=(str, ...), approved=(bool, False),
    )
    ModelCreate = create_model("ModelCreate", __base__=Contract, name=(StrictStr, Field(min_length=1, max_length=200)))
    Model = create_model("Model", __base__=ModelCreate, id=(str, ...), session_id=(str, ...))
    from ..verification.contracts import CheckLimits
    CheckRequest = create_model("CheckRequest", __base__=CheckCreate, limits=(CheckLimits, Field(default_factory=CheckLimits)))
    Check = create_model(
        "CheckRun", __base__=Contract, run=(Run, ...),
        started_at=(str | None, None),
        results=(list[Result], ...),
        explanation=(ExplanationView, Field(default_factory=lambda: ExplanationView(state="not_requested"))),
    )
    errors = {code: {"model": ErrorResponse} for code in (404, 409, 422, 429, 503)}
    errors[422]["description"] = "Unprocessable Entity"
    document_errors = {**errors, **{code: {"model": ErrorResponse} for code in (411, 413, 415)}}

    @app.exception_handler(ServiceError)
    async def service_error(request, error):
        return JSONResponse(status_code=error.status, content={"error": {
            "code": error.code, "message": error.message, "details": [],
        }})

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, error):
        # Do not echo user input (which can contain secrets) in error details.
        details = [{"path": list(e["loc"]), "type": e["type"], "message": e["msg"]}
                   for e in error.errors()]
        return JSONResponse(status_code=422, content={"error": {
            "code": "INVALID_REQUEST", "message": "Request validation failed", "details": details,
        }})

    @app.exception_handler(HTTPException)
    async def http_error(request, error):
        return JSONResponse(status_code=error.status_code, headers=error.headers, content={"error": {
            "code": "HTTP_ERROR", "message": str(error.detail), "details": [],
        }})

    @app.get("/health", tags=["system"])
    def health():
        return {"status": "ok"}

    @app.get("/capabilities", include_in_schema=False)
    def capabilities():
        # Keep the same subset of OpenAPI that the client reads, including nested routers.
        paths = {}
        for route in iter_route_contexts(app.routes):
            if getattr(route, "include_in_schema", False) and route.path_format.startswith("/api/"):
                methods = paths.setdefault(route.path_format, {})
                methods.update({method.lower(): {} for method in route.methods})
        fields = {name: {} for name in MessageCreate.model_fields}
        return {"paths": paths, "components": {"schemas": {"MessageCreate": {"properties": fields}}}}

    @app.get("/ready", tags=["system"], responses=errors)
    async def ready():
        if store is None:
            raise ServiceError(503, "COMPONENT_UNAVAILABLE", "Readiness requires application backend")
        try:
            store.list_sessions(limit=1)
            await adapter.checker.engine()
        except Exception as error:
            raise ServiceError(503, "DEPENDENCY_UNAVAILABLE", "SQLite or Java/TLC is unavailable; run python -m proveryalka.runtime") from error
        from ..agent.llm_config import provider_configured, provider_name
        try:
            provider, configured = provider_name(), provider_configured()
        except ValueError:
            provider, configured = None, False
        return {"status":"ready", "checker":"TLC", "llm_provider":provider, "agent_configured":configured}

    @app.post("/api/sessions", response_model=Session, status_code=201, responses=errors)
    def create_session(body: SessionCreate, idempotency_key: str = Header(min_length=1, max_length=128)):
        return adapter.call("create_session", body=body.model_dump(), key=idempotency_key)

    @app.get("/api/sessions", response_model=list[Session], responses=errors)
    def list_sessions(limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
        return adapter.call("list_sessions", limit=limit, offset=offset)

    @app.get("/api/sessions/{session_id}", response_model=SessionDetail, responses=errors)
    def get_session(session_id: str):
        return adapter.call("get_session", session_id=session_id)

    @app.delete("/api/sessions/{session_id}", status_code=204, response_class=Response,
                responses={code: errors[code] for code in (404, 409, 422, 503)})
    def delete_session(session_id: str):
        adapter.call("delete_session", session_id=session_id)
        return Response(status_code=204)

    @app.post("/api/sessions/{session_id}/sources", response_model=Source, status_code=201, responses=errors)
    def create_source(session_id: str, body: TextSourceCreate,
                      idempotency_key: str = Header(min_length=1, max_length=128)):
        return adapter.call("create_source", session_id=session_id, body=body.model_dump(), key=idempotency_key)

    if repositories is not None:
        @app.get("/api/sessions/{session_id}/sources/{source_id}/provenance", responses=errors)
        def source_provenance(session_id: str, source_id: str, start: int = Query(ge=0), end: int = Query(gt=0)):
            source = store.get_source(session_id, source_id)
            if not 0 <= start < end <= len(source["text"]):
                raise ServiceError(422, "INVALID_REQUEST", "Границы цитаты недействительны")
            if repositories.repositories.has_context(session_id, source_id):
                return {"kind": "repository", **repositories.locate_reference(session_id, source_id, start, end)}
            return app.state.images.store.provenance(session_id, source_id)

    def document_body(**fields):
        properties = {"file": {"type": "string", "format": "binary", "description": "Документ Office или OpenDocument, PDF, RTF, HTML, письмо, текстовый файл или архив ZIP, TAR, GZ, BZ2, XZ"}, **fields}
        return {"requestBody": {"required": True, "content": {"multipart/form-data": {"schema": {
            "type": "object", "required": list(properties), "properties": properties,
        }}}}}

    async def read_document(request: Request, *, require_title: bool = False):
        from ..sources.documents import upload_charset

        # Размер проверяется до разбора multipart, чтобы большой файл не попадал во временное хранилище.
        length = request.headers.get("content-length", "")
        if not length.isdigit():
            raise ServiceError(411, "LENGTH_REQUIRED", "Content-Length is required for document upload")
        if int(length) > settings.max_document_bytes + 64 * 1024:
            raise ServiceError(413, "DOCUMENT_TOO_LARGE", f"Document exceeds {settings.max_document_bytes} bytes")
        form = await request.form(max_files=1, max_fields=1)
        try:
            upload = form.get("file")
            if not isinstance(upload, UploadFile):
                raise ServiceError(422, "INVALID_REQUEST", "Multipart field 'file' is required")
            data = await upload.read(settings.max_document_bytes + 1)
            filename = upload.filename
            charset = upload_charset(upload.content_type)
            title = form.get("title")
            if require_title and (not isinstance(title, str) or not 1 <= len(title) <= 200):
                raise ServiceError(422, "INVALID_REQUEST", "Multipart field 'title' must contain 1–200 characters")
        finally:
            await form.close()
        return filename, data, title, charset

    @app.post("/api/sessions/from-document", response_model=SessionDocumentUpload, status_code=201,
              responses=document_errors, openapi_extra=document_body(title={"type": "string", "minLength": 1, "maxLength": 200}))
    async def create_session_from_document(request: Request, idempotency_key: str = Header(min_length=1, max_length=128)):
        filename, data, title, charset = await read_document(request, require_title=True)
        return await run_in_threadpool(adapter.call, "create_session_from_document", title=title,
                                       filename=filename, data=data, charset=charset, key=idempotency_key)

    @app.post("/api/sessions/{session_id}/documents", response_model=DocumentUpload, status_code=201,
              responses=document_errors, openapi_extra=document_body())
    async def upload_document(session_id: str, request: Request,
                              idempotency_key: str = Header(min_length=1, max_length=128)):
        filename, data, _, charset = await read_document(request)
        return await run_in_threadpool(adapter.call, "create_document", session_id=session_id,
                                       filename=filename, data=data, charset=charset, key=idempotency_key)

    @app.post("/api/sessions/{session_id}/messages", response_model=Run, status_code=202, responses=errors)
    def send_message(session_id: str, body: MessageCreate,
                     idempotency_key: str = Header(min_length=1, max_length=128)):
        return adapter.call("send_message", session_id=session_id, body=body.model_dump(exclude_none=True), key=idempotency_key)

    @app.get("/api/sessions/{session_id}/dialogue", response_model=DialogueView, responses=errors)
    def get_dialogue(session_id: str):
        return adapter.call("get_dialogue", session_id=session_id)

    @app.get("/api/sessions/{session_id}/agent-runs", response_model=AgentRunTracePage, responses=errors)
    def get_agent_runs(session_id: str, before: Optional[int] = Query(None, ge=1), limit: int = Query(50, ge=1, le=100)):
        return adapter.call("agent_runs", session_id=session_id, before=before, limit=limit)

    @app.post("/api/sessions/{session_id}/pending/retry", response_model=Run, status_code=202, responses=errors)
    def retry_pending(session_id: str, idempotency_key: str = Header(min_length=1, max_length=128)):
        return adapter.call("retry_pending", session_id=session_id, key=idempotency_key)

    @app.post("/api/sessions/{session_id}/pending/discard", response_model=DialogueView, responses=errors)
    def discard_pending(session_id: str):
        return adapter.call("discard_pending", session_id=session_id)

    @app.get("/api/runs/{run_id}", response_model=Run, responses=errors)
    def get_run(run_id: str):
        return adapter.call("get_run", run_id=run_id)

    @app.post("/api/runs/{run_id}/cancel", response_model=Run, status_code=202, responses=errors)
    def cancel_run(run_id: str):
        return adapter.call("cancel_run", run_id=run_id)

    @app.get("/api/runs/{run_id}/events", responses={
        **errors, 200: {"content": {"text/event-stream": {}}, "description": "Replayable SSE stream"},
    }, response_class=Response)
    def events(run_id: str, last_event_id: Optional[int] = Header(None, ge=0)):
        return adapter.call("events", run_id=run_id, after=last_event_id or 0)

    @app.post("/api/sessions/{session_id}/models", response_model=Model, status_code=201, responses=errors)
    def create_model_record(session_id: str, body: ModelCreate,
                            idempotency_key: str = Header(min_length=1, max_length=128)):
        return adapter.call("create_model", session_id=session_id, body=body.model_dump(), key=idempotency_key)

    @app.get("/api/sessions/{session_id}/models", response_model=list[Model], responses=errors)
    def list_models(session_id: str):
        return adapter.call("list_models", session_id=session_id)

    @app.get("/api/models/{model_id}/versions", response_model=list[Version], responses=errors)
    def list_versions(model_id: str):
        return adapter.call("list_versions", model_id=model_id)

    @app.get("/api/models/{model_id}/versions/{number}", response_model=Version, responses=errors)
    def get_version(model_id: str, number: int):
        return adapter.call("get_version", model_id=model_id, number=number)

    @app.post("/api/models/{model_id}/versions", response_model=Version, status_code=201, responses=errors)
    def create_version(model_id: str, body: VersionCreate,
                       idempotency_key: str = Header(min_length=1, max_length=128)):
        return adapter.call("create_version", model_id=model_id, body=body.model_dump(), key=idempotency_key)

    @app.post("/api/models/{model_id}/versions/{number}/approve", response_model=Version, responses=errors)
    def approve_version(model_id: str, number: int):
        return adapter.call("approve_version", model_id=model_id, number=number)

    @app.get("/api/models/{model_id}/versions/{number}/checks", response_model=list[Run], responses=errors)
    def list_checks(model_id: str, number: int):
        return adapter.call("list_checks", model_id=model_id, number=number)

    @app.post("/api/models/{model_id}/versions/{number}/checks", response_model=Run, status_code=202, responses=errors)
    def create_check(model_id: str, number: int, body: CheckRequest,
                     idempotency_key: str = Header(min_length=1, max_length=128)):
        return adapter.call("create_check", model_id=model_id, number=number, body=body.model_dump(), key=idempotency_key)

    @app.get("/api/checks/{run_id}", response_model=Check, responses=errors)
    def get_check(run_id: str):
        return adapter.call("get_check", run_id=run_id)

    @app.get("/api/sessions/{session_id}/versions/{version_id}/checks", response_model=list[str], responses=errors)
    def version_checks(session_id: str, version_id: str):
        return adapter.call("version_checks", session_id=session_id, version_id=version_id)

    @app.post("/api/checks/{run_id}/explanation", response_model=Run, status_code=202, responses=errors)
    def create_explanation(run_id: str, idempotency_key: str = Header(min_length=1, max_length=128)):
        return adapter.call("create_explanation", check_run_id=run_id, key=idempotency_key)

    @app.get("/api/checks/{run_id}/artifacts", responses=errors)
    def list_artifacts(run_id: str):
        return adapter.call("list_artifacts", run_id=run_id)

    @app.get("/api/checks/{run_id}/artifacts/{name:path}", response_class=Response, responses=errors)
    def get_artifact(run_id: str, name: str):
        return adapter.call("get_artifact", run_id=run_id, name=name)

    original_openapi = app.openapi

    def openapi():
        schema = original_openapi()
        for operations in schema["paths"].values():
            for operation in operations.values():
                for code, description in (("413", "Request Entity Too Large"), ("422", "Unprocessable Entity")):
                    response = operation.get("responses", {}).get(code)
                    if response and response.get("description") == HTTPStatus(int(code)).phrase:
                        response["description"] = description
        schema["components"]["schemas"]["Event"] = Event.model_json_schema()
        schema["info"]["description"] = (
            "Analyst dialogue, versioned models, TLC checks and explanations of saved reports. "
            "BehavioralModel 1.0 and VerificationResult 1.0 use shared contracts. "
            "TLC runs only on an explicit check request; explanations never re-run TLC."
        )
        return schema

    app.openapi = openapi
    if store is not None:
        # Генерация кода и песочница тестов (#41, #48); у router собственный lifespan после старта backend.
        from .codegen import create_codegen_router
        from ..codegen.settings import CodegenSettings
        router = create_codegen_router(store, codegen_settings or CodegenSettings.from_env(), codegen_sandbox, codegen_planner)
        app.state.codegen = router.codegen
        app.include_router(router)
        from .specification import create_specification_router
        app.include_router(create_specification_router(store, app.state.codegen))
        from .specs import create_specs_router
        specs_router = create_specs_router(store)
        app.state.bundles = specs_router.bundles
        app.state.conformance = specs_router.conformance
        app.include_router(specs_router)
        from ..judge import CodeJudgeService
        from ..coding import CodingService
        from .coding import create_coding_router
        app.state.judge = CodeJudgeService(
            store, bundles=app.state.bundles, conformance=app.state.conformance, model_factory=judge_model_factory
        )
        coding_service = CodingService(
            store,
            workspaces_root=settings.artifacts_path / "coding_workspaces",
            bundles=app.state.bundles,
            conformance=app.state.conformance,
            sandbox_provider=coding_sandbox_provider,
            judge=app.state.judge,
            runners=coding_runners,
        )
        app.state.coding = coding_service
        app.include_router(create_coding_router(coding_service))
        from ..images import create_images_router
        images_router = create_images_router(store, image_limits, image_provider)
        app.state.images = images_router.images
        app.include_router(images_router)
        import os
        if mcp_policy is not None or os.getenv("PROVERYALKA_MCP_ENABLED") == "1":
            from ..mcp import LocalAccessPolicy
            from ..mcp.integration import install_mcp
            install_mcp(
                app, adapter, app.state.codegen, mcp_policy or LocalAccessPolicy.from_env(),
                bundles=app.state.bundles, conformance=app.state.conformance,
                judge=app.state.judge, coding=app.state.coding,
            )
    return app


app = create_app()
