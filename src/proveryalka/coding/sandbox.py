"""Docker-профили для изолированных проверок. Во время выполнения сеть отключена."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
import time
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable, Protocol
from uuid import uuid4

from ..codegen.sandbox import OWNER_LABEL, SandboxUnavailable, read_capped, run_tool
from ..processes import process_options, terminate

CODING_LABEL = "proveryalka.coding.sandbox"
STDIO_RESPONSE_LIMIT = 8 * 1024 * 1024
logger = logging.getLogger(__name__)


def _workspace_user() -> str:
    # Native Linux bind mounts keep the host's numeric ownership and permissions.
    # The agent and the service both need to edit files in the same private directory.
    if sys.platform == "linux" and os.geteuid() != 0:
        return f"{os.geteuid()}:{os.getegid() or 10001}"
    return "10001:10001"


@dataclass(frozen=True)
class StackProfile:
    stack: str
    memory_mb: int = 1536
    cpus: float = 1.5
    pids_limit: int = 256
    tmpfs_mb: int = 256

    @property
    def default_image(self) -> str:
        return f"proveryalka-coding-{self.stack}:latest" if self.stack != "generic" else ""

    def image(self) -> str:
        return os.getenv(f"PROVERYALKA_SANDBOX_IMAGE_{self.stack.upper()}", "").strip() or self.default_image


STACK_PROFILES = {
    "python": StackProfile("python"),
    "python2": StackProfile("python2"),
    "node": StackProfile("node", memory_mb=2048),
    "go": StackProfile("go", memory_mb=2048, cpus=2, pids_limit=384, tmpfs_mb=512),
    "java": StackProfile("java", memory_mb=3072, cpus=2, pids_limit=512, tmpfs_mb=512),
    "rust": StackProfile("rust", memory_mb=3072, cpus=2, pids_limit=512, tmpfs_mb=512),
    "generic": StackProfile("generic"),
}

FALLBACK_OFFICIAL_IMAGES: dict[str, tuple[str, ...]] = {
    "python": ("python:3.12-slim", "python:3.13-slim", "python:3.14-slim"),
    "python2": ("python:2.7.18-slim-buster",),
    "node": ("node:22-slim", "node:20-slim", "node:20-alpine"),
    "go": ("golang:1.23-alpine", "golang:1.22-alpine"),
    "java": ("eclipse-temurin:21-jdk-alpine", "maven:3.9-eclipse-temurin-21-alpine"),
    "rust": ("rust:1.83-slim", "rust:1.82-slim"),
}


def detect_stack(files: Iterable[str], hint: str | None = None) -> str:
    """Определяет стек по явному hint пользователя или файлам репозитория."""
    if hint and hint.strip():
        for stack, names in (
            ("python", "python|py|fastapi|django|flask|pytest"),
            ("node", "typescript|javascript|node|react|next|express|nestjs|ts|js"),
            ("go", "go|golang|gin|fiber|echo"),
            ("java", "java|kotlin|spring|maven|gradle"),
            ("rust", "rust|cargo|axum|actix"),
        ):
            if re.search(rf"\b(?:{names})\b", hint, re.I):
                return stack
        return "generic"

    names = [p.lower() for p in files]
    basenames = {p.rsplit("/", 1)[-1] for p in names}
    if "cargo.toml" in basenames or any(p.endswith(".rs") for p in names):
        return "rust"
    if "go.mod" in basenames or any(p.endswith(".go") for p in names):
        return "go"
    if "pom.xml" in basenames or "build.gradle" in basenames or "build.gradle.kts" in basenames or any(p.endswith((".java", ".kt")) for p in names):
        return "java"
    if "package.json" in basenames or any(p.endswith((".ts", ".tsx", ".mjs", ".js", ".cjs", ".mts", ".cts", ".jsx")) for p in names):
        return "node"
    if any(f in basenames for f in ("pyproject.toml", "requirements.txt", "setup.py")) or any(p.endswith(".py") for p in names):
        return "python"
    return "generic" if basenames else "python"


@dataclass(frozen=True)
class SandboxCapabilities:
    backend: str
    available: bool
    tier: str
    stack: str
    image: str | None
    network_mode: str
    bootstrap_allowed: bool
    reason: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool = False
    oom_killed: bool = False
    sandbox_unavailable: bool = False


class WorkspaceSandbox(Protocol):
    capabilities: SandboxCapabilities
    workspace_dir: Path
    spec_dir: Path | None

    async def exec_command(self, command: str | list[str], *, timeout_seconds: float = 120.0) -> ExecResult: ...

    async def exec_stdio(self, command: list[str], *, stdin_data: bytes, timeout_seconds: float = 120.0) -> ExecResult: ...

    async def close(self) -> None: ...


class SandboxProvider(Protocol):
    name: str

    async def probe(self, stack: str) -> SandboxCapabilities: ...

    async def open_workspace(
        self,
        *,
        workspace_dir: Path,
        spec_dir: Path | None,
        stack: str,
        session_id: str,
    ) -> WorkspaceSandbox: ...


class UnavailableWorkspaceSandbox:
    """Tier 4 fallback: редактирование/diff и host TLC работают, но недоверенный код на хосте НИКОГДА не запускается."""

    def __init__(self, workspace_dir: Path, spec_dir: Path | None, capabilities: SandboxCapabilities):
        self.workspace_dir = Path(workspace_dir)
        self.spec_dir = Path(spec_dir) if spec_dir else None
        self.capabilities = capabilities

    async def exec_command(self, command: str | list[str], *, timeout_seconds: float = 120.0) -> ExecResult:
        return ExecResult(
            exit_code=125,
            stdout="",
            stderr=f"SANDBOX_UNAVAILABLE: {self.capabilities.reason or 'No sandbox engine available; host execution is forbidden.'}",
            duration_ms=0,
            sandbox_unavailable=True,
        )

    async def exec_stdio(self, command: list[str], *, stdin_data: bytes, timeout_seconds: float = 120.0) -> ExecResult:
        return await self.exec_command(command, timeout_seconds=timeout_seconds)

    async def close(self) -> None:
        return None


async def _finish_docker(operation):
    """Дождаться ограниченной по времени операции даже при повторной отмене."""
    task = asyncio.create_task(operation)
    cancelled = None
    try:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError as error:
                cancelled = error
        return task.result()
    finally:
        if cancelled is not None:
            raise cancelled


class LocalDockerWorkspace:
    """Долгоживущий на время сессии Docker-контейнер (--network=none, --read-only, /workspace:rw, /spec:ro)."""

    def __init__(
        self,
        *,
        docker_bin: str,
        owner_id: str,
        profile: StackProfile,
        image: str,
        workspace_dir: Path,
        spec_dir: Path | None,
        session_id: str,
        output_limit: int = 512 * 1024,
    ):
        self.docker = docker_bin
        self.owner_id = owner_id
        self.profile = profile
        self.image = image
        self.workspace_dir = Path(workspace_dir)
        self.spec_dir = Path(spec_dir) if spec_dir else None
        self.session_id = session_id
        self.output_limit = output_limit
        self.container_name = ""
        self._container_id: str | None = None
        self._command_lock = asyncio.Lock()
        self._stop_pending = False
        self.capabilities = SandboxCapabilities(
            backend="docker",
            available=True,
            tier="Tier 1",
            stack=profile.stack,
            image=image,
            network_mode="none",
            bootstrap_allowed=False,
        )

    async def _ensure_started(self) -> None:
        if self._stop_pending and not await self._remove_container():
            raise SandboxUnavailable("Previous coding sandbox cleanup is incomplete")
        if not self._container_id:
            self.container_name = f"pv-coding-{self.session_id[:16]}-{uuid4().hex[:12]}"
            cmd = [
                self.docker, "run", "-d", "--name", self.container_name,
                "--label", f"{CODING_LABEL}={self.session_id}",
                "--label", f"{OWNER_LABEL}={self.owner_id}",
                "--network", "none",
                "--read-only",
                "--user", _workspace_user(),
                "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges:true",
                "--memory", f"{self.profile.memory_mb}m",
                "--memory-swap", f"{self.profile.memory_mb}m",
                "--cpus", f"{self.profile.cpus:g}",
                "--pids-limit", str(self.profile.pids_limit),
                "--ulimit", "nofile=2048:2048",
                "--ulimit", "core=0",
                # go test и go run исполняют временные бинарники из GOTMPDIR.
                *(["--tmpfs", "/go-tmp:rw,exec,nosuid,nodev,size=512m,mode=1777",
                   "--env", "GOTMPDIR=/go-tmp"] if self.profile.stack == "go" else []),
                "--tmpfs", f"/tmp:rw,nosuid,nodev,size={self.profile.tmpfs_mb}m,mode=1777",
                "--tmpfs", "/cache:rw,nosuid,nodev,size=512m,mode=1777",
                "--env", "HOME=/tmp",
                "--env", "PYTHONDONTWRITEBYTECODE=1",
                "--env", "XDG_CACHE_HOME=/cache",
                "--env", "GOCACHE=/cache/go-build",
                "--env", "GOMODCACHE=/cache/go-mod",
                "--env", "PIP_CACHE_DIR=/cache/pip",
                "--env", "NPM_CONFIG_CACHE=/cache/npm",
                "--env", "CARGO_HOME=/cache/cargo",
                "--mount", f"type=bind,source={self.workspace_dir.resolve()},target=/workspace",
                *(["--mount", f"type=bind,source={self.spec_dir.resolve()},target=/spec,readonly"] if self.spec_dir else []),
                "--workdir", "/workspace",
                "--entrypoint", "",
                "--init",
                "--stop-timeout", "1",
                self.image,
                "sh", "-c", "trap 'exit 0' TERM INT; while true; do sleep 3600; done",
            ]
            try:
                code, out, err = await _finish_docker(run_tool(cmd, timeout=30.0))
                if code or not re.fullmatch(r"[a-f0-9]{64}", out.strip()):
                    raise SandboxUnavailable(f"Failed to start coding sandbox: {err.strip()[:300] or 'missing container ID'}")
            except (asyncio.CancelledError, OSError, asyncio.TimeoutError, SandboxUnavailable):
                # Docker мог создать контейнер, даже если CLI не вернул его ID.
                self._stop_pending = True
                await self._remove_container()
                raise
            self._container_id = out.strip()

    async def _owned_id(self) -> str | None:
        target = f"id={self._container_id}" if self._container_id else f"name=^/{re.escape(self.container_name)}$"
        code, out, err = await run_tool([
            self.docker, "ps", "-aq", "--no-trunc", "--filter", target,
            "--filter", f"label={OWNER_LABEL}={self.owner_id}",
            "--filter", f"label={CODING_LABEL}={self.session_id}",
        ], timeout=3.0)
        if code or (out.strip() and not re.fullmatch(r"[a-f0-9]{64}", out.strip())):
            raise SandboxUnavailable(f"Unable to identify coding sandbox: {err.strip()[:300]}")
        return out.strip() or None

    async def _stop_owned(self) -> bool:
        for attempt in (1, 2):
            if attempt == 2:
                await asyncio.sleep(.1)
            try:
                container_id = await self._owned_id()
                if not container_id and attempt == 1:
                    # После обрыва docker run контейнер может ещё не попасть в список.
                    continue
                if container_id:
                    # Имена могут использоваться повторно. Удаляем по проверенному ID.
                    self._container_id = container_id
                    if attempt == 2:
                        # Даже при недоступном rm команда не должна продолжать писать в проект.
                        with suppress(OSError, SandboxUnavailable, asyncio.TimeoutError):
                            await run_tool([self.docker, "kill", container_id], timeout=3.0)
                    code, _, err = await run_tool([self.docker, "rm", "-f", container_id], timeout=5.0)
                    if code or await self._owned_id():
                        raise SandboxUnavailable(err.strip()[:300] or "Container still present after docker rm")
                self._container_id = None
                self._stop_pending = False
                return True
            except (OSError, SandboxUnavailable, asyncio.TimeoutError) as error:
                logger.warning("Cannot remove coding sandbox %s (attempt %d/2): %s",
                               self.container_name, attempt, str(error) or type(error).__name__)
        return False

    async def _remove_container(self) -> bool:
        if not self._container_id and not self._stop_pending:
            return True
        self._stop_pending = True
        return await _finish_docker(self._stop_owned())

    async def _exec(self, argv: list[str], *, stdin_data: bytes | None, timeout_seconds: float) -> ExecResult:
        # Один контейнер обслуживает несколько вызовов. Следующий ждёт и окончания
        # предыдущей команды, и остановки её процессов при отмене или тайм-ауте.
        async with self._command_lock:
            started = time.monotonic()
            try:
                await self._ensure_started()
                try:
                    return await asyncio.wait_for(self._run(argv, stdin_data, started), timeout_seconds)
                except asyncio.CancelledError:
                    await self._remove_container()
                    raise
                except asyncio.TimeoutError:
                    # Остановка docker exec не останавливает команду внутри Docker.
                    if not await self._remove_container():
                        raise SandboxUnavailable("Could not confirm coding sandbox removal after timeout")
                    return ExecResult(
                        exit_code=124, stdout="", stderr=f"Command timed out after {timeout_seconds:g}s inside sandbox.",
                        duration_ms=int((time.monotonic() - started) * 1000), timed_out=True,
                    )
            except (OSError, SandboxUnavailable, asyncio.TimeoutError) as err:
                return ExecResult(
                    exit_code=125, stdout="", stderr=f"SANDBOX_UNAVAILABLE: {str(err) or type(err).__name__}",
                    duration_ms=int((time.monotonic() - started) * 1000), sandbox_unavailable=True,
                )

    async def _run(self, argv: list[str], stdin_data: bytes | None, started: float) -> ExecResult:
        docker_cmd = [self.docker, "exec", *(["-i"] if stdin_data is not None else []), self._container_id, *argv]
        proc = await asyncio.create_subprocess_exec(
            *docker_cmd,
            stdin=asyncio.subprocess.PIPE if stdin_data is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **process_options(),
        )
        # A complete NDJSON response can be much larger than an interactive log.
        limit = STDIO_RESPONSE_LIMIT if stdin_data is not None else self.output_limit
        out_task = asyncio.create_task(read_capped(proc.stdout, limit))
        err_task = asyncio.create_task(read_capped(proc.stderr, self.output_limit))

        async def finish_client():
            await terminate(proc)
            return await asyncio.gather(out_task, err_task)

        try:
            if stdin_data is not None and proc.stdin is not None:
                try:
                    proc.stdin.write(stdin_data)
                    await proc.stdin.drain()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    proc.stdin.close()
            rc = await proc.wait()
        finally:
            (out, truncated), (err, _) = await _finish_docker(finish_client())
        if truncated and stdin_data is not None:
            return ExecResult(
                exit_code=125, stdout="", stderr=f"Ответ драйвера превышает лимит stdout в {limit} байт.",
                duration_ms=int((time.monotonic() - started) * 1000),
            )
        return ExecResult(
            exit_code=rc, stdout=out.decode("utf-8", "replace"), stderr=err.decode("utf-8", "replace"),
            duration_ms=int((time.monotonic() - started) * 1000),
        )

    async def exec_command(self, command: str | list[str], *, timeout_seconds: float = 120.0) -> ExecResult:
        argv = ["sh", "-c", command] if isinstance(command, str) else list(command)
        return await self._exec(argv, stdin_data=None, timeout_seconds=timeout_seconds)

    async def exec_stdio(self, command: list[str], *, stdin_data: bytes, timeout_seconds: float = 120.0) -> ExecResult:
        return await self._exec(list(command), stdin_data=stdin_data, timeout_seconds=timeout_seconds)

    async def close(self) -> None:
        async with self._command_lock:
            await self._remove_container()


class LocalDockerSandboxProvider:
    """Профильный локальный Docker-провайдер с ленивым выбором slim-образа по стеку."""

    name = "docker"

    def __init__(self, *, docker_bin: str | None = None):
        self.docker = docker_bin or os.getenv("PROVERYALKA_DOCKER_BIN", "docker")
        self.owner_id = uuid4().hex

    async def _resolve_image(self, profile: StackProfile) -> str | None:
        if not profile.image():
            return None
        candidates = [profile.image()]
        if profile.stack == "python":
            try:
                from ..codegen.settings import CodegenSettings
                codegen_img = CodegenSettings.from_env().image
                if codegen_img and codegen_img not in candidates:
                    candidates.append(codegen_img)
            except Exception:
                pass
        for img in FALLBACK_OFFICIAL_IMAGES.get(profile.stack, ()):
            if img not in candidates:
                candidates.append(img)
        for img in candidates:
            code, out, _ = await run_tool([self.docker, "image", "inspect", "--format", "{{.Id}}", img], timeout=10.0)
            if code == 0 and out.strip():
                return img
        return None

    async def probe(self, stack: str) -> SandboxCapabilities:
        profile = STACK_PROFILES.get(stack, STACK_PROFILES["generic"])
        try:
            code, out, err = await run_tool([self.docker, "version", "--format", "{{.Server.Version}}"], timeout=10.0)
        except (SandboxUnavailable, asyncio.TimeoutError) as error:
            return SandboxCapabilities(
                backend=self.name, available=False, tier="Tier 4", stack=profile.stack,
                image=None, network_mode="none", bootstrap_allowed=False, reason=str(error),
            )
        if code != 0 or not out.strip():
            return SandboxCapabilities(
                backend=self.name, available=False, tier="Tier 4", stack=profile.stack,
                image=None, network_mode="none", bootstrap_allowed=False,
                reason=f"Docker daemon unavailable: {(err or out).strip()[:240]}",
            )
        try:
            image = await self._resolve_image(profile)
        except (SandboxUnavailable, asyncio.TimeoutError) as err:
            return SandboxCapabilities(self.name, False, "Tier 4", profile.stack, None, "none", False, str(err))
        if not image:
            reason = (f"Соберите образ командой python -m proveryalka.coding {profile.stack}"
                      if profile.stack != "generic" else "Для выбранного стека нет готового профиля. Укажите PROVERYALKA_SANDBOX_IMAGE_GENERIC.")
            return SandboxCapabilities(
                backend=self.name, available=False, tier="Tier 3", stack=profile.stack,
                image=profile.image(), network_mode="none", bootstrap_allowed=False,
                reason=reason,
            )
        return SandboxCapabilities(
            backend=self.name,
            available=True,
            tier="Tier 1",
            stack=profile.stack,
            image=image,
            network_mode="none",
            bootstrap_allowed=False,
        )

    async def open_workspace(
        self,
        *,
        workspace_dir: Path,
        spec_dir: Path | None,
        stack: str,
        session_id: str,
    ) -> WorkspaceSandbox:
        caps = await self.probe(stack)
        if not caps.available or not caps.image:
            return UnavailableWorkspaceSandbox(workspace_dir, spec_dir, caps)
        profile = STACK_PROFILES.get(stack, STACK_PROFILES["generic"])
        return LocalDockerWorkspace(
            docker_bin=self.docker,
            owner_id=self.owner_id,
            profile=profile,
            image=caps.image,
            workspace_dir=workspace_dir,
            spec_dir=spec_dir,
            session_id=session_id,
        )


def create_sandbox_provider(backend: str | None = None) -> SandboxProvider:
    chosen = (backend or os.getenv("PROVERYALKA_SANDBOX_BACKEND", "docker")).strip().lower() or "docker"
    if chosen == "docker":
        return LocalDockerSandboxProvider()
    raise ValueError(f"Unknown sandbox backend: {chosen}")
