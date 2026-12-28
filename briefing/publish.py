"""Trusted publish step: wait for the scheduled time, commit only allowed
artifacts to ``main``, send Feishu, and update the failed-report state.

The agent never runs in this module.  Every file copied from the artifact is
checked against a fixed map of repository paths; unknown files, symlinks and
secret-shaped content abort the publish before anything is committed.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from briefing.feishu import FeishuError, send_feishu_text
from briefing.secret_scan import SecretLeakError, scan_files_for_secrets
from briefing.state import StateError, StateStore

REPORT_DIRS: dict[str, str] = {"weekly": "ctf-training/周报", "daily": "ctf-training/日报"}
AUDIT_DIRS: dict[str, str] = {"weekly": "audit/weekly", "daily": "audit/daily"}

ARTIFACT_FILES: tuple[str, ...] = (
    "report.md",
    "report.json",
    "audit/tool-calls.jsonl",
    "audit/run.json",
)

#: Optional weekly artifact for the experimental long-form deep dive.  It is
#: not part of the required four files and has a date-less repository path.
DEEP_DIVE_PLAN_ARTIFACT = "deep-dive-plan.json"
DEEP_DIVE_PLAN_REPO_PATH = "content/deep-dive-plan.json"


class PublishError(RuntimeError):
    """Publish could not complete; message is safe to show in logs."""


@dataclass(frozen=True)
class ArtifactMapping:
    artifact_rel: str
    repo_rel: str


@dataclass(frozen=True)
class GitPublishResult:
    commit_sha: str | None
    changed_files: tuple[str, ...]
    message: str


@dataclass(frozen=True)
class PublishResult:
    report_id: str
    commit_sha: str | None
    feishu_messages: int
    waited_seconds: float
    state_cleared: bool
    receipt: Mapping[str, Any]


def _validate_report_type(report_type: str) -> None:
    if report_type not in REPORT_DIRS:
        raise PublishError(f"不支持的 report_type: {report_type!r}")


def artifact_mapping(report_type: str, publish_date: date) -> tuple[ArtifactMapping, ...]:
    """Fixed artifact→repository mapping; this is the publish path allowlist."""
    _validate_report_type(report_type)
    date_text = publish_date.isoformat()
    report_dir = REPORT_DIRS[report_type]
    audit_dir = AUDIT_DIRS[report_type]
    return (
        ArtifactMapping("report.md", f"{report_dir}/{date_text}.md"),
        ArtifactMapping("report.json", f"{report_dir}/json/{date_text}.json"),
        ArtifactMapping(
            "audit/tool-calls.jsonl", f"{audit_dir}/{date_text}/tool-calls.jsonl"
        ),
        ArtifactMapping("audit/run.json", f"{audit_dir}/{date_text}/run.json"),
    )


def plan_artifact_mapping(report_type: str) -> ArtifactMapping | None:
    """Optional weekly deep-dive plan mapping; ``None`` for other report types."""
    _validate_report_type(report_type)
    if report_type != "weekly":
        return None
    return ArtifactMapping(DEEP_DIVE_PLAN_ARTIFACT, DEEP_DIVE_PLAN_REPO_PATH)


def validate_artifact(
    artifact_dir: Path, *, report_type: str, publish_date: date
) -> tuple[ArtifactMapping, ...]:
    """Validate the artifact directory and return the allowed mapping.

    The four files from ``artifact_mapping`` are always required.  For weekly
    reports, ``deep-dive-plan.json`` is accepted (and appended to the returned
    mapping) when present; any other file is rejected.  Daily reports reject
    the plan file as an unknown extra.  Symlinks and path escapes are rejected.
    """
    mapping = artifact_mapping(report_type, publish_date)
    plan_mapping = plan_artifact_mapping(report_type)
    allowed = {m.artifact_rel for m in mapping}
    if plan_mapping is not None:
        allowed.add(plan_mapping.artifact_rel)
    root = artifact_dir.resolve()
    if not artifact_dir.is_dir():
        raise PublishError(f"发布产物目录不存在: {artifact_dir}")
    found: set[str] = set()
    for path in sorted(artifact_dir.rglob("*")):
        if path.is_symlink():
            raise PublishError(f"发布产物不允许符号链接: {path.name}")
        if path.is_dir():
            continue
        rel = path.relative_to(artifact_dir).as_posix()
        resolved = path.resolve()
        if not resolved.is_relative_to(root):
            raise PublishError(f"发布产物路径越界: {rel}")
        if rel not in allowed:
            raise PublishError(f"发布产物包含未知文件: {rel}")
        found.add(rel)
    expected = {m.artifact_rel for m in mapping}
    missing = sorted(expected - found)
    if missing:
        raise PublishError(f"发布产物缺少文件: {', '.join(missing)}")
    if plan_mapping is not None and plan_mapping.artifact_rel in found:
        return (*mapping, plan_mapping)
    return mapping


def wait_until_publish_time(
    publish_at: datetime,
    *,
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
    sleep_fn: Callable[[float], None] = time.sleep,
    max_wait_seconds: float = 5 * 3600,
) -> float:
    """Sleep until ``publish_at``; returns elapsed wait seconds.

    ``publish_at`` must be aware.  Used for run-ahead mode: generation finishes
    before the scheduled publish time and the trusted publisher holds the
    artifact until then.  We sleep in short chunks so injected tests can
    observe progress and a long wait remains interruptible.
    """
    if publish_at.tzinfo is None or publish_at.utcoffset() is None:
        raise PublishError("publish_at 必须带时区")
    start = now_fn()
    if start.tzinfo is None or start.utcoffset() is None:
        raise PublishError("时钟返回值必须带时区")
    remaining = (publish_at - start).total_seconds()
    if remaining <= 0:
        return 0.0
    if remaining > max_wait_seconds:
        raise PublishError(
            f"等待发布时间 {publish_at.isoformat()} 超过上限 {max_wait_seconds:.0f}s"
        )
    started = time.monotonic()
    while remaining > 0:
        sleep_for = min(remaining, 30.0)
        sleep_fn(sleep_for)
        remaining -= sleep_for
    return max(0.0, time.monotonic() - started)


def _git(
    repo_root: Path,
    args: Sequence[str],
    *,
    timeout: float = 180,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        cp = subprocess.run(
            ["git", "-C", str(repo_root), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise PublishError(f"git {' '.join(args)} 超时（{timeout:g}s）") from None
    except OSError as exc:
        raise PublishError(f"git {' '.join(args)} 无法执行: {exc}") from None
    if cp.returncode != 0:
        raise PublishError(
            f"git {' '.join(args)} 失败（exit {cp.returncode}）: "
            f"{(cp.stderr or cp.stdout).strip()[-600:]}"
        )
    return cp


def _ensure_clean(repo_root: Path, *, allow: set[str] | None = None) -> None:
    status = _git(repo_root, ["status", "--porcelain"]).stdout
    dirty = [line for line in status.splitlines() if line.strip()]
    if not dirty:
        return
    allowed = allow or set()
    unexpected = []
    for line in dirty:
        path = line[3:].strip()
        if path not in allowed:
            unexpected.append(line)
    if unexpected:
        raise PublishError(
            "发布工作区不干净，拒绝提交未预期改动: " + "; ".join(unexpected[:5])
        )


def _safe_target(repo_root: Path, repo_rel: str) -> Path:
    root = repo_root.resolve()
    target = (repo_root / repo_rel).resolve()
    if not target.is_relative_to(root):
        raise PublishError(f"目标路径越界: {repo_rel}")
    current = repo_root
    for part in Path(repo_rel).parts:
        current = current / part
        # 只看 is_symlink：悬挂符号链接 exists() 为 False，但同样必须拒绝。
        if current.is_symlink():
            raise PublishError(f"仓库目标路径包含符号链接: {repo_rel}")
    return target


def copy_artifact(
    artifact_dir: Path,
    repo_root: Path,
    *,
    report_type: str,
    publish_date: date,
    mapping: Sequence[ArtifactMapping] | None = None,
) -> list[str]:
    mapping = mapping or validate_artifact(
        artifact_dir, report_type=report_type, publish_date=publish_date
    )
    copied: list[str] = []
    for item in mapping:
        source = artifact_dir / item.artifact_rel
        target = _safe_target(repo_root, item.repo_rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(source.read_bytes())
        copied.append(item.repo_rel)
    return copied


def commit_artifact(
    artifact_dir: Path,
    repo_root: Path,
    *,
    report_type: str,
    publish_date: date,
    run_url: str | None = None,
) -> GitPublishResult:
    """Fetch main, copy the allowed files, commit and push (with one rebase retry)."""
    mapping = validate_artifact(
        artifact_dir, report_type=report_type, publish_date=publish_date
    )
    _validate_report_type(report_type)
    if not (repo_root / ".git").exists():
        raise PublishError(f"{repo_root} 不是 git 仓库")
    _ensure_clean(repo_root)
    _git(repo_root, ["fetch", "origin", "main"])
    _git(repo_root, ["checkout", "-B", "main", "origin/main"])
    _ensure_clean(repo_root)
    copied = copy_artifact(
        artifact_dir,
        repo_root,
        report_type=report_type,
        publish_date=publish_date,
        mapping=mapping,
    )
    allowed = [m.repo_rel for m in mapping]
    _git(repo_root, ["add", "--", *allowed])
    staged_raw = _git(repo_root, ["diff", "--cached", "--name-only", "-z"]).stdout
    staged = [item for item in staged_raw.split("\0") if item]
    unexpected = [item for item in staged if item not in set(allowed)]
    if unexpected:
        raise PublishError(f"暂存区含允许列表外文件: {', '.join(unexpected)}")
    if not staged:
        return GitPublishResult(
            commit_sha=None,
            changed_files=(),
            message="no changes",
        )
    subject = f"report({report_type}): {publish_date.isoformat()}"
    body_lines = ["Automated briefing publication."]
    if run_url:
        body_lines.append(f"Run: {run_url}")
    _git(
        repo_root,
        [
            "-c",
            "user.name=daily-news-bot",
            "-c",
            "user.email=41898282+github-actions[bot]@users.noreply.github.com",
            "commit",
            "-m",
            subject,
            "-m",
            "\n".join(body_lines),
        ],
    )
    push_error: PublishError | None = None
    for attempt in range(2):
        try:
            cp = subprocess.run(
                ["git", "-C", str(repo_root), "push", "origin", "HEAD:main"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise PublishError("git push 超时（180s）") from None
        except OSError as exc:
            raise PublishError(f"git push 无法执行: {exc}") from None
        if cp.returncode == 0:
            push_error = None
            break
        push_error = PublishError(
            f"git push 失败（exit {cp.returncode}）: "
            f"{(cp.stderr or cp.stdout).strip()[-600:]}"
        )
        if attempt == 0:
            try:
                _git(repo_root, ["fetch", "origin", "main"])
                _git(repo_root, ["rebase", "origin/main"])
            except PublishError:
                try:
                    subprocess.run(
                        ["git", "-C", str(repo_root), "rebase", "--abort"],
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=60,
                    )
                except (subprocess.TimeoutExpired, OSError):
                    pass  # 清理失败不覆盖原始 git 错误
                raise
    if push_error is not None:
        raise push_error
    sha = _git(repo_root, ["rev-parse", "HEAD"]).stdout.strip()
    return GitPublishResult(
        commit_sha=sha,
        changed_files=tuple(copied),
        message=subject,
    )


def _gha_env(env: Mapping[str, str]) -> tuple[str, str, str, str]:
    token = env.get("BRIEFING_PUSH_TOKEN", "").strip()
    repo = env.get("GITHUB_REPOSITORY", "").strip()
    run_id = env.get("GITHUB_RUN_ID", "").strip()
    server = env.get("GITHUB_SERVER_URL", "https://github.com").strip()
    run_url = f"{server}/{repo}/actions/runs/{run_id}" if repo and run_id else ""
    return token, repo, run_url, env.get("FEISHU_WEBHOOK", "").strip()


def _plan_basics(plan: Mapping[str, Any]) -> tuple[str, date, datetime, str]:
    try:
        report_type = str(plan["report_type"])
        publish_date = date.fromisoformat(str(plan["publish_date"]))
        publish_at = datetime.fromisoformat(str(plan["publish_at"]))
        report_id = str(plan["report_id"])
    except (KeyError, ValueError) as exc:
        raise PublishError(f"plan 字段不完整或格式错误: {exc}") from None
    if publish_at.tzinfo is None:
        raise PublishError("plan.publish_at 必须带时区")
    _validate_report_type(report_type)
    return report_type, publish_date, publish_at, report_id


def _mark_failed(
    *,
    env: Mapping[str, str],
    report_type: str,
    publish_date: date,
    report_id: str,
    stage: str,
    reason: str,
    run_url: str,
) -> bool:
    token, repo, _, _ = _gha_env(env)
    if not token or not repo:
        return False
    try:
        StateStore(repo=repo, token=token).record_failure(
            report_id,
            report_type=report_type,
            publish_date=publish_date.isoformat(),
            stage=stage,
            reason=reason,
            workflow_run_url=run_url or None,
        )
    except StateError:
        return False
    return True


def _write_receipt(path: Path | None, receipt: Mapping[str, Any]) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def run_publish(
    *,
    plan: Mapping[str, Any],
    artifact_dir: Path,
    repo_root: Path,
    generate_result: str,
    receipt_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
    sleep_fn: Callable[[float], None] = time.sleep,
) -> PublishResult:
    """Execute the publish job.  Raises PublishError on any unrecoverable failure."""
    env = env if env is not None else os.environ
    if plan.get("action") != "generate":
        raise PublishError(
            f"plan.action 必须为 'generate' 才能发布（实际为 {plan.get('action')!r}）"
        )
    report_type, publish_date, publish_at, report_id = _plan_basics(plan)
    if plan.get("dry_run") is True:
        raise PublishError("dry-run 不应进入发布步骤")
    token, repo, run_url, webhook = _gha_env(env)

    def mark_publish_failure(reason: str) -> bool:
        return _mark_failed(
            env=env,
            report_type=report_type,
            publish_date=publish_date,
            report_id=report_id,
            stage="publish",
            reason=reason,
            run_url=run_url,
        )

    if generate_result != "success":
        marked = _mark_failed(
            env=env,
            report_type=report_type,
            publish_date=publish_date,
            report_id=report_id,
            stage="generate",
            reason="生成/校验失败或未产出可发布内容（详见 workflow run）",
            run_url=run_url,
        )
        suffix = "并已记录失败标记" if marked else "（未能记录失败标记）"
        raise PublishError(f"生成阶段失败，未发布{suffix}")
    if not webhook:
        # 现在还有 token+repo 可写状态，先记录再抛错；finalizer 仍会兜底。
        mark_publish_failure("未配置 FEISHU_WEBHOOK（发布配置缺失）")
        raise PublishError("未配置 FEISHU_WEBHOOK")
    if not token or not repo:
        # 缺 GitHub 凭据/仓库时无法写状态（_mark_failed 也依赖二者）；finalizer 兜底。
        raise PublishError("缺少 BRIEFING_PUSH_TOKEN 或 GITHUB_REPOSITORY")

    # 先校验产物并扫描密钥，再等待发布时间：无效产物应尽快失败并立即记录失败状态。
    try:
        mapping = validate_artifact(
            artifact_dir, report_type=report_type, publish_date=publish_date
        )
        scan_files_for_secrets(
            (artifact_dir / item.artifact_rel for item in mapping),
            exact_values=(token, webhook),
        )
    except SecretLeakError:
        mark_publish_failure("发布前密钥扫描失败（详见 workflow run）")
        raise PublishError("发布前密钥扫描失败，已中止且未提交") from None
    except PublishError:
        mark_publish_failure("发布产物校验失败（详见 workflow run）")
        raise
    except Exception:
        mark_publish_failure("发布产物校验失败（详见 workflow run）")
        raise PublishError("发布产物校验失败，已中止且未提交") from None

    waited = wait_until_publish_time(publish_at, now_fn=now_fn, sleep_fn=sleep_fn)

    try:
        git_result = commit_artifact(
            artifact_dir,
            repo_root,
            report_type=report_type,
            publish_date=publish_date,
            run_url=run_url or None,
        )
    except Exception as exc:
        mark_publish_failure("Git 提交/推送失败（详见 workflow run）")
        if isinstance(exc, PublishError):
            raise
        raise PublishError("Git 提交/推送失败，已中止且未发布") from None

    markdown = (artifact_dir / "report.md").read_text(encoding="utf-8")
    try:
        feishu_messages = send_feishu_text(webhook, markdown)
    except FeishuError as exc:
        raise PublishError(
            f"报告已提交 main（{git_result.commit_sha or '无新提交'}），但飞书推送失败: {exc}"
        ) from None

    state_cleared = False
    try:
        StateStore(repo=repo, token=token).clear_failure(report_id)
        state_cleared = True
    except StateError:
        state_cleared = False

    receipt = {
        "schema_version": 1,
        "report_id": report_id,
        "report_type": report_type,
        "publish_date": publish_date.isoformat(),
        "publish_at": publish_at.isoformat(),
        "commit_sha": git_result.commit_sha,
        "changed_files": list(git_result.changed_files),
        "feishu_messages": feishu_messages,
        "waited_seconds": round(waited, 3),
        "state_cleared": state_cleared,
        "workflow_run_url": run_url or None,
        "finished_at": now_fn().astimezone(UTC).isoformat(),
    }
    _write_receipt(receipt_path, receipt)
    return PublishResult(
        report_id=report_id,
        commit_sha=git_result.commit_sha,
        feishu_messages=feishu_messages,
        waited_seconds=waited,
        state_cleared=state_cleared,
        receipt=receipt,
    )
