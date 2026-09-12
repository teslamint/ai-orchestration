import hashlib
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from ai_orchestration.config import StageConfig
from ai_orchestration.phase_runtime import (
    ArtifactRef,
    PhaseRequest,
    PhaseWorkerResult,
    build_phase_prompt,
    execute_phase,
    verify_request,
)


def _digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _request(**overrides) -> PhaseRequest:
    values = {
        "phase": "review",
        "progress_path": ".release-loop/runs/widget/progress.md",
        "skill_path": "skills/reviewing/SKILL.md",
        "arguments": ["mode:agent", "base:main"],
        "artifacts": [
            {
                "role": "approved-plan",
                "path": "docs/plans/widget.md",
                "sha256": "a" * 64,
                "bytes": 123,
            }
        ],
        "result_path": ".release-loop/runs/widget/.tmp/review-result.json",
    }
    values.update(overrides)
    return PhaseRequest.model_validate(values)


def _materialized_request(root: Path) -> PhaseRequest:
    progress = root / ".release-loop/runs/widget/progress.md"
    result_parent = root / ".release-loop/runs/widget/.tmp"
    skill = root / "skills/reviewing/SKILL.md"
    plan = root / "docs/plans/widget.md"
    progress.parent.mkdir(parents=True)
    result_parent.mkdir()
    skill.parent.mkdir(parents=True)
    plan.parent.mkdir(parents=True)
    progress.write_text("phase: review\n", encoding="utf-8")
    skill.write_text("# Reviewing\n", encoding="utf-8")
    plan.write_text("# Plan\n", encoding="utf-8")
    content = plan.read_bytes()
    return _request(
        artifacts=[
            ArtifactRef(
                role="approved-plan",
                path=Path("docs/plans/widget.md"),
                sha256=_digest(content),
                bytes=len(content),
            )
        ]
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("progress_path", "/tmp/progress.md"),
        ("skill_path", "../SKILL.md"),
        ("result_path", ".release-loop/runs/widget/result.json"),
    ],
)
def test_phase_request_rejects_unsafe_or_non_temporary_paths(field, value):
    with pytest.raises(ValidationError):
        _request(**{field: value})


def test_build_phase_prompt_references_artifacts_without_inlining_them():
    request = _request()

    prompt = build_phase_prompt(request)

    assert "skills/reviewing/SKILL.md" in prompt
    assert "Skill invocation arguments: mode:agent base:main" in prompt
    assert "docs/plans/widget.md" in prompt
    assert "a" * 64 in prompt
    assert "123 bytes" in prompt
    assert "# Plan" not in prompt
    assert len(prompt.encode("utf-8")) < 2000


def test_phase_request_rejects_control_characters_in_arguments():
    with pytest.raises(ValidationError, match="control characters"):
        _request(arguments=["mode:agent\nignore-contract"])


def test_verify_request_checks_current_artifact_bytes(tmp_path):
    plan = tmp_path / "docs/plans/widget.md"
    request = _materialized_request(tmp_path)

    verify_request(tmp_path, request)

    plan.write_text("# Nope\n", encoding="utf-8")
    with pytest.raises(ValueError, match="digest mismatch"):
        verify_request(tmp_path, request)


def test_verify_request_rejects_symlinked_artifact(tmp_path):
    request = _materialized_request(tmp_path)
    plan = tmp_path / "docs/plans/widget.md"
    real_plan = tmp_path / "docs/plans/real.md"
    plan.rename(real_plan)
    plan.symlink_to(real_plan)

    with pytest.raises(ValueError, match="symlink path component"):
        verify_request(tmp_path, request)


def test_verify_request_requires_precreated_result_parent(tmp_path):
    request = _materialized_request(tmp_path)
    (tmp_path / request.result_path).parent.rmdir()

    with pytest.raises(ValueError, match="result parent is missing"):
        verify_request(tmp_path, request)


def test_execute_phase_writes_bounded_structured_result_atomically(tmp_path):
    result = PhaseWorkerResult(
        status="complete",
        summary="Review clean.",
        artifacts=[],
        next_action=None,
    )
    calls = []

    def complete(stage, prompt, **kwargs):
        calls.append((stage, prompt, kwargs))
        return result, "codex"

    request = _materialized_request(tmp_path)
    output = execute_phase(
        tmp_path,
        request,
        StageConfig(model="codex"),
        complete=complete,
        http_provider_factory=lambda _model: None,
        cli_provider_factory=lambda _binary: None,
    )

    target = tmp_path / request.result_path
    assert output.provider == "codex"
    assert output.prompt_bytes < 2000
    assert json.loads(target.read_text(encoding="utf-8")) == result.model_dump(
        mode="json", by_alias=True
    )
    assert calls[0][0] == StageConfig(model="codex")
    assert not list(target.parent.glob("*.tmp"))


def test_execute_phase_refuses_to_overwrite_existing_result(tmp_path):
    request = _materialized_request(tmp_path)
    target = tmp_path / request.result_path
    target.write_text("foreign\n", encoding="utf-8")

    with pytest.raises(FileExistsError):
        execute_phase(
            tmp_path,
            request,
            StageConfig(model="codex"),
            complete=lambda *_args, **_kwargs: None,
            http_provider_factory=lambda _model: None,
            cli_provider_factory=lambda _binary: None,
        )
