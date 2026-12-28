"""Publish path: allowlist, wait, git commit/push, Feishu, failure state."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from briefing import publish
from briefing.publish import (
    GitPublishResult,
    PublishError,
    artifact_mapping,
    commit_artifact,
    plan_artifact_mapping,
    run_publish,
    validate_artifact,
    wait_until_publish_time,
)

REPORT_DATE = date(2026, 12, 26)
PLAN = {
    "action": "generate",
    "report_type": "weekly",
    "publish_date": "2026-12-26",
    "report_id": "weekly:2026-12-26",
    "publish_at": "2026-12-26T06:00:00+08:00",
    "window_start": "2026-12-19T06:00:00+08:00",
    "window_end": "2026-12-26T06:00:00+08:00",
    "dry_run": False,
}

# PLAN.publish_at = 2026-12-26T06:00:00+08:00 == 2026-12-25T22:00:00Z
NOW_BEFORE_PUBLISH = datetime(2026, 12, 25, 21, 0, tzinfo=UTC)
NOW_AFTER_PUBLISH = datetime(2026, 12, 25, 23, 0, tzinfo=UTC)

PLAN_ARTIFACT_TEXT = '{"schema_version": 1, "topics": []}\n'
PLAN_REPO_PATH = "content/deep-dive-plan.json"


def _env(**overrides: str | None) -> dict[str, str]:
    env = {
        "BRIEFING_PUSH_TOKEN": "push-token",
        "GITHUB_REPOSITORY": "owner/repo",
        "GITHUB_RUN_ID": "9",
        "FEISHU_WEBHOOK": "https://example.invalid/hook",
    }
    for key, value in overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env


def _record_state(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """把 StateStore 换成只记录调用的 fake；失败路径不得调用 clear_failure。"""
    calls: list[dict[str, object]] = []

    class Recorder:
        def __init__(self, **kwargs: object) -> None:
            pass

        def record_failure(self, report_id: str, **kwargs: object) -> dict[str, object]:
            calls.append({"report_id": report_id, **kwargs})
            return {}

        def clear_failure(self, report_id: str) -> dict[str, object]:
            raise AssertionError("clear_failure 不应在失败路径被调用")

    monkeypatch.setattr(publish, "StateStore", Recorder)
    return calls


def _forbid(monkeypatch: pytest.MonkeyPatch, attr: str) -> None:
    def _raise(*args: object, **kwargs: object) -> object:
        raise AssertionError(f"{attr} 不应被调用")

    monkeypatch.setattr(publish, attr, _raise)


def _git(repo: Path, *args: str) -> str:
    cp = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.quotepath=false", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return cp.stdout


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "symbolic-ref", "HEAD", "refs/heads/main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo


def _make_artifact(
    tmp_path: Path, *, extra: bool = False, plan: str | None = None
) -> Path:
    artifact = tmp_path / "artifact"
    (artifact / "audit").mkdir(parents=True)
    (artifact / "report.md").write_text("标题\n\n正文\n", encoding="utf-8")
    (artifact / "report.json").write_text('{"schema_version":1}\n', encoding="utf-8")
    (artifact / "audit" / "run.json").write_text('{"ok":true}\n', encoding="utf-8")
    (artifact / "audit" / "tool-calls.jsonl").write_text("{}\n", encoding="utf-8")
    if extra:
        (artifact / "evil.txt").write_text("no", encoding="utf-8")
    if plan is not None:
        (artifact / "deep-dive-plan.json").write_text(plan, encoding="utf-8")
    return artifact


def test_artifact_mapping_is_the_publish_allowlist() -> None:
    mapping = artifact_mapping("weekly", REPORT_DATE)
    assert {m.repo_rel for m in mapping} == {
        "ctf-training/周报/2026-12-26.md",
        "ctf-training/周报/json/2026-12-26.json",
        "audit/weekly/2026-12-26/tool-calls.jsonl",
        "audit/weekly/2026-12-26/run.json",
    }
    daily = artifact_mapping("daily", REPORT_DATE)
    assert {m.repo_rel for m in daily} == {
        "ctf-training/日报/2026-12-26.md",
        "ctf-training/日报/json/2026-12-26.json",
        "audit/daily/2026-12-26/tool-calls.jsonl",
        "audit/daily/2026-12-26/run.json",
    }
    with pytest.raises(PublishError):
        artifact_mapping("monthly", REPORT_DATE)


def test_validate_artifact_rejects_missing_and_extra_files(tmp_path: Path) -> None:
    artifact = _make_artifact(tmp_path, extra=True)
    with pytest.raises(PublishError, match="未知文件"):
        validate_artifact(artifact, report_type="weekly", publish_date=REPORT_DATE)
    (artifact / "evil.txt").unlink()
    (artifact / "audit" / "run.json").unlink()
    with pytest.raises(PublishError, match="缺少文件"):
        validate_artifact(artifact, report_type="weekly", publish_date=REPORT_DATE)


def test_plan_artifact_mapping_is_optional_and_weekly_only() -> None:
    assert plan_artifact_mapping("weekly") == publish.ArtifactMapping(
        "deep-dive-plan.json", PLAN_REPO_PATH
    )
    assert plan_artifact_mapping("daily") is None
    with pytest.raises(PublishError):
        plan_artifact_mapping("monthly")
    # The required mapping stays exactly the four files.
    assert len(artifact_mapping("weekly", REPORT_DATE)) == 4
    assert len(artifact_mapping("daily", REPORT_DATE)) == 4


def test_weekly_artifact_with_plan_includes_optional_mapping(tmp_path: Path) -> None:
    artifact = _make_artifact(tmp_path, plan=PLAN_ARTIFACT_TEXT)
    mapping = validate_artifact(artifact, report_type="weekly", publish_date=REPORT_DATE)
    assert tuple(mapping[:4]) == artifact_mapping("weekly", REPORT_DATE)
    assert mapping[4] == publish.ArtifactMapping("deep-dive-plan.json", PLAN_REPO_PATH)
    assert len(mapping) == 5


def test_weekly_artifact_without_plan_returns_only_required_mapping(tmp_path: Path) -> None:
    artifact = _make_artifact(tmp_path)
    assert validate_artifact(
        artifact, report_type="weekly", publish_date=REPORT_DATE
    ) == artifact_mapping("weekly", REPORT_DATE)


def test_daily_artifact_with_plan_is_rejected_as_unknown_extra(tmp_path: Path) -> None:
    artifact = _make_artifact(tmp_path, plan=PLAN_ARTIFACT_TEXT)
    with pytest.raises(PublishError, match="未知文件: deep-dive-plan.json"):
        validate_artifact(artifact, report_type="daily", publish_date=REPORT_DATE)


@pytest.mark.parametrize(
    "missing",
    ["report.md", "report.json", "audit/tool-calls.jsonl", "audit/run.json"],
)
def test_optional_plan_does_not_replace_missing_required_files(
    tmp_path: Path, missing: str
) -> None:
    artifact = _make_artifact(tmp_path, plan=PLAN_ARTIFACT_TEXT)
    (artifact / missing).unlink()
    with pytest.raises(PublishError, match="缺少文件"):
        validate_artifact(artifact, report_type="weekly", publish_date=REPORT_DATE)


def test_plan_alone_is_rejected_for_weekly(tmp_path: Path) -> None:
    artifact = tmp_path / "plan-only"
    artifact.mkdir()
    (artifact / "deep-dive-plan.json").write_text(PLAN_ARTIFACT_TEXT, encoding="utf-8")
    with pytest.raises(PublishError, match="缺少文件"):
        validate_artifact(artifact, report_type="weekly", publish_date=REPORT_DATE)


def test_unknown_extra_is_rejected_even_when_plan_is_present(tmp_path: Path) -> None:
    artifact = _make_artifact(tmp_path, extra=True, plan=PLAN_ARTIFACT_TEXT)
    with pytest.raises(PublishError, match="未知文件: evil.txt"):
        validate_artifact(artifact, report_type="weekly", publish_date=REPORT_DATE)


def test_wait_until_publish_time_uses_elapsed_sleep_and_handles_past() -> None:
    now = [datetime(2026, 1, 2, 5, 0, tzinfo=UTC)]
    publish_at = now[0] + timedelta(hours=1, seconds=10)
    sleeps: list[float] = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += timedelta(seconds=seconds)

    waited = wait_until_publish_time(publish_at, now_fn=lambda: now[0], sleep_fn=fake_sleep)
    assert waited >= 0
    assert now[0] >= publish_at
    assert sum(sleeps) >= 3610
    assert all(0 < sleep <= 30 for sleep in sleeps)
    assert wait_until_publish_time(
        now[0] - timedelta(minutes=10), now_fn=lambda: now[0], sleep_fn=fake_sleep
    ) == 0.0
    with pytest.raises(PublishError):
        wait_until_publish_time(
            now[0] + timedelta(hours=8),
            now_fn=lambda: now[0],
            sleep_fn=fake_sleep,
            max_wait_seconds=3600,
        )
    with pytest.raises(PublishError):
        wait_until_publish_time(
            datetime(2026, 1, 2, 6, 0), now_fn=lambda: now[0], sleep_fn=fake_sleep
        )


def test_commit_artifact_writes_only_allowed_paths_and_is_idempotent(
    tmp_path: Path, monkeypatch
) -> None:
    # Local MSYS git cannot spawn the local push/fetch helper in every dev
    # sandbox.  Commit/staging logic runs against a real repo; only the remote
    # fetch/checkout/push calls are simulated here.  Real push is exercised by
    # the GitHub dry-run.
    real_git = publish._git
    real_run = publish.subprocess.run

    def fake_git(repo_root: Path, args, *, timeout: float = 180):
        if args[:2] == ["fetch", "origin"]:
            return SimpleNamespace(stdout="", stderr="", returncode=0)
        if args[:2] == ["checkout", "-B"] and args[2] == "main":
            return real_git(repo_root, ["checkout", "-B", "main"], timeout=timeout)
        return real_git(repo_root, args, timeout=timeout)

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[:2] == ["git", "-C"] and "push" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(publish, "_git", fake_git)
    monkeypatch.setattr(publish.subprocess, "run", fake_run)

    repo = _make_repo(tmp_path)
    artifact = _make_artifact(tmp_path)
    first = commit_artifact(
        artifact,
        repo,
        report_type="weekly",
        publish_date=REPORT_DATE,
        run_url="https://example.invalid/run/1",
    )
    assert first.commit_sha is not None
    assert len(first.commit_sha) == 40
    assert set(first.changed_files) == {m.repo_rel for m in artifact_mapping("weekly", REPORT_DATE)}
    assert (repo / "ctf-training" / "周报" / "2026-12-26.md").read_text(encoding="utf-8") == (
        "标题\n\n正文\n"
    )
    changed = _git(repo, "show", "--pretty=format:", "--name-only", "HEAD").splitlines()
    assert sorted(x for x in changed if x) == sorted(
        m.repo_rel for m in artifact_mapping("weekly", REPORT_DATE)
    )
    assert "Run: https://example.invalid/run/1" in _git(repo, "log", "-1", "--pretty=%B")

    second = commit_artifact(
        artifact,
        repo,
        report_type="weekly",
        publish_date=REPORT_DATE,
    )
    assert second.commit_sha is None
    assert second.changed_files == ()
    assert _git(repo, "rev-parse", "HEAD").strip() == first.commit_sha

    # A stray tracked change must abort before copying or committing.
    (repo / "README.md").write_text("dirty\n", encoding="utf-8")
    with pytest.raises(PublishError, match="不干净"):
        commit_artifact(artifact, repo, report_type="weekly", publish_date=REPORT_DATE)


def test_run_publish_generation_failure_marks_state_and_never_commits(tmp_path: Path) -> None:
    calls: list[dict[str, object]] = []

    class FakeStateStore:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

        def record_failure(self, report_id: str, **kwargs: object) -> dict[str, object]:
            calls.append({"report_id": report_id, **kwargs})
            return {}

        def clear_failure(self, report_id: str) -> dict[str, object]:
            raise AssertionError("clear_failure must not be called on failure")

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(publish, "StateStore", FakeStateStore)
    try:
        with pytest.raises(PublishError, match="生成阶段失败"):
            run_publish(
                plan=PLAN,
                artifact_dir=tmp_path / "does-not-exist",
                repo_root=tmp_path,
                generate_result="failure",
                env={
                    "BRIEFING_PUSH_TOKEN": "push-token",
                    "GITHUB_REPOSITORY": "owner/repo",
                    "GITHUB_RUN_ID": "9",
                    "FEISHU_WEBHOOK": "https://example.invalid/hook",
                },
            )
    finally:
        monkeypatch.undo()
    assert calls
    assert calls[0]["report_id"] == "weekly:2026-12-26"
    assert calls[0]["stage"] == "generate"


def test_run_publish_success_commits_sends_and_clears_state(
    tmp_path: Path, monkeypatch
) -> None:
    repo = _make_repo(tmp_path)
    artifact = _make_artifact(tmp_path)
    state_calls: list[tuple[str, str]] = []
    sent: list[str] = []

    class FakeStateStore:
        def __init__(self, **kwargs: object) -> None:
            pass

        def clear_failure(self, report_id: str) -> dict[str, object]:
            state_calls.append(("clear", report_id))
            return {}

        def record_failure(self, report_id: str, **kwargs: object) -> dict[str, object]:
            raise AssertionError("record_failure must not be called on success")

    monkeypatch.setattr(publish, "StateStore", FakeStateStore)
    monkeypatch.setattr(
        publish,
        "send_feishu_text",
        lambda webhook, text: sent.append(text) or 1,
    )
    monkeypatch.setattr(
        publish,
        "commit_artifact",
        lambda *args, **kwargs: GitPublishResult(
            commit_sha="a" * 40,
            changed_files=("ctf-training/周报/2026-12-26.md",),
            message="report(weekly): 2026-12-26",
        ),
    )
    plan = dict(PLAN)
    plan["publish_at"] = "2020-01-01T00:00:00+00:00"
    receipt = tmp_path / "receipt.json"
    result = run_publish(
        plan=plan,
        artifact_dir=artifact,
        repo_root=repo,
        generate_result="success",
        receipt_path=receipt,
        env={
            "BRIEFING_PUSH_TOKEN": "push-token",
            "GITHUB_REPOSITORY": "owner/repo",
            "GITHUB_RUN_ID": "9",
            "FEISHU_WEBHOOK": "https://example.invalid/hook",
        },
    )
    assert result.commit_sha is not None
    assert result.feishu_messages == 1
    assert sent == ["标题\n\n正文\n"]
    assert state_calls == [("clear", "weekly:2026-12-26")]
    data = json.loads(receipt.read_text(encoding="utf-8"))
    assert data["commit_sha"] == result.commit_sha
    assert data["report_id"] == "weekly:2026-12-26"
    assert data["state_cleared"] is True


def test_run_publish_weekly_with_plan_commits_required_and_optional_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_repo(tmp_path)
    artifact = _make_artifact(tmp_path, plan=PLAN_ARTIFACT_TEXT)
    real_git = publish._git
    real_run = publish.subprocess.run

    def fake_git(repo_root: Path, args, *, timeout: float = 180):
        if args[:2] == ["fetch", "origin"]:
            return SimpleNamespace(stdout="", stderr="", returncode=0)
        if args[:2] == ["checkout", "-B"] and args[2] == "main":
            return real_git(repo_root, ["checkout", "-B", "main"], timeout=timeout)
        return real_git(repo_root, args, timeout=timeout)

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[:2] == ["git", "-C"] and "push" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return real_run(cmd, **kwargs)

    state_calls: list[tuple[str, str]] = []
    sent: list[str] = []

    class FakeStateStore:
        def __init__(self, **kwargs: object) -> None:
            pass

        def clear_failure(self, report_id: str) -> dict[str, object]:
            state_calls.append(("clear", report_id))
            return {}

        def record_failure(self, report_id: str, **kwargs: object) -> dict[str, object]:
            raise AssertionError("record_failure must not be called on success")

    monkeypatch.setattr(publish, "_git", fake_git)
    monkeypatch.setattr(publish.subprocess, "run", fake_run)
    monkeypatch.setattr(publish, "StateStore", FakeStateStore)
    monkeypatch.setattr(
        publish, "send_feishu_text", lambda webhook, text: sent.append(text) or 1
    )
    plan = dict(PLAN)
    plan["publish_at"] = "2020-01-01T00:00:00+00:00"
    receipt = tmp_path / "receipt.json"

    result = run_publish(
        plan=plan,
        artifact_dir=artifact,
        repo_root=repo,
        generate_result="success",
        receipt_path=receipt,
        env=_env(),
    )

    expected_paths = {
        *(m.repo_rel for m in artifact_mapping("weekly", REPORT_DATE)),
        PLAN_REPO_PATH,
    }
    assert result.commit_sha is not None and len(result.commit_sha) == 40
    assert set(result.receipt["changed_files"]) == expected_paths
    assert (repo / PLAN_REPO_PATH).read_text(encoding="utf-8") == PLAN_ARTIFACT_TEXT
    changed = _git(repo, "show", "--pretty=format:", "--name-only", "HEAD").splitlines()
    assert sorted(x for x in changed if x) == sorted(expected_paths)
    assert sent == ["标题\n\n正文\n"]
    assert state_calls == [("clear", "weekly:2026-12-26")]


# ---------------------------------------------------------------------------
# Review fixes: plan guard, missing webhook marker, validate-before-wait,
# git timeout/OSError wrapping, dangling symlink
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("action", ["skip", "dry-run", None], ids=["skip", "other", "missing"])
def test_run_publish_rejects_non_generate_plan_before_any_side_effect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    action: str | None,
) -> None:
    plan = dict(PLAN)
    if action is None:
        plan.pop("action")
    else:
        plan["action"] = action
    calls = _record_state(monkeypatch)
    _forbid(monkeypatch, "commit_artifact")
    _forbid(monkeypatch, "send_feishu_text")
    sleeps: list[float] = []

    with pytest.raises(PublishError, match="action"):
        run_publish(
            plan=plan,
            artifact_dir=_make_artifact(tmp_path),
            repo_root=tmp_path / "repo",
            generate_result="success",
            env=_env(),
            sleep_fn=sleeps.append,
        )

    assert calls == []
    assert sleeps == []


def test_run_publish_missing_webhook_records_publish_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _record_state(monkeypatch)
    _forbid(monkeypatch, "commit_artifact")
    _forbid(monkeypatch, "send_feishu_text")
    sleeps: list[float] = []

    with pytest.raises(PublishError, match="FEISHU_WEBHOOK"):
        run_publish(
            plan=dict(PLAN),
            artifact_dir=_make_artifact(tmp_path),
            repo_root=tmp_path / "repo",
            generate_result="success",
            env=_env(FEISHU_WEBHOOK=None),
            now_fn=lambda: NOW_BEFORE_PUBLISH,
            sleep_fn=sleeps.append,
        )

    assert len(calls) == 1
    record = calls[0]
    assert record["report_id"] == "weekly:2026-12-26"
    assert record["report_type"] == "weekly"
    assert record["publish_date"] == "2026-12-26"
    assert record["stage"] == "publish"
    assert "FEISHU_WEBHOOK" in str(record["reason"])
    assert record["workflow_run_url"] == "https://github.com/owner/repo/actions/runs/9"
    assert sleeps == []


@pytest.mark.parametrize(
    ("overrides", "needle"),
    [
        ({"BRIEFING_PUSH_TOKEN": None}, "BRIEFING_PUSH_TOKEN"),
        ({"GITHUB_REPOSITORY": None}, "GITHUB_REPOSITORY"),
    ],
    ids=["missing-token", "missing-repo"],
)
def test_run_publish_missing_github_credentials_raises_without_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, None],
    needle: str,
) -> None:
    calls = _record_state(monkeypatch)
    _forbid(monkeypatch, "commit_artifact")
    _forbid(monkeypatch, "send_feishu_text")

    with pytest.raises(PublishError, match=needle):
        run_publish(
            plan=dict(PLAN),
            artifact_dir=_make_artifact(tmp_path),
            repo_root=tmp_path / "repo",
            generate_result="success",
            env=_env(**overrides),
            now_fn=lambda: NOW_BEFORE_PUBLISH,
            sleep_fn=lambda seconds: pytest.fail(f"不应进入等待: sleep({seconds})"),
        )

    assert calls == []


@pytest.mark.parametrize(
    ("mode", "needle"),
    [("extra", "未知文件"), ("missing", "缺少文件"), ("absent", "不存在")],
)
def test_run_publish_validates_artifact_before_waiting_and_marks_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    needle: str,
) -> None:
    calls = _record_state(monkeypatch)
    _forbid(monkeypatch, "commit_artifact")
    _forbid(monkeypatch, "send_feishu_text")
    if mode == "absent":
        artifact = tmp_path / "no-artifact"
    else:
        artifact = _make_artifact(tmp_path)
        if mode == "extra":
            (artifact / "evil.txt").write_text("no", encoding="utf-8")
        else:
            (artifact / "audit" / "run.json").unlink()
    sleeps: list[float] = []
    now_calls: list[datetime] = []

    def now() -> datetime:
        now_calls.append(NOW_BEFORE_PUBLISH)
        return NOW_BEFORE_PUBLISH

    with pytest.raises(PublishError, match=needle):
        run_publish(
            plan=dict(PLAN),
            artifact_dir=artifact,
            repo_root=tmp_path / "repo",
            generate_result="success",
            env=_env(),
            now_fn=now,
            sleep_fn=sleeps.append,
        )

    assert sleeps == [], "产物校验失败必须先于 wait_until_publish_time"
    assert now_calls == [], "产物校验失败不应进入等待时钟"
    assert len(calls) == 1
    record = calls[0]
    assert record["report_id"] == "weekly:2026-12-26"
    assert record["stage"] == "publish"
    assert "发布产物校验失败" in str(record["reason"])


def test_run_publish_secret_leak_before_waiting_marks_failure_without_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "push-token-super-secret-123"
    artifact = _make_artifact(tmp_path)
    (artifact / "report.md").write_text(f"标题\n\n{secret}\n", encoding="utf-8")
    calls = _record_state(monkeypatch)
    _forbid(monkeypatch, "commit_artifact")
    _forbid(monkeypatch, "send_feishu_text")
    sleeps: list[float] = []

    with pytest.raises(PublishError) as excinfo:
        run_publish(
            plan=dict(PLAN),
            artifact_dir=artifact,
            repo_root=tmp_path / "repo",
            generate_result="success",
            env=_env(BRIEFING_PUSH_TOKEN=secret),
            now_fn=lambda: NOW_BEFORE_PUBLISH,
            sleep_fn=sleeps.append,
        )

    message = str(excinfo.value)
    assert "密钥扫描失败" in message
    assert secret not in message
    assert sleeps == [], "密钥泄漏必须在等待发布时间之前失败"
    assert len(calls) == 1
    record = calls[0]
    assert record["stage"] == "publish"
    assert "密钥扫描失败" in str(record["reason"])
    assert secret not in json.dumps(calls, ensure_ascii=False)


def test_run_publish_scans_optional_plan_file_for_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "push-token-super-secret-123"
    artifact = _make_artifact(tmp_path, plan=f'{{"token": "{secret}"}}\n')
    calls = _record_state(monkeypatch)
    _forbid(monkeypatch, "commit_artifact")
    _forbid(monkeypatch, "send_feishu_text")
    sleeps: list[float] = []

    with pytest.raises(PublishError) as excinfo:
        run_publish(
            plan=dict(PLAN),
            artifact_dir=artifact,
            repo_root=tmp_path / "repo",
            generate_result="success",
            env=_env(BRIEFING_PUSH_TOKEN=secret),
            now_fn=lambda: NOW_BEFORE_PUBLISH,
            sleep_fn=sleeps.append,
        )

    message = str(excinfo.value)
    assert "密钥扫描失败" in message
    assert secret not in message
    assert sleeps == [], "可选计划文件中的密钥必须在等待发布时间之前失败"
    assert len(calls) == 1
    record = calls[0]
    assert record["stage"] == "publish"
    assert "密钥扫描失败" in str(record["reason"])
    assert secret not in json.dumps(calls, ensure_ascii=False)


def test_run_publish_unexpected_validation_exception_marks_and_wraps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _record_state(monkeypatch)
    _forbid(monkeypatch, "commit_artifact")
    _forbid(monkeypatch, "send_feishu_text")

    def broken_validate(*args: object, **kwargs: object) -> object:
        raise OSError("artifact disk error")

    monkeypatch.setattr(publish, "validate_artifact", broken_validate)
    sleeps: list[float] = []

    with pytest.raises(PublishError) as excinfo:
        run_publish(
            plan=dict(PLAN),
            artifact_dir=_make_artifact(tmp_path),
            repo_root=tmp_path / "repo",
            generate_result="success",
            env=_env(),
            now_fn=lambda: NOW_BEFORE_PUBLISH,
            sleep_fn=sleeps.append,
        )

    assert "发布产物校验失败" in str(excinfo.value)
    assert "artifact disk error" not in str(excinfo.value)
    assert excinfo.value.__cause__ is None
    assert sleeps == []
    assert len(calls) == 1
    assert calls[0]["stage"] == "publish"
    assert "发布产物校验失败" in str(calls[0]["reason"])


def test_git_timeout_and_oserror_are_wrapped_as_publish_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def timeout_run(*args: object, **kwargs: object) -> object:
        raise subprocess.TimeoutExpired(
            cmd=["git"], timeout=float(kwargs.get("timeout", 180))
        )

    monkeypatch.setattr(publish.subprocess, "run", timeout_run)
    with pytest.raises(PublishError) as excinfo:
        publish._git(tmp_path, ["fetch", "origin", "main"], timeout=5)
    message = str(excinfo.value)
    assert "git fetch origin main 超时" in message
    assert "5s" in message
    assert "TimeoutExpired" not in message
    assert excinfo.value.__cause__ is None

    def missing_git(*args: object, **kwargs: object) -> object:
        raise FileNotFoundError(2, "No such file or directory", "git")

    monkeypatch.setattr(publish.subprocess, "run", missing_git)
    with pytest.raises(PublishError) as excinfo:
        publish._git(tmp_path, ["status"])
    message = str(excinfo.value)
    assert "git status 无法执行" in message
    assert "TimeoutExpired" not in message
    assert not isinstance(excinfo.value, OSError)


@pytest.mark.parametrize(
    ("failure", "leak_text"),
    [
        (lambda: subprocess.TimeoutExpired(["git", "fetch"], 180), "TimeoutExpired"),
        (lambda: OSError("exec failed"), "exec failed"),
        (lambda: RuntimeError("unexpected commit bug"), "unexpected commit bug"),
    ],
    ids=["timeout", "oserror", "runtime"],
)
def test_run_publish_unexpected_commit_failure_marks_publish_and_is_clean(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: Callable[[], BaseException],
    leak_text: str,
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    calls = _record_state(monkeypatch)
    _forbid(monkeypatch, "send_feishu_text")

    def failing_git(*args: object, **kwargs: object) -> object:
        raise failure()

    monkeypatch.setattr(publish, "_git", failing_git)
    sleeps: list[float] = []

    with pytest.raises(PublishError) as excinfo:
        run_publish(
            plan=dict(PLAN),
            artifact_dir=_make_artifact(tmp_path),
            repo_root=repo,
            generate_result="success",
            env=_env(),
            now_fn=lambda: NOW_AFTER_PUBLISH,
            sleep_fn=sleeps.append,
        )

    message = str(excinfo.value)
    assert "Git 提交/推送失败" in message
    assert leak_text not in message
    assert "Traceback" not in message
    assert excinfo.value.__cause__ is None
    assert sleeps == []
    assert len(calls) == 1
    record = calls[0]
    assert record["report_id"] == "weekly:2026-12-26"
    assert record["stage"] == "publish"
    assert "Git 提交/推送失败" in str(record["reason"])
    assert leak_text not in str(record["reason"])


def test_run_publish_git_wrapped_timeout_marks_once_and_keeps_clean_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    calls = _record_state(monkeypatch)
    _forbid(monkeypatch, "send_feishu_text")

    def timeout_run(*args: object, **kwargs: object) -> object:
        raise subprocess.TimeoutExpired(cmd=["git"], timeout=180)

    monkeypatch.setattr(publish.subprocess, "run", timeout_run)
    sleeps: list[float] = []

    with pytest.raises(PublishError) as excinfo:
        run_publish(
            plan=dict(PLAN),
            artifact_dir=_make_artifact(tmp_path),
            repo_root=repo,
            generate_result="success",
            env=_env(),
            now_fn=lambda: NOW_AFTER_PUBLISH,
            sleep_fn=sleeps.append,
        )

    message = str(excinfo.value)
    assert "git status --porcelain 超时（180s）" in message
    assert "TimeoutExpired" not in message
    assert excinfo.value.__cause__ is None
    assert sleeps == []
    assert len(calls) == 1
    record = calls[0]
    assert record["report_id"] == "weekly:2026-12-26"
    assert record["stage"] == "publish"
    assert "Git 提交/推送失败" in str(record["reason"])


@pytest.mark.parametrize(
    ("failure", "expected"),
    [("timeout", "超时"), ("oserror", "无法执行")],
    ids=["timeout", "oserror"],
)
def test_commit_artifact_push_subprocess_failures_become_publish_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    expected: str,
) -> None:
    real_git = publish._git
    real_run = publish.subprocess.run
    push_calls: list[list[str]] = []

    def fake_git(repo_root: Path, args, *, timeout: float = 180):
        if args[:2] == ["fetch", "origin"]:
            return SimpleNamespace(stdout="", stderr="", returncode=0)
        if args[:2] == ["checkout", "-B"] and args[2] == "main":
            return real_git(repo_root, ["checkout", "-B", "main"], timeout=timeout)
        return real_git(repo_root, args, timeout=timeout)

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[:2] == ["git", "-C"] and "push" in cmd:
            push_calls.append(cmd)
            if failure == "timeout":
                raise subprocess.TimeoutExpired(cmd, float(kwargs.get("timeout", 180)))
            raise OSError("git binary missing")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(publish, "_git", fake_git)
    monkeypatch.setattr(publish.subprocess, "run", fake_run)
    repo = _make_repo(tmp_path)
    artifact = _make_artifact(tmp_path)

    with pytest.raises(PublishError) as excinfo:
        commit_artifact(artifact, repo, report_type="weekly", publish_date=REPORT_DATE)

    message = str(excinfo.value)
    assert "push" in message
    assert expected in message
    assert "TimeoutExpired" not in message
    assert excinfo.value.__cause__ is None
    assert len(push_calls) == 1, "push 超时/无法执行不应再进入 rebase 重试"


def test_commit_artifact_retries_push_once_after_nonzero_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_git = publish._git
    real_run = publish.subprocess.run
    push_calls: list[list[str]] = []

    def fake_git(repo_root: Path, args, *, timeout: float = 180):
        if args[:2] == ["fetch", "origin"]:
            return SimpleNamespace(stdout="", stderr="", returncode=0)
        if args[:2] == ["checkout", "-B"] and args[2] == "main":
            return real_git(repo_root, ["checkout", "-B", "main"], timeout=timeout)
        if args[:2] == ["rebase", "origin/main"]:
            return SimpleNamespace(stdout="", stderr="", returncode=0)
        return real_git(repo_root, args, timeout=timeout)

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[:2] == ["git", "-C"] and "push" in cmd:
            push_calls.append(cmd)
            if len(push_calls) == 1:
                return SimpleNamespace(returncode=1, stdout="", stderr="rejected")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(publish, "_git", fake_git)
    monkeypatch.setattr(publish.subprocess, "run", fake_run)
    repo = _make_repo(tmp_path)
    artifact = _make_artifact(tmp_path)

    result = commit_artifact(artifact, repo, report_type="weekly", publish_date=REPORT_DATE)

    assert result.commit_sha is not None and len(result.commit_sha) == 40
    assert len(push_calls) == 2


def test_copy_artifact_rejects_dangling_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    rel = "ctf-training/周报/2026-12-26.md"
    link = repo / rel
    link.parent.mkdir(parents=True)
    try:
        link.symlink_to(repo / "missing-target")
    except (OSError, NotImplementedError):
        # Windows 主机可能没有创建符号链接的权限：模拟悬挂状态
        # （exists() == False 但 is_symlink() == True），与真实悬挂链接等价；
        # Linux CI 走真实 symlink 分支。
        real_is_symlink = Path.is_symlink
        monkeypatch.setattr(
            Path,
            "is_symlink",
            lambda self: self == link or real_is_symlink(self),
        )
    assert link.is_symlink()
    assert not link.exists()
    artifact = _make_artifact(tmp_path)

    with pytest.raises(PublishError, match="符号链接"):
        publish.copy_artifact(
            artifact,
            repo,
            report_type="weekly",
            publish_date=REPORT_DATE,
            mapping=(artifact_mapping("weekly", REPORT_DATE)[0],),
        )
    assert not link.exists()
