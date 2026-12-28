"""Command-line entry points used by the briefing workflow."""

from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests

from briefing.config import ConfigError, UpdateConfig, load_update_config
from briefing.pipeline import GenerationError, generate_report
from briefing.publish import PublishError, run_publish
from briefing.schedule import ReportPlan, latest_plan, plan_for_date
from briefing.state import StateError, StateStore

DEFAULT_CONFIG = Path("config/update.toml")


class PlanError(RuntimeError):
    """The plan step cannot produce a safe action."""


def _report_md_path(repo_root: Path, report_type: str, publish_date: date) -> Path:
    directory = {"weekly": "ctf-training/周报", "daily": "ctf-training/日报"}[report_type]
    return repo_root / directory / f"{publish_date.isoformat()}.md"


def _parse_now(raw: str | None) -> datetime:
    if not raw:
        return datetime.now(UTC)
    try:
        value = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise PlanError(f"--now 不是合法 ISO 时间: {raw!r}") from exc
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value


def _env_optional_bool(name: str) -> bool | None:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return None
    if raw in {"1", "true", "yes"}:
        return True
    if raw in {"0", "false", "no"}:
        return False
    return None


def _workflow_run_url() -> str:
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    run_id = os.environ.get("GITHUB_RUN_ID", "").strip()
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com").strip()
    if repo and run_id:
        return f"{server}/{repo}/actions/runs/{run_id}"
    return ""


def _report_exists_on_main(repo: str, token: str, repo_rel_path: str) -> bool | None:
    """Return True/False for report presence on main; None when unknown."""
    url = (
        f"https://api.github.com/repos/{repo}/contents/"
        f"{quote(repo_rel_path, safe='/')}?ref=main"
    )
    try:
        response = requests.get(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "daily-news-briefing",
            },
            timeout=20,
        )
    except requests.RequestException:
        return None
    if response.status_code == 200:
        return True
    if response.status_code == 404:
        return False
    return None


def _write_github_output(values: dict[str, str]) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        for key, value in values.items():
            if "\n" in value or "\r" in value:
                raise PlanError(f"GITHUB_OUTPUT 值 {key} 不能包含换行")
            handle.write(f"{key}={value}\n")


def _plan_payload(
    *,
    cfg: UpdateConfig,
    base: ReportPlan,
    action: str,
    skip_reason: str | None,
    dry_run: bool,
    force: bool,
    existing_report: bool,
    failed_state: bool,
    now: datetime,
) -> dict[str, Any]:
    return {
        "action": action,
        "skip_reason": skip_reason,
        "report_type": base.report_type,
        "publish_date": base.publish_date.isoformat(),
        "report_id": base.report_id,
        "publish_at": base.publish_at.isoformat(),
        "start_at": base.start_at.isoformat(),
        "window_start": base.window_start.isoformat(),
        "window_end": base.window_end.isoformat(),
        "deep_dive": cfg.deep_dive,
        "dry_run": dry_run,
        "force": force,
        "enabled": cfg.enabled,
        "existing_report": existing_report,
        "failed_state": failed_state,
        "now": now.isoformat(),
    }


def command_plan(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    try:
        cfg = load_update_config(Path(args.config))
    except ConfigError as exc:
        raise PlanError(str(exc)) from None
    now = _parse_now(args.now)
    real_run = not args.dry_run
    ref = os.environ.get("GITHUB_REF", "").strip()
    if real_run and ref and ref != "refs/heads/main":
        raise PlanError("真实发布只能从 main 触发；分支运行请使用 dry_run=true")
    target: date | None = None
    if args.publish_date:
        try:
            target = date.fromisoformat(args.publish_date)
        except ValueError as exc:
            raise PlanError(f"--publish-date 必须是 YYYY-MM-DD: {args.publish_date!r}") from exc
        try:
            base = plan_for_date(cfg, target)
        except ValueError as exc:
            raise PlanError(str(exc)) from None
    else:
        try:
            base = latest_plan(now, cfg)
        except ValueError as exc:
            raise PlanError(str(exc)) from None

    if real_run and now < base.start_at:
        raise PlanError(
            f"{base.report_id} 尚未到开始生成时间 {base.start_at.isoformat()}，拒绝提前生成"
        )

    report_path = _report_md_path(repo_root, base.report_type, base.publish_date)
    existing_report = report_path.is_file()
    failed_state = False
    state_load_error: str | None = None
    if real_run and not args.force:
        repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
        token = os.environ.get("GH_TOKEN", "").strip() or os.environ.get(
            "GITHUB_TOKEN", ""
        ).strip()
        if repo and not token:
            state_load_error = "已设置 GITHUB_REPOSITORY 但缺少 GH_TOKEN/GITHUB_TOKEN"
        elif repo and token:
            try:
                state = StateStore(repo=repo, token=token).load()
            except StateError as exc:
                state_load_error = str(exc)
            else:
                failed_state = base.report_id in (state.get("failed_reports") or {})
    if state_load_error:
        raise PlanError(f"无法读取失败状态，拒绝在未知状态下自动生成: {state_load_error}")

    if not args.dry_run and not args.force and not cfg.enabled:
        action, skip_reason = "skip", "update.enabled=false"
    elif not args.dry_run and not args.force and existing_report:
        action, skip_reason = "skip", "report_exists"
    elif not args.dry_run and not args.force and failed_state:
        action, skip_reason = "skip", "failed_state"
    else:
        action, skip_reason = "generate", None

    if action == "generate":
        missing: list[str] = []
        if _env_optional_bool("HAS_MODEL_KEY") is False:
            missing.append("ANTHROPIC_AUTH_TOKEN")
        if real_run:
            if _env_optional_bool("HAS_PUSH_TOKEN") is False:
                missing.append("BRIEFING_PUSH_TOKEN")
            if _env_optional_bool("HAS_FEISHU_WEBHOOK") is False:
                missing.append("FEISHU_WEBHOOK")
        if missing:
            raise PlanError("缺少本次运行所需的 Actions secrets: " + ", ".join(missing))

    payload = _plan_payload(
        cfg=cfg,
        base=base,
        action=action,
        skip_reason=skip_reason,
        dry_run=args.dry_run,
        force=args.force,
        existing_report=existing_report,
        failed_state=failed_state,
        now=now,
    )
    compact = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    _write_github_output(
        {
            "action": action,
            "dry_run": "true" if args.dry_run else "false",
            "plan_json": compact,
        }
    )
    if args.plan_out:
        Path(args.plan_out).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    if os.environ.get("GITHUB_OUTPUT"):
        print(f"plan action={action} report_id={base.report_id} dry_run={args.dry_run}")
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _read_plan(args: argparse.Namespace) -> dict[str, Any]:
    if getattr(args, "plan_file", None):
        raw = Path(args.plan_file).read_text(encoding="utf-8")
    else:
        raw = os.environ.get("PLAN_JSON", "")
    if not raw.strip():
        raise PlanError("缺少 plan：请设置 PLAN_JSON 或传入 --plan-file")
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PlanError(f"plan 不是合法 JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise PlanError("plan 必须是 JSON 对象")
    return value


def command_generate(args: argparse.Namespace) -> int:
    plan = _read_plan(args)
    if plan.get("action") != "generate":
        print(
            f"plan action={plan.get('action')!r} ({plan.get('skip_reason')}); nothing to generate"
        )
        return 0
    result = generate_report(
        plan=plan,
        config_path=Path(args.config),
        repo_root=Path(args.repo_root).resolve(),
        out_dir=Path(args.out).resolve(),
        raw_dir=Path(args.raw_dir).resolve(),
        image=args.image or None,
    )
    print(
        json.dumps(
            {
                "report_id": result.report_id,
                "units": result.units,
                "failed_sections": list(result.failed_sections),
                "token_usage": dict(result.token_usage),
            },
            ensure_ascii=False,
        )
    )
    return 0


def command_publish(args: argparse.Namespace) -> int:
    plan = _read_plan(args)
    result = run_publish(
        plan=plan,
        artifact_dir=Path(args.artifact_dir).resolve(),
        repo_root=Path(args.repo_root).resolve(),
        generate_result=args.generate_result
        or os.environ.get("GENERATE_RESULT", "success"),
        receipt_path=Path(args.receipt).resolve() if args.receipt else None,
    )
    print(
        json.dumps(
            {
                "report_id": result.report_id,
                "commit_sha": result.commit_sha,
                "feishu_messages": result.feishu_messages,
                "waited_seconds": round(result.waited_seconds, 3),
                "state_cleared": result.state_cleared,
            },
            ensure_ascii=False,
        )
    )
    return 0


def command_mark_failed(args: argparse.Namespace) -> int:
    """Fallback marker for failures before the publish step; skips if archived."""
    plan = _read_plan(args)
    if plan.get("action") != "generate" or plan.get("dry_run") is True:
        print(
            f"plan action={plan.get('action')!r} dry_run={plan.get('dry_run')!r}; "
            "no failure marker needed"
        )
        return 0
    try:
        report_type = str(plan["report_type"])
        publish_date = date.fromisoformat(str(plan["publish_date"]))
        report_id = str(plan["report_id"])
    except (KeyError, ValueError) as exc:
        raise PlanError(f"plan 字段不完整或格式错误: {exc}") from None
    report_dir = {"weekly": "ctf-training/周报", "daily": "ctf-training/日报"}.get(
        report_type
    )
    if report_dir is None:
        raise PlanError(f"不支持的 report_type: {report_type!r}")

    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = os.environ.get("BRIEFING_PUSH_TOKEN", "").strip()
    if not repo or not token:
        raise PlanError("mark-failed 需要 GITHUB_REPOSITORY 与 BRIEFING_PUSH_TOKEN")
    report_rel = f"{report_dir}/{publish_date.isoformat()}.md"
    exists = _report_exists_on_main(repo, token, report_rel)
    if exists is True:
        print(f"{report_rel} 已存在于 main，无需失败标记")
        return 0

    stage = args.stage
    if stage is None:
        generate_result = os.environ.get("GENERATE_RESULT", "").strip()
        stage = "generate" if generate_result and generate_result != "success" else "publish"
    if stage not in {"generate", "publish"}:
        raise PlanError(f"不支持的 stage: {stage!r}")
    reason = args.reason or "工作流在生成或发布步骤失败（详见 workflow run）"
    try:
        StateStore(repo=repo, token=token).record_failure(
            report_id,
            report_type=report_type,
            publish_date=publish_date.isoformat(),
            stage=stage,
            reason=reason,
            workflow_run_url=_workflow_run_url() or None,
        )
    except StateError as exc:
        raise PlanError(f"写入失败标记失败: {exc}") from None
    print(
        f"记录失败标记 report_id={report_id} stage={stage}; "
        f"report_on_main={'unknown' if exists is None else 'false'}"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m briefing",
        description="daily-news trusted briefing automation commands",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    plan = sub.add_parser("plan", help="decide whether a report is due")
    plan.add_argument("--config", default=str(DEFAULT_CONFIG))
    plan.add_argument("--repo-root", default=".")
    plan.add_argument("--dry-run", action="store_true")
    plan.add_argument("--force", action="store_true")
    plan.add_argument("--publish-date", default=None)
    plan.add_argument("--now", default=None)
    plan.add_argument("--plan-out", default=None)
    plan.set_defaults(func=command_plan)

    generate = sub.add_parser("generate", help="run sandboxed generation + validation")
    generate.add_argument("--config", default=str(DEFAULT_CONFIG))
    generate.add_argument("--repo-root", default=".")
    generate.add_argument("--out", default="out")
    generate.add_argument("--raw-dir", default="out-raw")
    generate.add_argument("--plan-file", default=None)
    generate.add_argument("--image", default=None)
    generate.set_defaults(func=command_generate)

    publish = sub.add_parser("publish", help="wait, commit main, push Feishu")
    publish.add_argument("--repo-root", default=".")
    publish.add_argument("--artifact-dir", default="artifact")
    publish.add_argument("--plan-file", default=None)
    publish.add_argument("--generate-result", default=None)
    publish.add_argument("--receipt", default=None)
    publish.set_defaults(func=command_publish)

    mark = sub.add_parser("mark-failed", help="record a fallback failure marker")
    mark.add_argument("--plan-file", default=None)
    mark.add_argument("--stage", choices=["generate", "publish"], default=None)
    mark.add_argument("--reason", default=None)
    mark.set_defaults(func=command_mark_failed)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (PlanError, ConfigError, GenerationError, PublishError, StateError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("已中断", file=sys.stderr)
        return 130
    except Exception as exc:  # pragma: no cover - operational fallback
        print(f"未预期错误: {type(exc).__name__}: {exc}", file=sys.stderr)
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
