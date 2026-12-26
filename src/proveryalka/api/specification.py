"""Спецификация TLA+ версии и сохранение её файлов в репозиторий пользователя."""
from threading import Event, Lock

from fastapi import APIRouter, Header
from pydantic import Field, SecretStr, ValidationError, field_validator

from ..auth.access import principal, require_owner
from ..behavior import BehavioralModel
from ..checker.export import export_specification
from ..checker.tla import UnsupportedConstruct
from ..codegen.project import project_name
from ..contracts import Contract, ErrorResponse
from ..services import ServiceError
from ..sources.repositories.publish import Publisher


class SpecificationFile(Contract):
    path: str
    content: str
    explanation: str


class Specification(Contract):
    name: str
    version_id: str
    spec_hash: str
    files: list[SpecificationFile]


class PublicationCreate(Contract):
    remote_url: str = Field(min_length=1, max_length=500)
    token: SecretStr = Field(min_length=10, max_length=4096)
    branch: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.-]*(/[A-Za-z0-9_][A-Za-z0-9_.-]*)*$")
    generation_id: str | None = Field(None, min_length=1, max_length=100)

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


class Publication(Contract):
    branch: str
    commit_sha: str
    branch_url: str
    review_url: str
    directory: str


def create_specification_router(store, codegen):
    router = APIRouter(prefix="/api/models/{model_id}/versions/{number}", tags=["specification"])
    errors = {code: {"model": ErrorResponse} for code in (403, 404, 409, 422, 429, 502, 503, 504)}

    def build(model_id, number):
        version = store.get_version(model_id, number)
        try:
            model = BehavioralModel.model_validate(version["spec"])
            files = export_specification(model, number)
        except (ValidationError, UnsupportedConstruct) as error:
            raise ServiceError(422, "UNSUPPORTED_MODEL", "Модель нельзя записать на TLA+.") from error
        return version, model, files

    @router.get("/specification", response_model=Specification, responses=errors)
    def specification(model_id: str, number: int):
        version, model, files = build(model_id, number)
        return {"name": project_name(model).removesuffix("-service"), "version_id": version["id"],
                "spec_hash": version["spec_hash"], "files": files}

    def write_branch(model_id, number, body):
        version, model, spec = build(model_id, number)
        directory = project_name(model).removesuffix("-service")
        files = [(f"{directory}/tla/{item['path']}", item["content"]) for item in spec]
        if body.generation_id:
            if principal.get() is not None:
                require_owner(store, "generation_id", body.generation_id)
            record, generated = codegen.repo.project(body.generation_id)
            if record["version_id"] != version["id"] or record["spec_hash"] != version["spec_hash"]:
                raise ServiceError(409, "GENERATION_VERSION_MISMATCH", "Код на Python создан для другой версии модели.")
            files += [(f"{directory}/python/{item.path}", item.content.decode("utf-8")) for item in generated]
        content = "спецификация TLA+ и сервис на Python" if body.generation_id else "спецификация TLA+"
        result = Publisher(body.remote_url, body.token.get_secret_value()).publish(
            files, body.branch, f"{' '.join(model.name.split())}, версия {number}: {content}")
        return {**result, "directory": directory}

    # В однопроцессном сервере дубли ждут результат без открытой транзакции SQLite.
    pending = {}
    guard = Lock()

    @router.post("/publications", response_model=Publication, status_code=201, responses=errors)
    def publish(model_id: str, number: int, body: PublicationCreate,
                idempotency_key: str | None = Header(None, min_length=1, max_length=128)):
        if idempotency_key is None:
            return write_branch(model_id, number, body)

        scope = f"publication:{model_id}"
        request = {"number": number, **body.model_dump(exclude={"token"})}
        action = (scope, idempotency_key)
        done = Event()
        with guard:
            running = pending.setdefault(action, done)
        if running is not done:
            running.wait()
        try:
            saved = store.idempotent_response(scope, idempotency_key, request)
            if saved is not None:
                return saved
            if running is not done:
                raise ServiceError(409, "PUBLICATION_UNCONFIRMED", "Запись не подтверждена. Проверьте ветку в репозитории.")
            result = write_branch(model_id, number, body)
            with store.transaction(write=True) as db:
                store._model(db, model_id)  # Чат могли удалить, пока хостинг создавал ветку.
                return store._idempotent(db, scope, idempotency_key, request, lambda: result)
        finally:
            if running is done:
                with guard:
                    pending.pop(action).set()

    return router
