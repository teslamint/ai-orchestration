import hashlib
import json
import os
import re

from pydantic import BaseModel
from typer.testing import CliRunner

from ai_orchestration.phase_cli import PhaseCodexProvider, app

runner = CliRunner()


def test_phase_codex_provider_pins_permissions_and_ephemeral_session():
    provider = PhaseCodexProvider(timeout_seconds=900)

    command = provider.build_command("review")

    assert command == [
        provider.get_binary_path(),
        "exec",
        "--ignore-user-config",
        "--sandbox",
        "workspace-write",
        "-c",
        'approval_policy="never"',
        "--ephemeral",
        "review",
    ]


def test_phase_codex_provider_uses_configured_timeout(monkeypatch):
    observed = {}

    def fake_complete(_provider, prompt, **kwargs):
        observed.update(prompt=prompt, **kwargs)
        return "native result"

    monkeypatch.setattr(
        "ai_orchestration.providers.cli.CodexProvider.complete",
        fake_complete,
    )

    result = PhaseCodexProvider(timeout_seconds=777).complete("review")

    assert result == "native result"
    assert observed == {"prompt": "review", "timeout": 777}


def test_phase_codex_provider_structured_call_keeps_configured_timeout(monkeypatch):
    observed = {}

    def fake_complete(_provider, prompt, **kwargs):
        observed.update(kwargs)
        return '{"value": "ok"}'

    monkeypatch.setattr(
        "ai_orchestration.providers.cli.CodexProvider.complete",
        fake_complete,
    )

    class Answer(BaseModel):
        value: str

    result = PhaseCodexProvider(timeout_seconds=777).complete_structured(
        "review", schema=Answer
    )

    assert result == Answer(value="ok")
    assert observed["timeout"] == 777


def test_phase_cli_rejects_timeout_below_safety_floor(tmp_path):
    request_path = tmp_path / "request.json"
    request_path.write_text("{}", encoding="utf-8")

    result = runner.invoke(
        app,
        [str(request_path), "--timeout-seconds", "29"],
    )

    assert result.exit_code != 0
    assert "--timeout-seconds" in re.sub(r"\x1b\[[0-9;]*m", "", result.output)


def _write_request(tmp_path):
    progress = tmp_path / ".release-loop/runs/widget/progress.md"
    result_parent = tmp_path / ".release-loop/runs/widget/.tmp"
    skill_root = tmp_path / "plugin"
    skill = skill_root / "skills/reviewing/SKILL.md"
    plan = tmp_path / "docs/plans/widget.md"
    progress.parent.mkdir(parents=True)
    result_parent.mkdir()
    skill.parent.mkdir(parents=True)
    plan.parent.mkdir(parents=True)
    progress.write_text("phase: review\n", encoding="utf-8")
    skill.write_text("# Reviewing\n", encoding="utf-8")
    plan.write_text("# Plan\n", encoding="utf-8")
    plan_bytes = plan.read_bytes()
    request = {
        "schema": "compound-loop-phase-request/v1",
        "phase": "review",
        "progress_path": ".release-loop/runs/widget/progress.md",
        "skill_path": "skills/reviewing/SKILL.md",
        "arguments": ["mode:agent", "base:main"],
        "artifacts": [
            {
                "role": "approved-plan",
                "path": "docs/plans/widget.md",
                "sha256": hashlib.sha256(plan_bytes).hexdigest(),
                "bytes": len(plan_bytes),
            }
        ],
        "result_path": ".release-loop/runs/widget/.tmp/review-result.json",
    }
    request_path = tmp_path / "request.json"
    request_path.write_text(json.dumps(request), encoding="utf-8")
    return request_path, skill_root, result_parent / "review-result.json"


def _fake_codex(tmp_path, monkeypatch, script):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    codex = bin_dir / "codex"
    codex.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
    codex.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


def test_phase_cli_validate_only_checks_request_without_model_call(tmp_path):
    request_path, skill_root, result_path = _write_request(tmp_path)

    result = runner.invoke(
        app,
        [
            str(request_path),
            "--repo",
            str(tmp_path),
            "--skill-root",
            str(skill_root),
            "--validate-only",
        ],
    )

    assert result.exit_code == 0
    assert "request valid" in result.output
    assert "prompt_bytes=" in result.output
    assert not result_path.exists()


def test_phase_cli_executes_codex_and_writes_transport_result(tmp_path, monkeypatch):
    request_path, skill_root, result_path = _write_request(tmp_path)
    _fake_codex(tmp_path, monkeypatch, "echo native-review-envelope")

    result = runner.invoke(
        app,
        [str(request_path), "--repo", str(tmp_path), "--skill-root", str(skill_root)],
    )

    assert result.exception is None, result.output
    assert "phase complete: provider=codex" in result.output
    transport = json.loads(result_path.read_text(encoding="utf-8"))
    assert transport["schema"] == "compound-loop-phase-result/v1"
    assert transport["status"] == "complete"


def test_phase_cli_provider_failure_exits_nonzero_without_result(tmp_path, monkeypatch):
    request_path, skill_root, result_path = _write_request(tmp_path)
    _fake_codex(tmp_path, monkeypatch, "echo boom >&2; exit 3")

    result = runner.invoke(
        app,
        [str(request_path), "--repo", str(tmp_path), "--skill-root", str(skill_root)],
    )

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "phase failed:" in result.output
    assert not result_path.exists()
