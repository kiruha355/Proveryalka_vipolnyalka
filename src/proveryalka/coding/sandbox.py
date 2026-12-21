"""Pluggable SandboxProvider: локальный Docker (профильные slim-образы + 2-фазная сеть) и облачный интерфейс (Daytona/Modal)."""
from __future__ import annotations

import asyncio
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Protocol
from uuid import uuid4

from ..codegen.sandbox import OWNER_LABEL, SandboxUnavailable, read_capped, run_tool
from ..processes import process_options, terminate

CODING_LABEL = "proveryalka.coding.sandbox"
SANDBOX_USER = "10001:10001"
ALLOWED_BOOTSTRAP_HOSTS = (
    "pypi.org",
    "files.pythonhosted.org",
    "registry.npmjs.org",
    "proxy.golang.org",
    "sum.golang.org",
    "crates.io",
    "static.crates.io",
    "repo.maven.apache.org",
)


@dataclass(frozen=True)
class StackProfile:
    stack: str
    default_image: str
    env_image_var: str
    memory_mb: int
    cpus: float
    pids_limit: int
    tmpfs_mb: int
    test_hint: str

    def image(self) -> str:
        return os.getenv(self.env_image_var, "").strip() or self.default_image


STACK_PROFILES: dict[str, StackProfile] = {
    "python": StackProfile(
        stack="python",
        default_image="proveryalka-coding-python:latest",
        env_image_var="PROVERYALKA_SANDBOX_IMAGE_PYTHON",
        memory_mb=1536,
        cpus=1.5,
        pids_limit=256,
        tmpfs_mb=256,
        test_hint="pytest",
    ),
    "node": StackProfile(
        stack="node",
        default_image="proveryalka-coding-node:latest",
        env_image_var="PROVERYALKA_SANDBOX_IMAGE_NODE",
        memory_mb=2048,
        cpus=1.5,
        pids_limit=256,
        tmpfs_mb=256,
        test_hint="npm test",
    ),
    "go": StackProfile(
        stack="go",
        default_image="proveryalka-coding-go:latest",
        env_image_var="PROVERYALKA_SANDBOX_IMAGE_GO",
        memory_mb=2048,
        cpus=2.0,
        pids_limit=384,
        tmpfs_mb=512,
        test_hint="go test ./...",
    ),
    "java": StackProfile(
        stack="java",
        default_image="proveryalka-coding-java:latest",
        env_image_var="PROVERYALKA_SANDBOX_IMAGE_JAVA",
        memory_mb=3072,
        cpus=2.0,
        pids_limit=512,
        tmpfs_mb=512,
        test_hint="mvn test / ./gradlew test",
    ),
    "rust": StackProfile(
        stack="rust",
        default_image="proveryalka-coding-rust:latest",
        env_image_var="PROVERYALKA_SANDBOX_IMAGE_RUST",
        memory_mb=3072,
        cpus=2.0,
        pids_limit=512,
        tmpfs_mb=512,
        test_hint="cargo test",
    ),
    "generic": StackProfile(
        stack="generic",
        default_image="proveryalka-coding-python:latest",
        env_image_var="PROVERYALKA_SANDBOX_IMAGE_GENERIC",
        memory_mb=1536,
        cpus=1.5,
        pids_limit=256,
        tmpfs_mb=256,
        test_hint="pytest / sh",
    ),
}

FALLBACK_OFFICIAL_IMAGES: dict[str, tuple[str, ...]] = {
    "python": ("python:3.12-slim", "python:3.13-slim", "python:3.14-slim"),
    "node": ("node:22-slim", "node:20-slim", "node:20-alpine"),
    "go": ("golang:1.23-alpine", "golang:1.22-alpine"),
    "java": ("eclipse-temurin:21-jdk-alpine", "maven:3.9-eclipse-temurin-21-alpine"),
    "rust": ("rust:1.83-slim", "rust:1.82-slim"),
    "generic": ("python:3.12-slim", "python:3.14-slim"),
}


def detect_stack(files: Iterable[str], hint: str | None = None) -> str:
    """Определяет стек по явному hint пользователя или файлам репозитория."""
    if hint:
        low = hint.lower()
        if any(k in low for k in ("python", "fastapi", "django", "flask", "pytest", "py")):
            return "python"
        if any(k in low for k in ("typescript", "javascript", "node", "react", "next", "express", "nestjs", "ts", "js")):
            return "node"
        if re.search(r"\bgo\b|golang|gin|fiber|echo", low):
            return "go"
        if any(k in low for k in ("java", "kotlin", "spring", "maven", "gradle")):
            return "java"
        if any(k in low for k in ("rust", "cargo", "axum", "actix")):
            return "rust"

    names = [p.lower() for p in files]
    basenames = {p.rsplit("/", 1)[-1] for p in names}
    if "cargo.toml" in basenames or any(p.endswith(".rs") for p in names):
        return "rust"
    if "go.mod" in basenames or any(p.endswith(".go") for p in names):
        return "go"
    if "pom.xml" in basenames or "build.gradle" in basenames or "build.gradle.kts" in basenames or any(p.endswith(".java") for p in names):
        return "java"
    if "package.json" in basenames or any(p.endswith((".ts", ".tsx", ".mjs")) for p in names):
        return "node"
    if any(f in basenames for f in ("pyproject.toml", "requirements.txt", "setup.py")) or any(p.endswith(".py") for p in names):
        return "python"
    return "python"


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
        return {
            "backend": self.backend,
            "available": self.available,
            "tier": self.tier,
            "stack": self.stack,
            "image": self.image,
            "network_mode": self.network_mode,
            "bootstrap_allowed": self.bootstrap_allowed,
            "reason": self.reason,
        }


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

    async def bootstrap_dependencies(self, command: str, *, timeout_seconds: float = 180.0) -> ExecResult: ...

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

    async def bootstrap_dependencies(self, command: str, *, timeout_seconds: float = 180.0) -> ExecResult:
        return await self.exec_command(command, timeout_seconds=timeout_seconds)

    async def close(self) -> None:
        return None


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
        allow_install: bool,
        output_limit: int = 512 * 1024,
    ):
        self.docker = docker_bin
        self.owner_id = owner_id
        self.profile = profile
        self.image = image
        self.workspace_dir = Path(workspace_dir)
        self.spec_dir = Path(spec_dir) if spec_dir else None
        self.session_id = session_id
        self.allow_install = allow_install
        self.output_limit = output_limit
        self.container_name = f"pv-coding-{session_id[:16]}-{uuid4().hex[:8]}"
        self._started = False
        self._start_lock = asyncio.Lock()
        self.capabilities = SandboxCapabilities(
            backend="docker",
            available=True,
            tier="Tier 0" if allow_install else "Tier 1",
            stack=profile.stack,
            image=image,
            network_mode="none",
            bootstrap_allowed=allow_install,
        )

    async def _ensure_started(self) -> None:
        async with self._start_lock:
            if self._started:
                return
            cmd = [
                self.docker, "run", "-d", "--name", self.container_name,
                "--label", f"{CODING_LABEL}={self.session_id}",
                "--label", f"{OWNER_LABEL}={self.owner_id}",
                "--network", "none",
                "--read-only",
                "--user", SANDBOX_USER,
                "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges:true",
                "--memory", f"{self.profile.memory_mb}m",
                "--memory-swap", f"{self.profile.memory_mb}m",
                "--cpus", f"{self.profile.cpus:g}",
                "--pids-limit", str(self.profile.pids_limit),
                "--ulimit", "nofile=2048:2048",
                "--ulimit", "core=0",
                "--tmpfs", f"/tmp:rw,nosuid,nodev,size={self.profile.tmpfs_mb}m,mode=1777",
                "--tmpfs", "/cache:rw,nosuid,nodev,size=512m,mode=1777",
                "--env", "HOME=/tmp",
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
            code, _, err = await run_tool(cmd, timeout=30.0)
            if code != 0:
                raise SandboxUnavailable(f"Failed to start coding sandbox container: {err.strip()[:300]}")
            self._started = True

    async def _exec(self, argv: list[str], *, stdin_data: bytes | None, timeout_seconds: float) -> ExecResult:
        started = time.monotonic()
        try:
            await self._ensure_started()
        except SandboxUnavailable as err:
            return ExecResult(
                exit_code=125, stdout="", stderr=f"SANDBOX_UNAVAILABLE: {err}",
                duration_ms=int((time.monotonic() - started) * 1000), sandbox_unavailable=True,
            )
        docker_cmd = [self.docker, "exec", *(["-i"] if stdin_data is not None else []), self.container_name, *argv]
        try:
            proc = await asyncio.create_subprocess_exec(
                *docker_cmd,
                stdin=asyncio.subprocess.PIPE if stdin_data is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **process_options(),
            )
        except OSError as err:
            return ExecResult(
                exit_code=125, stdout="", stderr=f"SANDBOX_UNAVAILABLE: {err}",
                duration_ms=int((time.monotonic() - started) * 1000), sandbox_unavailable=True,
            )

        async def _feed_and_read():
            if stdin_data is not None and proc.stdin is not None:
                proc.stdin.write(stdin_data)
                await proc.stdin.drain()
                proc.stdin.close()
            out_task = asyncio.create_task(read_capped(proc.stdout, self.output_limit))
            err_task = asyncio.create_task(read_capped(proc.stderr, self.output_limit))
            rc = await proc.wait()
            (out_b, _), (err_b, _) = await asyncio.gather(out_task, err_task)
            return rc, out_b.decode("utf-8", "replace"), err_b.decode("utf-8", "replace")

        try:
            rc, out_s, err_s = await asyncio.wait_for(_feed_and_read(), timeout=timeout_seconds)
            return ExecResult(
                exit_code=rc,
                stdout=out_s,
                stderr=err_s,
                duration_ms=int((time.monotonic() - started) * 1000),
            )
        except asyncio.TimeoutError:
            await terminate(proc)
            await proc.wait()
            return ExecResult(
                exit_code=124,
                stdout="",
                stderr=f"Command timed out after {timeout_seconds:g}s inside sandbox.",
                duration_ms=int((time.monotonic() - started) * 1000),
                timed_out=True,
            )

    async def exec_command(self, command: str | list[str], *, timeout_seconds: float = 120.0) -> ExecResult:
        argv = ["sh", "-c", command] if isinstance(command, str) else list(command)
        return await self._exec(argv, stdin_data=None, timeout_seconds=timeout_seconds)

    async def exec_stdio(self, command: list[str], *, stdin_data: bytes, timeout_seconds: float = 120.0) -> ExecResult:
        return await self._exec(list(command), stdin_data=stdin_data, timeout_seconds=timeout_seconds)

    async def bootstrap_dependencies(self, command: str, *, timeout_seconds: float = 180.0) -> ExecResult:
        """Фаза 1 (опциональная): короткий одноразовый контейнер без секретов для установки зависимостей."""
        started = time.monotonic()
        if not self.allow_install:
            return ExecResult(
                exit_code=126,
                stdout="",
                stderr="NO_NETWORK: PROVERYALKA_SANDBOX_ALLOW_INSTALL is disabled; dependency install skipped.",
                duration_ms=0,
            )
        name = f"pv-boot-{self.session_id[:12]}-{uuid4().hex[:8]}"
        cmd = [
            self.docker, "run", "--rm", "--name", name,
            "--label", f"{CODING_LABEL}={self.session_id}",
            "--label", f"{OWNER_LABEL}={self.owner_id}",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges:true",
            "--memory", f"{self.profile.memory_mb}m",
            "--pids-limit", str(self.profile.pids_limit),
            "--user", SANDBOX_USER,
            "--mount", f"type=bind,source={self.workspace_dir.resolve()},target=/workspace",
            "--workdir", "/workspace",
            "--entrypoint", "",
            "--env", "HOME=/tmp",
            self.image,
            "sh", "-c", command,
        ]
        try:
            code, out, err = await run_tool(cmd, timeout=timeout_seconds)
            return ExecResult(exit_code=code, stdout=out, stderr=err, duration_ms=int((time.monotonic() - started) * 1000))
        except (SandboxUnavailable, asyncio.TimeoutError) as err:
            return ExecResult(
                exit_code=124, stdout="", stderr=str(err),
                duration_ms=int((time.monotonic() - started) * 1000), timed_out=isinstance(err, asyncio.TimeoutError),
            )

    async def close(self) -> None:
        if not self._started:
            return
        self._started = False
        try:
            await run_tool([self.docker, "rm", "-f", self.container_name], timeout=20.0)
        except (SandboxUnavailable, asyncio.TimeoutError):
            pass


class LocalDockerSandboxProvider:
    """Профильный локальный Docker-провайдер с ленивым выбором slim-образа по стеку."""

    name = "docker"

    def __init__(self, *, docker_bin: str | None = None, allow_install: bool | None = None):
        self.docker = docker_bin or os.getenv("PROVERYALKA_DOCKER_BIN", "docker")
        self.allow_install = (
            allow_install if allow_install is not None
            else os.getenv("PROVERYALKA_SANDBOX_ALLOW_INSTALL", "0") == "1"
        )
        self.owner_id = uuid4().hex

    async def _resolve_image(self, profile: StackProfile) -> str | None:
        candidates = [profile.image()]
        if profile.stack in ("python", "generic"):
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
        image = await self._resolve_image(profile)
        if not image:
            fallback_hint = (FALLBACK_OFFICIAL_IMAGES.get(profile.stack) or ("",))[0]
            return SandboxCapabilities(
                backend=self.name, available=False, tier="Tier 3", stack=profile.stack,
                image=profile.image(), network_mode="none", bootstrap_allowed=self.allow_install,
                reason=f"Stack image {profile.image()} (or {fallback_hint}) is not present locally; build/pull lazily.",
            )
        return SandboxCapabilities(
            backend=self.name,
            available=True,
            tier="Tier 0" if self.allow_install else "Tier 1",
            stack=profile.stack,
            image=image,
            network_mode="none",
            bootstrap_allowed=self.allow_install,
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
            allow_install=self.allow_install,
        )


class CloudSandboxProvider:
    """Интерфейс облачного BYK-бэкенда (Daytona / Modal) с честной деградацией при отсутствии ключей."""

    def __init__(self, backend: str = "daytona"):
        if backend not in ("daytona", "modal"):
            raise ValueError(f"Unsupported cloud sandbox backend: {backend}")
        self.name = backend

    def _configured(self) -> tuple[bool, str | None]:
        if self.name == "daytona":
            if os.getenv("DAYTONA_API_KEY", "").strip():
                return True, None
            return False, "DAYTONA_API_KEY is not configured; set BYK Daytona key or switch to local Docker."
        if os.getenv("MODAL_TOKEN_ID", "").strip() and os.getenv("MODAL_TOKEN_SECRET", "").strip():
            return True, None
        return False, "MODAL_TOKEN_ID / MODAL_TOKEN_SECRET are not configured; set BYK Modal credentials or switch to local Docker."

    async def probe(self, stack: str) -> SandboxCapabilities:
        profile = STACK_PROFILES.get(stack, STACK_PROFILES["generic"])
        ok, reason = self._configured()
        if not ok:
            fallback_img = (FALLBACK_OFFICIAL_IMAGES.get(profile.stack) or (None,))[0]
            return SandboxCapabilities(
                backend=self.name, available=False, tier="Tier 4", stack=profile.stack,
                image=fallback_img, network_mode="none",
                bootstrap_allowed=False, reason=reason,
            )
        fallback_img = (FALLBACK_OFFICIAL_IMAGES.get(profile.stack) or (None,))[0]
        return SandboxCapabilities(
            backend=self.name, available=False, tier="Tier 4", stack=profile.stack,
            image=fallback_img, network_mode="none",
            bootstrap_allowed=True,
            reason=f"Cloud provider '{self.name}' SDK adapter is configured as interface-only in Stage 2; enable adapter SDK or use docker.",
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
        return UnavailableWorkspaceSandbox(workspace_dir, spec_dir, caps)


def create_sandbox_provider(backend: str | None = None) -> SandboxProvider:
    chosen = (backend or os.getenv("PROVERYALKA_SANDBOX_BACKEND", "docker")).strip().lower() or "docker"
    if chosen == "docker":
        return LocalDockerSandboxProvider()
    if chosen in ("daytona", "modal"):
        return CloudSandboxProvider(chosen)
    raise ValueError(f"Unknown sandbox backend: {chosen}")
