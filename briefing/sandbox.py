"""Docker sandbox for the briefing agent and its key-holding relay.

Security boundary:

* the real model API key is passed only to the relay container via a short-lived
  host env file (mode 0600) and is never placed in the agent container's env or
  arguments;
* the agent container gets only a per-run dummy token, the relay's Docker DNS
  name, an ephemeral read-only rootfs, and writable tmpfs mounts for /tmp,
  /work and $HOME;
* the workspace/prompts are not mounted except the single read-only prompt file;
* the relay is the only container holding the real key and it has no host
  mounts; its host port is bound to 127.0.0.1 only for readiness/usage probes;
* containers run with all capabilities dropped, no-new-privileges, a non-root
  user, pids/memory/cpu limits, and are force-removed on timeout/cleanup.

This module requires Docker and is therefore not exercised by the unit test
suite; the ``briefing.yml`` dry-run is the end-to-end verification.
"""

from __future__ import annotations

import json
import os
import secrets
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from briefing.claude import AgentSession, parse_stream_json

DEFAULT_IMAGE = "briefing-agent:local"
DEFAULT_MODEL = "deepseek-v4-flash"
DEFAULT_UPSTREAM = "https://api.deepseek.com/anthropic"
RELAY_PORT = 8787

# Agent-facing container flags. The relay container has a different, smaller
# set (it needs no writable /work and no prompt input).
_AGENT_COMMAND = (
    "exec node /app/node_modules/@anthropic-ai/claude-code/cli-wrapper.cjs "
    '-p "$(cat /input/prompt.md)" '
    "--output-format stream-json --verbose --no-session-persistence "
    '--tools "WebSearch,WebFetch,Bash" '
    "--strict-mcp-config --disable-slash-commands "
    "--permission-mode bypassPermissions --permission-prompts none"
)


class SandboxError(RuntimeError):
    """Docker/relay/agent transport failure (never contains the API key)."""


@dataclass
class AgentRun:
    phase: str
    session: AgentSession
    exit_code: int | None
    timed_out: bool
    duration_seconds: float
    stdout_path: Path
    stderr_path: Path
    stdout_text: str
    stderr_tail: str
    usage_total: int
    usage_delta: int
    usage_requests_delta: int
    error: str | None = None


def _docker_env() -> dict[str, str]:
    """Minimal environment for Docker CLI subprocesses (never the model key)."""
    keep = (
        "PATH",
        "HOME",
        "USERPROFILE",
        "DOCKER_HOST",
        "DOCKER_CONFIG",
        "XDG_RUNTIME_DIR",
        "TMPDIR",
        "TEMP",
        "TMP",
        "SYSTEMROOT",
        "COMSPEC",
        "WINDIR",
        "LANG",
        "LC_ALL",
    )
    return {name: os.environ[name] for name in keep if name in os.environ}


def _docker(args: list[str], *, timeout: float = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        env=_docker_env(),
    )


def _free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _read_json(url: str, *, timeout: float = 5) -> dict[str, Any]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310 - localhost only
            data = response.read().decode("utf-8")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SandboxError(f"无法访问中继 {url}: {exc}") from None
    try:
        value = json.loads(data)
    except json.JSONDecodeError:
        raise SandboxError(f"中继 {url} 返回了非 JSON 响应") from None
    if not isinstance(value, dict):
        raise SandboxError(f"中继 {url} 返回了意外结构")
    return value


class Sandbox:
    """One run's isolated agent environment.

    Use as a context manager::

        with Sandbox(image=..., run_dir=..., api_key=..., max_tokens=...) as sb:
            run = sb.run_agent(phase="main", prompt=prompt, timeout_seconds=2400)
    """

    def __init__(
        self,
        *,
        image: str,
        run_dir: Path,
        api_key: str,
        max_tokens: int,
        model: str = DEFAULT_MODEL,
        upstream_base_url: str = DEFAULT_UPSTREAM,
        agent_timeout_seconds: int = 2400,
    ) -> None:
        if not image.strip():
            raise SandboxError("BRIEFING_IMAGE 不能为空")
        if not api_key.strip():
            raise SandboxError("未提供模型 API key")
        if max_tokens <= 0:
            raise SandboxError("max_tokens 必须为正整数")
        self.image = image
        self.run_dir = Path(run_dir).resolve()
        self.api_key = api_key
        self.max_tokens = max_tokens
        self.model = model
        self.upstream_base_url = upstream_base_url
        self.agent_timeout_seconds = agent_timeout_seconds
        self.run_id = uuid.uuid4().hex[:10]
        self.network = f"briefing-net-{self.run_id}"
        self.relay_name = f"briefing-relay-{self.run_id}"
        self._dummy_token = f"dummy-{secrets.token_hex(16)}"
        self._relay_port = _free_local_port()
        # The key-bearing env file must never live under RAW_DIR (which is
        # uploaded as an artifact): use a short-lived private temp directory.
        self._relay_env_dir = Path(tempfile.mkdtemp(prefix="briefing-relay-"))
        try:
            os.chmod(self._relay_env_dir, 0o700)
        except OSError:
            pass
        self._relay_env_file = self._relay_env_dir / "relay.env"
        self._relay_started = False
        self._network_created = False
        self._started = False
        self._counter = 0
        self._agent_names: set[str] = set()
        self._usage: dict[str, Any] = {
            "max_tokens": max_tokens,
            "total_tokens": 0,
            "requests": 0,
        }
        self.inputs_dir = self.run_dir / "inputs"
        self.raw_dir = self.run_dir / "raw"
        self.inputs_dir.mkdir(parents=True, exist_ok=True)
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self.cwd = Path.cwd()

    # -- lifecycle ---------------------------------------------------------
    def __enter__(self) -> Sandbox:
        self.start()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        try:
            result = _docker(["network", "create", "--driver", "bridge", self.network])
            if result.returncode != 0:
                raise SandboxError(f"无法创建 Docker 网络: {result.stderr.strip()[-500:]}")
            self._network_created = True
            self._start_relay()
        except Exception:
            self.close()
            raise

    def _start_relay(self) -> None:
        # The real key is written to a 0600 env file and removed immediately
        # after the relay container starts; the agent environment never sees it.
        lines = [
            f"RELAY_UPSTREAM_BASE_URL={self.upstream_base_url}",
            f"RELAY_API_KEY={self.api_key}",
            f"RELAY_DUMMY_TOKEN={self._dummy_token}",
            f"RELAY_MAX_TOKENS={self.max_tokens}",
            "RELAY_HOST=0.0.0.0",
            f"RELAY_PORT={RELAY_PORT}",
        ]
        fd = os.open(self._relay_env_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write("\n".join(lines) + "\n")
        except Exception:
            self._safe_unlink(self._relay_env_file)
            raise

        args = [
            "run",
            "-d",
            "--rm",
            "--name",
            self.relay_name,
            "--network",
            self.network,
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--pids-limit",
            "128",
            "--memory",
            "256m",
            "--cpus",
            "1",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=64m,mode=1777",
            "-p",
            f"127.0.0.1:{self._relay_port}:{RELAY_PORT}",
            "--env-file",
            str(self._relay_env_file),
            self.image,
            "python3",
            "-m",
            "briefing.relay",
        ]
        self._relay_started = True
        try:
            result = _docker(args)
            if result.returncode != 0:
                raise SandboxError(
                    f"无法启动中继容器: {result.stderr.strip()[-800:]}"
                )
        finally:
            self._cleanup_env_dir()

        deadline = time.monotonic() + 45
        last_error = ""
        while time.monotonic() < deadline:
            try:
                usage = _read_json(f"http://127.0.0.1:{self._relay_port}/usage", timeout=2)
                self._usage = usage
                return
            except SandboxError as exc:
                last_error = str(exc)
            state = _docker(["inspect", "-f", "{{.State.Running}}", self.relay_name], timeout=5)
            if state.returncode != 0 or state.stdout.strip() != "true":
                break
            time.sleep(0.5)
        logs = _docker(["logs", "--tail", "40", self.relay_name], timeout=10)
        raise SandboxError(
            f"中继未就绪（{last_error or '容器已退出'}）；日志尾部: "
            f"{(logs.stdout + logs.stderr).strip()[-800:]}"
        )

    def close(self) -> None:
        self._started = False
        for name in list(self._agent_names):
            try:
                _docker(["rm", "-f", name], timeout=15)
            except Exception:
                pass
            self._agent_names.discard(name)
        if self._relay_started:
            try:
                _docker(["rm", "-f", self.relay_name], timeout=20)
            except Exception:
                pass
            finally:
                self._relay_started = False
        if self._network_created:
            try:
                _docker(["network", "rm", self.network], timeout=20)
            except Exception:
                pass
            finally:
                self._network_created = False
        self._cleanup_env_dir()

    @staticmethod
    def _safe_unlink(path: Path) -> None:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass

    def _cleanup_env_dir(self) -> None:
        self._safe_unlink(self._relay_env_file)
        try:
            self._relay_env_dir.rmdir()
        except OSError:
            pass

    # -- usage -------------------------------------------------------------
    def usage(self) -> dict[str, Any]:
        value = _read_json(f"http://127.0.0.1:{self._relay_port}/usage", timeout=5)
        self._usage = value
        return value

    # -- agent run ---------------------------------------------------------
    def run_agent(
        self,
        *,
        phase: str,
        prompt: str,
        timeout_seconds: int | None = None,
    ) -> AgentRun:
        if not self._started:
            raise SandboxError("Sandbox 尚未启动")
        timeout = int(timeout_seconds or self.agent_timeout_seconds)
        self._counter += 1
        safe_phase = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in phase)
        prompt_path = self.inputs_dir / f"{self._counter:02d}-{safe_phase}.md"
        prompt_path.write_text(prompt, encoding="utf-8")
        stdout_path = self.raw_dir / f"{self._counter:02d}-{safe_phase}.stdout.jsonl"
        stderr_path = self.raw_dir / f"{self._counter:02d}-{safe_phase}.stderr.log"
        agent_name = f"briefing-agent-{self.run_id}-{self._counter}"
        self._agent_names.add(agent_name)
        before = self.usage()
        args = [
            "docker",
            *self._agent_args(agent_name=agent_name, prompt_path=prompt_path),
        ]
        start = time.monotonic()
        timed_out = False
        exit_code: int | None = None
        try:
            with stdout_path.open("wb") as stdout_file, stderr_path.open("wb") as stderr_file:
                proc = subprocess.Popen(
                    args,
                    stdout=stdout_file,
                    stderr=stderr_file,
                    stdin=subprocess.DEVNULL,
                    env=_docker_env(),
                )
                try:
                    exit_code = proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    try:
                        _docker(["kill", agent_name], timeout=15)
                    except Exception:
                        pass
                    try:
                        exit_code = proc.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        exit_code = None
        finally:
            # Always remove the container; also covers KeyboardInterrupt,
            # Popen failure and force-removal after timeout.
            try:
                _docker(["rm", "-f", agent_name], timeout=15)
            except Exception:
                pass
            self._agent_names.discard(agent_name)
        duration = time.monotonic() - start
        after = self.usage()
        delta = int(after.get("total_tokens", 0)) - int(before.get("total_tokens", 0))
        requests_delta = int(after.get("requests", 0)) - int(before.get("requests", 0))
        stdout_text = stdout_path.read_text(encoding="utf-8", errors="replace")
        try:
            stderr_tail = stderr_path.read_text(encoding="utf-8", errors="replace")[-4000:]
        except OSError:
            stderr_tail = ""
        session = parse_stream_json(stdout_text)
        error: str | None = None
        if timed_out:
            error = f"agent 超时（>{timeout}s），已终止"
        elif exit_code not in (0, None):
            error = f"agent 退出码 {exit_code}"
        return AgentRun(
            phase=phase,
            session=session,
            exit_code=exit_code,
            timed_out=timed_out,
            duration_seconds=duration,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            stdout_text=stdout_text,
            stderr_tail=stderr_tail,
            usage_total=int(after.get("total_tokens", 0)),
            usage_delta=delta,
            usage_requests_delta=requests_delta,
            error=error,
        )

    def _agent_args(self, *, agent_name: str, prompt_path: Path) -> list[str]:
        env = {
            "ANTHROPIC_BASE_URL": f"http://{self.relay_name}:{RELAY_PORT}",
            "ANTHROPIC_AUTH_TOKEN": self._dummy_token,
            "ANTHROPIC_MODEL": self.model,
            "ANTHROPIC_DEFAULT_OPUS_MODEL": self.model,
            "ANTHROPIC_DEFAULT_SONNET_MODEL": self.model,
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": self.model,
            "CLAUDE_CODE_SUBAGENT_MODEL": self.model,
            "CLAUDE_CODE_DISABLE_AUTOUPDATER": "1",
            "HOME": "/home/agent",
            "TERM": "dumb",
        }
        args = [
            "run",
            "--rm",
            "--name",
            agent_name,
            "--network",
            self.network,
            "--hostname",
            "agent",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--pids-limit",
            "512",
            "--memory",
            "2g",
            "--cpus",
            "2",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,size=256m,mode=1777",
            "--tmpfs",
            "/work:rw,nosuid,nodev,size=1g,mode=1777",
            "--tmpfs",
            "/home/agent:rw,nosuid,nodev,size=256m,mode=1777",
            "--mount",
            f"type=bind,source={prompt_path},target=/input/prompt.md,readonly",
            "-w",
            "/work",
        ]
        for key, value in env.items():
            args.extend(["-e", f"{key}={value}"])
        args.extend([self.image, "sh", "-lc", _AGENT_COMMAND])
        return args


def default_image() -> str:
    return os.environ.get("BRIEFING_IMAGE", DEFAULT_IMAGE)


def default_agent_timeout() -> int:
    raw = os.environ.get("BRIEFING_AGENT_TIMEOUT_SECONDS", "2400")
    try:
        value = int(raw)
    except ValueError:
        return 2400
    return max(60, min(value, 3000))
