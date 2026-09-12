"""CLI entry point for one compound-loop fresh-context phase."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError

from ai_orchestration.config import StageConfig
from ai_orchestration.phase_runtime import (
    PhaseRequest,
    build_phase_prompt,
    execute_phase,
    verify_request,
)
from ai_orchestration.providers.base import ToolType
from ai_orchestration.providers.cli import LLMToolFactory

app = typer.Typer(
    add_completion=False,
    help="Run one compound-loop phase through ai-orchestration.",
)


@app.command()
def main(
    request_path: Annotated[Path, typer.Argument(exists=True, dir_okay=False)],
    repo: Annotated[
        Path, typer.Option("--repo", exists=True, file_okay=False, resolve_path=True)
    ] = Path("."),
    skill_root: Annotated[
        Path | None,
        typer.Option("--skill-root", exists=True, file_okay=False, resolve_path=True),
    ] = None,
    model: Annotated[str, typer.Option("--model")] = "codex",
    validate_only: Annotated[bool, typer.Option("--validate-only")] = False,
) -> None:
    """Validate REQUEST_PATH and optionally execute its phase."""
    try:
        payload = json.loads(request_path.read_text(encoding="utf-8"))
        request = PhaseRequest.model_validate(payload)
        verify_request(repo, request, skill_root=skill_root)
    except (OSError, ValueError, ValidationError, json.JSONDecodeError) as exc:
        raise typer.BadParameter(str(exc), param_hint="REQUEST_PATH") from exc

    prompt_bytes = len(
        build_phase_prompt(request, skill_root=skill_root).encode("utf-8")
    )
    if validate_only:
        typer.echo(f"request valid: phase={request.phase} prompt_bytes={prompt_bytes}")
        return

    if model != ToolType.CODEX.value:
        raise typer.BadParameter(
            "path-only phase execution currently requires the codex CLI",
            param_hint="--model",
        )

    previous_cwd = Path.cwd()
    try:
        os.chdir(repo)
        execution = execute_phase(
            repo,
            request,
            StageConfig(model=model),
            skill_root=skill_root,
            http_provider_factory=lambda _selected: None,
            cli_provider_factory=lambda selected: LLMToolFactory.create(
                ToolType(selected)
            ),
        )
    finally:
        os.chdir(previous_cwd)

    typer.echo(
        f"phase complete: provider={execution.provider} "
        f"prompt_bytes={execution.prompt_bytes} "
        f"result={execution.result_path.as_posix()}"
    )


if __name__ == "__main__":
    app()
