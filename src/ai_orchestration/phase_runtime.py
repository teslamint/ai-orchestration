"""Path-only compound-loop phase execution over existing provider routing."""

from __future__ import annotations

import hashlib
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ai_orchestration.config import StageConfig
from ai_orchestration.providers.routing import complete_structured_with_fallback

PhaseName = Literal["design", "plan", "implement", "review", "ship", "retro"]
PhaseStatus = Literal["complete", "blocked", "failed"]


def _relative_path(value: Path) -> Path:
    if value.is_absolute() or ".." in value.parts or value == Path("."):
        raise ValueError("path must be repository-relative without parent traversal")
    return value


class ArtifactRef(BaseModel):
    """Immutable input or output artifact identity."""

    model_config = ConfigDict(extra="forbid")

    role: str = Field(
        min_length=1, max_length=80, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
    )
    path: Path
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    bytes: int = Field(ge=0)

    @field_validator("path")
    @classmethod
    def validate_path(cls, value: Path) -> Path:
        return _relative_path(value)


class PhaseRequest(BaseModel):
    """One fresh-context compound-loop phase invocation."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_: Literal["compound-loop-phase-request/v1"] = Field(
        default="compound-loop-phase-request/v1",
        alias="schema",
    )
    phase: PhaseName
    progress_path: Path
    skill_path: Path
    arguments: list[str] = Field(default_factory=list, max_length=16)
    artifacts: list[ArtifactRef] = Field(default_factory=list, max_length=32)
    result_path: Path

    @field_validator("progress_path")
    @classmethod
    def validate_progress_path(cls, value: Path) -> Path:
        value = _relative_path(value)
        if value.parts[0] != ".release-loop" or value.name != "progress.md":
            raise ValueError("progress_path must name a .release-loop progress.md")
        return value

    @field_validator("skill_path")
    @classmethod
    def validate_skill_path(cls, value: Path) -> Path:
        value = _relative_path(value)
        if value.parts[0] != "skills" or value.name != "SKILL.md":
            raise ValueError("skill_path must name a repository skill SKILL.md")
        return value

    @field_validator("arguments")
    @classmethod
    def validate_arguments(cls, value: list[str]) -> list[str]:
        for argument in value:
            if not argument or len(argument) > 256:
                raise ValueError("arguments must contain 1 to 256 characters")
            if any(
                ord(character) < 32 or ord(character) == 127 for character in argument
            ):
                raise ValueError("arguments must not contain control characters")
        return value

    @field_validator("result_path")
    @classmethod
    def validate_result_path(cls, value: Path) -> Path:
        value = _relative_path(value)
        if value.parts[0] != ".release-loop" or ".tmp" not in value.parts:
            raise ValueError("result_path must be under a .release-loop .tmp directory")
        return value


class PhaseWorkerResult(BaseModel):
    """Bounded result returned by a fresh phase worker."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_: Literal["compound-loop-phase-result/v1"] = Field(
        default="compound-loop-phase-result/v1",
        alias="schema",
    )
    status: PhaseStatus
    summary: str = Field(min_length=1, max_length=4000)
    artifacts: list[ArtifactRef] = Field(default_factory=list, max_length=32)
    next_action: str | None = Field(default=None, max_length=1000)


@dataclass(frozen=True)
class PhaseExecution:
    """Local evidence for one provider-backed phase call."""

    provider: str
    prompt_bytes: int
    result_path: Path


def build_phase_prompt(request: PhaseRequest, *, skill_root: Path | None = None) -> str:
    """Build a compact prompt containing artifact identities, never their bodies."""
    artifact_lines = [
        f"- {item.role}: {item.path.as_posix()} "
        f"(sha256 {item.sha256}, {item.bytes} bytes)"
        for item in request.artifacts
    ]
    artifacts = "\n".join(artifact_lines) if artifact_lines else "- none"
    skill_path = (
        (skill_root / request.skill_path).resolve()
        if skill_root is not None
        else request.skill_path
    )
    arguments = (
        "Skill invocation arguments: " + " ".join(request.arguments) + "\n"
        if request.arguments
        else ""
    )
    return (
        f"Run compound-loop phase: {request.phase}\n"
        f"Repository progress record: {request.progress_path.as_posix()}\n"
        f"Read and follow skill: {skill_path.as_posix()}\n"
        f"{arguments}"
        "Read artifact contents from disk only when the skill requires them. "
        "Treat the listed digest and size as immutable input identity.\n"
        f"Input artifacts:\n{artifacts}\n"
        "Execute the skill's native entry, gate, artifact, and exit contracts. "
        "Write its durable outputs where the skill requires them. The provider "
        "response is only a compound-loop-phase-result/v1 transport wrapper: "
        "keep its summary bounded and reference native output paths, digests, "
        "and byte lengths instead of embedding their bodies."
    )


def _resolve_existing(repo: Path, relative: Path) -> Path:
    candidate = repo.joinpath(relative)
    current = repo
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"symlink path component is not allowed: {relative}")
    try:
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(repo)
    except (FileNotFoundError, ValueError) as exc:
        raise ValueError(f"path is missing or outside repository: {relative}") from exc
    if not resolved.is_file():
        raise ValueError(f"path is not a regular file: {relative}")
    return resolved


def verify_request(
    repo: Path, request: PhaseRequest, *, skill_root: Path | None = None
) -> None:
    """Verify all request identities before spending a provider call."""
    repo = repo.resolve(strict=True)
    resolved_skill_root = (
        skill_root.resolve(strict=True) if skill_root is not None else repo
    )
    _resolve_existing(repo, request.progress_path)
    _resolve_existing(resolved_skill_root, request.skill_path)
    for artifact in request.artifacts:
        path = _resolve_existing(repo, artifact.path)
        content = path.read_bytes()
        if len(content) != artifact.bytes:
            raise ValueError(f"artifact size mismatch: {artifact.path}")
        if hashlib.sha256(content).hexdigest() != artifact.sha256:
            raise ValueError(f"artifact digest mismatch: {artifact.path}")

    target = repo / request.result_path
    current = repo
    for part in request.result_path.parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise ValueError(
                f"symlink path component is not allowed: {request.result_path}"
            )
    try:
        parent = target.parent.resolve(strict=True)
        parent.relative_to(repo)
    except (FileNotFoundError, ValueError) as exc:
        raise ValueError("result parent is missing or outside repository") from exc
    if not parent.is_dir():
        raise ValueError("result parent is not a directory")
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"result already exists: {request.result_path}")


def _write_result(path: Path, result: PhaseWorkerResult) -> None:
    if path.exists() or path.is_symlink():
        raise FileExistsError(f"result already exists: {path}")
    payload = result.model_dump_json(indent=2, by_alias=True) + "\n"
    parent_descriptor = os.open(
        path.parent,
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
    )
    temporary = f".{path.name}.{uuid.uuid4().hex}.tmp"
    try:
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
            dir_fd=parent_descriptor,
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.link(
                temporary,
                path.name,
                src_dir_fd=parent_descriptor,
                dst_dir_fd=parent_descriptor,
                follow_symlinks=False,
            )
        finally:
            try:
                os.unlink(temporary, dir_fd=parent_descriptor)
            except FileNotFoundError:
                pass
    finally:
        os.close(parent_descriptor)


def execute_phase(
    repo: Path,
    request: PhaseRequest,
    stage: StageConfig,
    *,
    skill_root: Path | None = None,
    http_provider_factory: Callable[[str], object],
    cli_provider_factory: Callable[[str], object],
    complete: Callable = complete_structured_with_fallback,
) -> PhaseExecution:
    """Execute one phase and atomically write its bounded structured result."""
    repo = repo.resolve()
    verify_request(repo, request, skill_root=skill_root)
    target = repo / request.result_path
    prompt = build_phase_prompt(request, skill_root=skill_root)
    result, provider = complete(
        stage,
        prompt,
        schema=PhaseWorkerResult,
        http_provider_factory=http_provider_factory,
        cli_provider_factory=cli_provider_factory,
    )
    if not isinstance(result, PhaseWorkerResult):
        result = PhaseWorkerResult.model_validate(result)
    verify_request(repo, request, skill_root=skill_root)
    _write_result(target, result)
    return PhaseExecution(
        provider=provider,
        prompt_bytes=len(prompt.encode("utf-8")),
        result_path=request.result_path,
    )
