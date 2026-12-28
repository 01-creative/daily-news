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
        base = latest_plan(now, cfg)

    real_run = not args.dry_run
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
        if repo and token:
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
