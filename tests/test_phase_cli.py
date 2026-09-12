import hashlib
import json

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


def test_phase_cli_rejects_timeout_below_safety_floor(tmp_path):
    request_path = tmp_path / "request.json"
    request_path.write_text("{}", encoding="utf-8")

    result = runner.invoke(
        app,
        [str(request_path), "--timeout-seconds", "29"],
    )

    assert result.exit_code != 0
    assert "--timeout-seconds" in result.output


def test_phase_cli_validate_only_checks_request_without_model_call(tmp_path):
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
