"""Security invariants for the Docker command construction (no Docker needed)."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from briefing import sandbox as sandbox_module
from briefing.sandbox import Sandbox, SandboxError

REAL_KEY = "sk-REAL-TEST-KEY-0123456789abcdef"


def _sandbox(tmp_path: Path) -> Sandbox:
    return Sandbox(
        image="briefing-agent:test",
        run_dir=tmp_path,
        api_key=REAL_KEY,
        max_tokens=3_000_000,
    )


def test_agent_environment_never_receives_the_real_key(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    prompt = tmp_path / "inputs" / "prompt.md"
    prompt.parent.mkdir(parents=True, exist_ok=True)
    prompt.write_text("prompt", encoding="utf-8")
    args = sandbox._agent_args(agent_name="agent-test", prompt_path=prompt)
    flat = "\n".join(args)
    assert REAL_KEY not in flat
    assert "ANTHROPIC_AUTH_TOKEN=" in flat
    assert "dummy-" in flat
    assert "ANTHROPIC_BASE_URL=http://" in flat
    # Publish/Feishu credentials are never part of the agent's env.
    for forbidden in (
        "BRIEFING_PUSH_TOKEN",
        "FEISHU_WEBHOOK",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "RELAY_API_KEY",
    ):
        assert forbidden not in flat


def test_agent_container_is_restricted_and_prompt_only_mount(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    prompt = tmp_path / "inputs" / "prompt.md"
    prompt.parent.mkdir(parents=True, exist_ok=True)
    prompt.write_text("prompt", encoding="utf-8")
    args = sandbox._agent_args(agent_name="agent-test", prompt_path=prompt)
    flat = "\n".join(args)
    assert "--read-only" in args
    assert "--cap-drop" in args and "ALL" in args
    assert "no-new-privileges:true" in flat
    assert "--pids-limit" in args
    assert "--memory" in args
    assert "--network" in args and sandbox.network in args
    mounts = [args[i + 1] for i, value in enumerate(args) if value == "--mount"]
    assert len(mounts) == 1
    assert f"source={prompt}" in mounts[0]
    assert "target=/input/prompt.md" in mounts[0]
    assert "readonly" in mounts[0]
    assert not any("workspace" in value or str(Path.cwd()) in value for value in args)


def test_agent_command_allows_only_the_three_research_tools(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path)
    prompt = tmp_path / "inputs" / "prompt.md"
    prompt.parent.mkdir(parents=True, exist_ok=True)
    prompt.write_text("prompt", encoding="utf-8")
    args = sandbox._agent_args(agent_name="agent-test", prompt_path=prompt)
    command = args[-1]
    assert '--tools "WebSearch,WebFetch,Bash"' in command
    assert "--strict-mcp-config" in command
    assert "--disable-slash-commands" in command
    assert "--no-session-persistence" in command
    assert "--permission-mode bypassPermissions" in command
    assert "--permission-prompts none" in command
    for forbidden in ("ToolSearch", "Write", "Edit", "Agent", "Workflow", "Skill"):
        assert forbidden not in command


def test_missing_secret_or_image_fails_before_docker(tmp_path: Path) -> None:
    with pytest.raises(SandboxError):
        Sandbox(image="", run_dir=tmp_path, api_key=REAL_KEY, max_tokens=1)
    with pytest.raises(SandboxError):
        Sandbox(image="img", run_dir=tmp_path, api_key="", max_tokens=1)
    with pytest.raises(SandboxError):
        Sandbox(image="img", run_dir=tmp_path, api_key=REAL_KEY, max_tokens=0)


def test_run_dir_is_absolute_even_when_given_relative(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    sandbox = Sandbox(image="img", run_dir=Path("relative-run"), api_key=REAL_KEY, max_tokens=1)
    assert sandbox.run_dir == (tmp_path / "relative-run").resolve()
    assert os.path.isabs(sandbox.run_dir)


def test_relay_key_file_lives_outside_raw_artifacts_and_is_cleaned(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path / "raw")
    assert sandbox.run_dir == (tmp_path / "raw").resolve()
    assert sandbox._relay_env_dir != sandbox.run_dir
    assert not sandbox._relay_env_file.is_relative_to(sandbox.run_dir)
    sandbox._relay_env_file.write_text("RELAY_API_KEY=secret\n", encoding="utf-8")
    sandbox.close()
    assert not sandbox._relay_env_file.exists()
    assert not sandbox._relay_env_dir.exists()


def test_docker_cli_subprocess_does_not_inherit_the_model_key(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", REAL_KEY)
    monkeypatch.setenv("BRIEFING_PUSH_TOKEN", "push-secret")
    captured: dict[str, object] = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = kwargs.get("env")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(sandbox_module.subprocess, "run", fake_run)
    sandbox_module._docker(["version"])
    env = captured["env"]
    assert isinstance(env, dict)
    assert "ANTHROPIC_AUTH_TOKEN" not in env
    assert "BRIEFING_PUSH_TOKEN" not in env
    assert REAL_KEY not in repr(env)


def test_run_agent_launches_docker_cli_not_a_bare_subcommand(
    tmp_path: Path, monkeypatch
) -> None:
    sandbox = _sandbox(tmp_path / "run")
    sandbox._started = True
    calls: dict[str, object] = {}

    class FakeProc:
        def wait(self, timeout: float | None = None) -> int:
            return 0

    def fake_popen(args, **kwargs):
        calls["args"] = args
        calls["env"] = kwargs.get("env")
        return FakeProc()

    monkeypatch.setattr(sandbox_module.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        sandbox_module,
        "_docker",
        lambda args, **kwargs: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    monkeypatch.setattr(
        sandbox_module,
        "_read_json",
        lambda *args, **kwargs: {
            "max_tokens": 100,
            "total_tokens": 0,
            "requests": 0,
            "exhausted": False,
        },
    )
    run = sandbox.run_agent(phase="main", prompt="prompt")
    args = calls["args"]
    assert isinstance(args, list)
    assert args[0] == "docker"
    assert args[1] == "run"
    assert "--read-only" in args
    assert run.exit_code == 0
    env = calls["env"]
    assert isinstance(env, dict)
    assert "ANTHROPIC_AUTH_TOKEN" not in env
