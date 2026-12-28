"""Trusted generation pipeline: prompt, sandboxed agent, validation, at most one
targeted repair, deterministic rendering and audit output.

The model never writes repository files.  This module only takes the agent's
final JSON answer, validates it, optionally performs one repair, and renders the
accepted sections.  Failed sections are published as explicit "暂缺"
placeholders unless every main section failed (then nothing is published).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from briefing import schemas
from briefing.claude import evidence_urls, extract_json_object, summarize_tool_call
from briefing.config import UpdateConfig, load_update_config
from briefing.deep_dive import MAX_UNITS as DEEP_DIVE_MAX_UNITS
from briefing.deep_dive import (
    MIN_REMAINING_TOKENS,
    DeepDiveError,
    build_deep_dive_prompt,
    has_published_for_date,
    load_plan,
    plan_content_changed,
    previous_deep_dive_segments,
    validate_deep_dive_output,
)
from briefing.deep_dive import MIN_UNITS as DEEP_DIVE_MIN_UNITS
from briefing.prompts import build_prompt, build_repair_prompt, prompt_sha256
from briefing.render import render_report
from briefing.sandbox import Sandbox, SandboxError, default_agent_timeout, default_image
from briefing.secret_scan import SecretLeakError, scan_files_for_secrets
from briefing.text import count_units
from briefing.validate import ValidationResult, validate_report

REPORT_DIRS: dict[str, str] = {"weekly": "ctf-training/周报", "daily": "ctf-training/日报"}
UNIT_LIMIT = 5000
MAIN_TIMEOUT_DEFAULT = 2400
REPAIR_TIMEOUT_DEFAULT = 1500
MAX_PROMPT_ERRORS = 60


class GenerationError(RuntimeError):
    """Generation/validation failed; message is safe to log (no secrets)."""


@dataclass(frozen=True)
class GenerationResult:
    report_id: str
    report_type: str
    publish_date: str
    failed_sections: tuple[str, ...]
    units: int
    report_markdown: str
    stored_report: Mapping[str, Any]
    attempts: tuple[Mapping[str, Any], ...]
    token_usage: Mapping[str, Any]


def _env_int(name: str, default: int, *, minimum: int = 60, maximum: int = 3000) -> int:
    raw = os.environ.get(name, "")
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(minimum, min(value, maximum))


def _iso_aware(value: object, label: str) -> datetime:
    if not isinstance(value, str):
        raise GenerationError(f"plan.{label} 必须是 ISO 时间字符串")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise GenerationError(f"plan.{label} 无法解析: {value!r}") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise GenerationError(f"plan.{label} 必须带时区")
    return parsed


def _plan_context(plan: Mapping[str, Any]) -> dict[str, Any]:
    try:
        report_type = str(plan["report_type"])
        publish_date = date.fromisoformat(str(plan["publish_date"]))
        report_id = str(plan["report_id"])
        publish_at = _iso_aware(plan.get("publish_at"), "publish_at")
        window_start = _iso_aware(plan.get("window_start"), "window_start")
        window_end = _iso_aware(plan.get("window_end"), "window_end")
    except KeyError as exc:
        raise GenerationError(f"plan 缺少字段: {exc}") from None
    if report_type not in REPORT_DIRS:
        raise GenerationError(f"不支持的 report_type: {report_type!r}")
    if window_start > window_end:
        raise GenerationError("plan.window_start 不能晚于 window_end")
    return {
        "report_type": report_type,
        "publish_date": publish_date,
        "report_id": report_id,
        "publish_at": publish_at,
        "window_start": window_start,
        "window_end": window_end,
        "dry_run": bool(plan.get("dry_run", False)),
        "deep_dive": bool(plan.get("deep_dive", False)),
    }


def load_previous_reports(
    repo_root: Path,
    *,
    report_type: str,
    publish_date: date,
) -> list[tuple[str, str]]:
    """Return prior reports for the prompt/validator, oldest first.

    Weekly: the single previous issue; daily: up to the last three issues.
    Reports on/after the target date are excluded so reruns do not self-compare.
    """
    if report_type not in REPORT_DIRS:
        raise GenerationError(f"不支持的 report_type: {report_type!r}")
    directory = repo_root / REPORT_DIRS[report_type]
    candidates: list[tuple[date, Path]] = []
    if directory.is_dir():
        for path in directory.glob("*.md"):
            try:
                report_date = date.fromisoformat(path.stem)
            except ValueError:
                continue
            if report_date < publish_date:
                candidates.append((report_date, path))
    candidates.sort(key=lambda item: item[0], reverse=True)
    limit = 1 if report_type == "weekly" else 3
    selected = sorted(candidates[:limit], key=lambda item: item[0])
    return [
        (report_date.isoformat(), path.read_text(encoding="utf-8"))
        for report_date, path in selected
    ]


def _envelope_field_valid(field: str, value: object) -> bool:
    validator = Draft202012Validator(schemas.ENVELOPE_SCHEMAS[field])
    return validator.is_valid(value)


def _validation_summary(result: ValidationResult | None) -> dict[str, Any] | None:
    if result is None:
        return None
    return {
        "ok": result.ok,
        "global_errors": list(result.global_errors),
        "sections": {
            name: {
                "ok": section.ok,
                "item_count": section.item_count,
                "errors": list(section.errors),
            }
            for name, section in result.sections.items()
        },
    }


def _errors_for_sections(
    results: Sequence[ValidationResult | None],
) -> dict[str, list[str]]:
    errors: dict[str, list[str]] = {}
    for result in results:
        if result is None:
            continue
        for name, section in result.sections.items():
            if not section.ok:
                errors[name] = list(section.errors)
    return errors


def _build_stored_report(
    raw: Mapping[str, Any] | None,
    validation: ValidationResult | None,
    context: Mapping[str, Any],
    *,
    summary: str | None,
    extended: bool | None,
    judgment_failed: bool,
    section_errors: Mapping[str, Sequence[str]],
) -> dict[str, Any]:
    report_type = context["report_type"]
    now = datetime.now(UTC).isoformat()
    sections: dict[str, Any] = {}
    for name in schemas.MAIN_SECTIONS[report_type]:
        payload = raw.get(name) if isinstance(raw, Mapping) else None
        section_ok = (
            validation is not None
            and name in validation.sections
            and validation.sections[name].ok
            and isinstance(payload, Mapping)
        )
        if section_ok:
            sections[name] = {
                "status": "ok",
                "items": list(payload.get("items", [])),
                "empty_note": payload.get("empty_note"),
            }
        else:
            sections[name] = {
                "status": "failed",
                "items": [],
                "empty_note": None,
                "errors": list(section_errors.get(name, ())),
            }
    if report_type == "weekly":
        judgment = raw.get("judgment") if isinstance(raw, Mapping) else None
        judgment_ok = (
            validation is not None
            and schemas.JUDGMENT_SECTION in validation.sections
            and validation.sections[schemas.JUDGMENT_SECTION].ok
        )
        if (
            judgment_ok
            and isinstance(judgment, Mapping)
            and isinstance(judgment.get("text"), str)
            and judgment["text"].strip()
        ):
            sections[schemas.JUDGMENT_SECTION] = {
                "status": "ok",
                "text": judgment["text"],
            }
        elif judgment_failed:
            sections[schemas.JUDGMENT_SECTION] = {
                "status": "failed",
                "text": "",
                "errors": list(section_errors.get(schemas.JUDGMENT_SECTION, ())),
            }
        else:
            sections[schemas.JUDGMENT_SECTION] = {"status": "skipped", "text": ""}

    stored: dict[str, Any] = {
        "schema_version": 1,
        "report_type": report_type,
        "publish_date": context["publish_date"].isoformat(),
        "window": {
            "start": context["window_start"].isoformat(),
            "end": context["window_end"].isoformat(),
        },
        "sections": sections,
        "generated_at": now,
        "deep_dive": None,
    }
    if report_type == "daily":
        if isinstance(summary, str) and summary:
            stored["summary"] = summary
        if isinstance(extended, bool):
            stored["extended"] = extended
    return stored


def _render_main(stored: Mapping[str, Any]) -> str:
    return render_report({**stored, "deep_dive": None})


def _repair_errors(
    *,
    report_type: str,
    initial_parse_failed: bool,
    initial_result: ValidationResult | None,
    initial_units: int | None,
) -> list[str]:
    errors: list[str] = []
    if initial_parse_failed:
        errors.append("上一轮最终回答无法解析为合法 JSON 对象；请只输出一个 JSON 对象。")
    if initial_result is not None:
        errors.extend(initial_result.global_errors)
        for name in schemas.SECTION_ORDER[report_type]:
            section = initial_result.sections.get(name)
            if section is not None and not section.ok:
                errors.extend(section.errors)
    if initial_units is not None and initial_units > UNIT_LIMIT:
        errors.append(
            f"当前渲染后的正文为 {initial_units} units，超过 {UNIT_LIMIT} units 上限；"
            "请在不丢失关键事实和来源的前提下压缩，并保证修复后仍不超过上限。"
        )
    unique: list[str] = []
    seen: set[str] = set()
    for error in errors:
        text = str(error).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        unique.append(text[:800])
        if len(unique) >= MAX_PROMPT_ERRORS:
            break
    return unique


def _attempt_meta(
    *,
    run: Any,
    phase: str,
    kind: str,
    outcome: str,
) -> dict[str, Any]:
    session = run.session
    return {
        "phase": phase,
        "kind": kind,
        "outcome": outcome,
        "exit_code": run.exit_code,
        "timed_out": run.timed_out,
        "duration_seconds": round(run.duration_seconds, 3),
        "usage_delta": run.usage_delta,
        "requests_delta": run.usage_requests_delta,
        "usage_total": run.usage_total,
        "is_error": session.is_error if session is not None else None,
        "has_result": session.has_result if session is not None else None,
        "num_turns": session.num_turns if session is not None else None,
        "tool_calls": len(session.tool_calls) if session is not None else 0,
        "parse_errors": session.parse_errors if session is not None else 0,
        "cli_version": session.cli_version if session is not None else None,
        "model": session.model if session is not None else None,
        "error": run.error,
    }


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _workflow_info(env: Mapping[str, str]) -> dict[str, str]:
    repo = env.get("GITHUB_REPOSITORY", "")
    run_id = env.get("GITHUB_RUN_ID", "")
    server = env.get("GITHUB_SERVER_URL", "https://github.com")
    if repo and run_id:
        return {
            "repo": repo,
            "run_id": run_id,
            "run_url": f"{server}/{repo}/actions/runs/{run_id}",
        }
    return {}


def _tool_log_entries(runs: Sequence[tuple[str, Any]]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for phase, run in runs:
        session = run.session
        if session is None:
            continue
        for index, call in enumerate(session.tool_calls, start=1):
            item = {"phase": phase, "call_index": index}
            item.update(summarize_tool_call(call))
            entries.append(item)
    return entries


def _nonneg_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _main_usage_totals(
    usage_snapshot: Mapping[str, Any], runs: Sequence[tuple[str, Any]]
) -> tuple[int | None, int | None]:
    """Main/repair token totals with fallback to the latest run when /usage lagged."""
    snapshot_total = _nonneg_int(usage_snapshot.get("total_tokens"))
    snapshot_requests = _nonneg_int(usage_snapshot.get("requests"))
    run_totals = [
        _nonneg_int(getattr(run, "usage_total", None))
        for phase, run in runs
        if phase in ("main", "repair")
    ]
    run_requests = [
        _nonneg_int(getattr(run, "usage_requests_delta", None))
        for phase, run in runs
        if phase in ("main", "repair")
    ]
    known_totals = [value for value in [snapshot_total, *run_totals] if value is not None]
    total = max(known_totals) if known_totals else None
    request_sum = sum(value for value in run_requests if value is not None)
    # Snapshot may lag a repair; run deltas are the freshest lower bound.
    if snapshot_requests is not None:
        requests = max(snapshot_requests, request_sum)
    elif run_requests and any(value is not None for value in run_requests):
        requests = request_sum
    else:
        requests = None
    return total, requests


def _run_deep_dive(
    *,
    context: Mapping[str, Any],
    cfg: UpdateConfig,
    repo_root: Path,
    raw_dir: Path,
    image_name: str,
    api_key: str,
    model: str,
    main_usage: Mapping[str, Any],
    runs: list[tuple[str, Any]],
    attempts: list[dict[str, Any]],
    evidence: set[str],
) -> dict[str, Any]:
    """Run the optional long-form call in a second sandbox sharing the budget.

    Any failure skips only the deep dive; the main report is already accepted.
    """
    result: dict[str, Any] = {
        "status": "skipped",
        "skip_reason": None,
        "archive": None,
        "plan": None,
        "plan_changed": False,
        "units": None,
        "usage": {},
        "prompt_sha256": None,
        "remaining_before": None,
        "usage_attempted": False,
    }
    publish_date = context["publish_date"]
    try:
        previous_plan = load_plan(repo_root, publish_date=publish_date)
    except DeepDiveError as exc:
        result["skip_reason"] = f"深读计划读取/校验失败: {exc}"
        return result
    if has_published_for_date(previous_plan, publish_date):
        result["skip_reason"] = "本周已发布过长篇解读（重跑跳过）"
        return result
    main_total, _main_requests = _main_usage_totals(main_usage, runs)
    if main_total is None:
        result["skip_reason"] = "无法确认主报告 token 用量，跳过长篇解读"
        return result
    remaining = cfg.max_tokens - main_total
    result["remaining_before"] = remaining
    if remaining < MIN_REMAINING_TOKENS:
        result["skip_reason"] = (
            f"token 预算不足（剩余 {max(remaining, 0)}，低于 {MIN_REMAINING_TOKENS}）"
        )
        return result
    try:
        previous_segments = previous_deep_dive_segments(repo_root, publish_date=publish_date)
        prompt = build_deep_dive_prompt(
            plan=previous_plan,
            previous_segments=previous_segments,
            publish_at=context["publish_at"],
            window_start=context["window_start"],
            window_end=context["window_end"],
            timezone=cfg.timezone,
        )
    except DeepDiveError as exc:
        result["skip_reason"] = f"深读提示词构建失败: {exc}"
        return result
    result["prompt_sha256"] = prompt_sha256(prompt)
    deep_timeout = _env_int(
        "BRIEFING_DEEP_DIVE_TIMEOUT_SECONDS", 600, minimum=120, maximum=1200
    )
    deep_usage: dict[str, Any] = {}
    run = None
    sandbox_error: str | None = None
    try:
        result["usage_attempted"] = True
        with Sandbox(
            image=image_name,
            run_dir=raw_dir,
            api_key=api_key,
            max_tokens=remaining,
            model=model,
            agent_timeout_seconds=deep_timeout,
        ) as deep_sandbox:
            try:
                run = deep_sandbox.run_agent(
                    phase="deep_dive",
                    prompt=prompt,
                    timeout_seconds=deep_timeout,
                )
            finally:
                try:
                    deep_usage = deep_sandbox.usage()
                except SandboxError:
                    pass
    except Exception as exc:  # keep main publishable on any transport failure
        sandbox_error = type(exc).__name__
    if run is not None:
        # /usage can fail/lag after an agent run; the run's own totals are the
        # fresh lower bound.  If neither is usable, keep usage unknown rather
        # than reporting main-only totals as actual.
        if _nonneg_int(deep_usage.get("total_tokens")) is None:
            fallback_total = _nonneg_int(getattr(run, "usage_total", None))
            fallback_requests = _nonneg_int(
                getattr(run, "usage_requests_delta", None)
            )
            if fallback_total is not None:
                deep_usage = {
                    "total_tokens": fallback_total,
                    "requests": fallback_requests,
                }
        elif _nonneg_int(deep_usage.get("requests")) is None:
            fallback_requests = _nonneg_int(
                getattr(run, "usage_requests_delta", None)
            )
            if fallback_requests is not None:
                deep_usage = {**deep_usage, "requests": fallback_requests}
    result["usage"] = deep_usage
    if sandbox_error is not None:
        result["skip_reason"] = f"深读沙箱失败（{sandbox_error}）"
        return result
    if run is None:
        result["skip_reason"] = "深读代理未返回结果"
        return result
    runs.append(("deep_dive", run))
    session = run.session
    if session is None:
        result["skip_reason"] = "深读代理没有可解析的会话"
        return result
    evidence.update(evidence_urls(session))
    result_text = session.result_text or ""
    outcome = "ok"
    if run.timed_out:
        outcome = "timeout"
    elif session.is_error:
        outcome = "agent_error"
    elif not session.has_result or not result_text.strip():
        outcome = "no_result"
    elif extract_json_object(result_text) is None:
        outcome = "parse_error"
    attempts.append(
        _attempt_meta(run=run, phase="deep_dive", kind="deep_dive", outcome=outcome)
    )
    if outcome != "ok":
        result["skip_reason"] = f"深读代理调用失败（{outcome}）"
        return result
    payload = extract_json_object(result_text)
    try:
        archive, new_plan, skip_reason = validate_deep_dive_output(
            payload,
            previous_plan=previous_plan,
            publish_date=publish_date,
            evidence_urls=evidence,
        )
    except DeepDiveError as exc:
        result["skip_reason"] = f"深读校验失败: {exc}"
        return result
    plan_changed = plan_content_changed(previous_plan, new_plan)
    result["plan"] = new_plan
    result["plan_changed"] = plan_changed
    if archive is None:
        result["skip_reason"] = skip_reason
        return result
    result["status"] = "published"
    result["archive"] = archive
    result["units"] = archive["units"]
    return result


def _cleanup_on_leak(out_dir: Path, raw_dir: Path, repo_root: Path) -> None:
    """Remove generated raw/output dirs after a leak, never repo root/ancestors."""
    protected = {repo_root.resolve(), Path.cwd().resolve()}
    protected.update(path.parents for path in list(protected))
    for path in (out_dir, raw_dir):
        resolved = path.resolve()
        if resolved in protected or resolved == Path(resolved.anchor):
            continue
        shutil.rmtree(resolved, ignore_errors=True)


def generate_report(
    *,
    plan: Mapping[str, Any],
    config_path: Path,
    repo_root: Path,
    out_dir: Path,
    raw_dir: Path,
    image: str | None = None,
    env: Mapping[str, str] | None = None,
) -> GenerationResult:
    """Run one generation; writes ``out_dir`` and raises GenerationError on failure."""
    env = env if env is not None else os.environ
    context = _plan_context(plan)
    report_type = context["report_type"]
    publish_date = context["publish_date"]
    report_id = context["report_id"]
    try:
        cfg: UpdateConfig = load_update_config(config_path)
    except Exception as exc:
        raise GenerationError(f"配置错误: {exc}") from None
    # The repo config is the only enable switch.  A stale plan payload (from a
    # run started before the config changed, or a manually supplied plan file)
    # must not trigger the second model call.
    deep_dive_enabled = bool(cfg.deep_dive)
    if deep_dive_enabled and report_type != "weekly":
        raise GenerationError("长篇解读（experimental.deep_dive）仅支持周报")
    api_key = env.get("ANTHROPIC_AUTH_TOKEN", "").strip()
    if not api_key:
        raise GenerationError("未提供 ANTHROPIC_AUTH_TOKEN")
    model = env.get("BRIEFING_MODEL", "deepseek-v4-flash").strip() or "deepseek-v4-flash"
    image_name = image or default_image()

    out_dir = Path(out_dir)
    raw_dir = Path(raw_dir)
    resolved_repo = Path(repo_root).resolve()
    for label, path in (("out_dir", out_dir), ("raw_dir", raw_dir)):
        resolved_path = path.resolve()
        if resolved_path == resolved_repo or resolved_repo.is_relative_to(resolved_path):
            raise GenerationError(f"{label} 不能是仓库根目录或其上级目录")
    out_dir = out_dir.resolve()
    raw_dir = raw_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    raw_dir.mkdir(parents=True, exist_ok=True)

    previous = load_previous_reports(
        repo_root, report_type=report_type, publish_date=publish_date
    )
    previous_texts = [text for _, text in previous]
    base_prompt = build_prompt(
        report_type,
        publish_at=context["publish_at"],
        window_start=context["window_start"],
        window_end=context["window_end"],
        timezone=cfg.timezone,
        previous_reports=previous,
    )
    prompt_hash = prompt_sha256(base_prompt)
    main_timeout = _env_int(
        "BRIEFING_MAIN_TIMEOUT_SECONDS", MAIN_TIMEOUT_DEFAULT
    ) or default_agent_timeout()
    repair_timeout = _env_int("BRIEFING_REPAIR_TIMEOUT_SECONDS", REPAIR_TIMEOUT_DEFAULT)

    attempts: list[dict[str, Any]] = []
    runs: list[tuple[str, Any]] = []
    initial_raw: dict[str, Any] | None = None
    repair_raw: dict[str, Any] | None = None
    initial_result: ValidationResult | None = None
    repair_result: ValidationResult | None = None
    initial_units: int | None = None
    initial_errors: list[str] = []
    repair_errors: list[str] = []
    initial_bad_fields: set[str] = set()
    repair_bad_fields: set[str] = set()
    repair_skipped_reason: str | None = None
    repair_attempted = False
    repair_prompt_hash: str | None = None
    evidence: set[str] = set()
    judgment_failed = False
    usage_snapshot: dict[str, Any] = {}

    with Sandbox(
        image=image_name,
        run_dir=raw_dir,
        api_key=api_key,
        max_tokens=cfg.max_tokens,
        model=model,
        agent_timeout_seconds=main_timeout,
    ) as sandbox:
        main_run = sandbox.run_agent(
            phase="main",
            prompt=base_prompt,
            timeout_seconds=main_timeout,
        )
        runs.append(("main", main_run))
        session = main_run.session
        evidence.update(evidence_urls(session))
        result_text = session.result_text or ""
        main_outcome = "ok"
        if main_run.timed_out:
            main_outcome = "timeout"
        elif session.is_error:
            main_outcome = "agent_error"
        elif not session.has_result or not result_text.strip():
            main_outcome = "no_result"
        attempts.append(
            _attempt_meta(run=main_run, phase="main", kind="initial", outcome=main_outcome)
        )
        if main_outcome != "ok":
            raise GenerationError(
                f"主代理调用失败（{main_outcome}）；stderr 末尾: {main_run.stderr_tail[-500:]}"
            )

        initial_raw = extract_json_object(result_text)
        initial_units = None
        initial_parse_failed = initial_raw is None
        if initial_parse_failed:
            initial_errors = ["上一轮最终回答无法解析为合法 JSON 对象。"]
        else:
            initial_result = validate_report(
                initial_raw,
                report_type=report_type,
                window_start=context["window_start"],
                window_end=context["window_end"],
                evidence_urls=evidence,
                previous_reports=previous_texts,
            )
            initial_bad_fields = {
                field
                for field in schemas.DAILY_OPTIONAL_FIELDS
                if any(
                    error.startswith(field) for error in initial_result.global_errors
                )
            }
            initial_errors = _repair_errors(
                report_type=report_type,
                initial_parse_failed=False,
                initial_result=initial_result,
                initial_units=None,
            )
            initial_summary = (
                initial_raw.get("summary")
                if report_type == "daily"
                and _envelope_field_valid("summary", initial_raw.get("summary"))
                and "summary" not in initial_bad_fields
                else None
            )
            initial_extended = (
                initial_raw.get("extended")
                if report_type == "daily"
                and _envelope_field_valid("extended", initial_raw.get("extended"))
                and "extended" not in initial_bad_fields
                else None
            )
            initial_j_ok = (
                schemas.JUDGMENT_SECTION in initial_result.sections
                and initial_result.sections[schemas.JUDGMENT_SECTION].ok
            )
            projected = _build_stored_report(
                initial_raw,
                initial_result,
                context,
                summary=initial_summary if isinstance(initial_summary, str) else None,
                extended=initial_extended if isinstance(initial_extended, bool) else None,
                judgment_failed=(report_type == "weekly" and not initial_j_ok),
                section_errors=_errors_for_sections([initial_result]),
            )
            initial_units = count_units(_render_main(projected))
            if initial_units > UNIT_LIMIT:
                initial_errors.append(
                    f"当前渲染后的正文为 {initial_units} units，超过 {UNIT_LIMIT} units 上限；"
                    "请在不丢失关键事实和来源的前提下压缩，并保证修复后仍不超过上限。"
                )
            initial_errors = list(dict.fromkeys(initial_errors))

        need_repair = initial_parse_failed or bool(initial_errors)
        if need_repair:
            usage = sandbox.usage()
            usage_snapshot = usage
            if usage.get("exhausted") or int(usage.get("total_tokens", 0)) >= cfg.max_tokens:
                repair_skipped_reason = "token 预算已用尽"
            else:
                repair_attempted = True
                previous_output = (
                    json.dumps(initial_raw, ensure_ascii=False, indent=2)
                    if initial_raw is not None
                    else result_text
                )
                repair_prompt = build_repair_prompt(
                    base_prompt,
                    previous_output=previous_output,
                    errors=initial_errors,
                )
                repair_prompt_hash = prompt_sha256(repair_prompt)
                repair_run = sandbox.run_agent(
                    phase="repair",
                    prompt=repair_prompt,
                    timeout_seconds=repair_timeout,
                )
                runs.append(("repair", repair_run))
                evidence.update(evidence_urls(repair_run.session))
                repair_text = repair_run.session.result_text or ""
                repair_outcome = "ok"
                if repair_run.timed_out:
                    repair_outcome = "timeout"
                elif repair_run.session.is_error:
                    repair_outcome = "agent_error"
                elif not repair_run.session.has_result or not repair_text.strip():
                    repair_outcome = "no_result"
                elif extract_json_object(repair_text) is None:
                    repair_outcome = "parse_error"
                if repair_outcome == "ok":
                    repair_raw = extract_json_object(repair_text)
                attempts.append(
                    _attempt_meta(
                        run=repair_run,
                        phase="repair",
                        kind="repair",
                        outcome=repair_outcome,
                    )
                )
                if repair_outcome == "ok" and repair_raw is not None:
                    repair_result = validate_report(
                        repair_raw,
                        report_type=report_type,
                        window_start=context["window_start"],
                        window_end=context["window_end"],
                        evidence_urls=evidence,
                        previous_reports=previous_texts,
                    )
                    repair_bad_fields = {
                        field
                        for field in schemas.DAILY_OPTIONAL_FIELDS
                        if any(
                            error.startswith(field)
                            for error in repair_result.global_errors
                        )
                    }
                    repair_errors = _repair_errors(
                        report_type=report_type,
                        initial_parse_failed=False,
                        initial_result=repair_result,
                        initial_units=None,
                    )
                else:
                    repair_errors = [f"打回重写未成功（{repair_outcome}）。"]
        else:
            repair_skipped_reason = "无需打回"

        try:
            usage_snapshot = sandbox.usage()
        except SandboxError:
            pass

    # ---- merge accepted sections: keep initial valid ones, take repaired ones ----
    chosen: dict[str, Any] = {}
    for name in schemas.MAIN_SECTIONS[report_type]:
        init_ok = (
            initial_result is not None
            and name in initial_result.sections
            and initial_result.sections[name].ok
            and initial_raw is not None
            and name in initial_raw
        )
        rep_ok = (
            repair_result is not None
            and name in repair_result.sections
            and repair_result.sections[name].ok
            and repair_raw is not None
            and name in repair_raw
        )
        if init_ok:
            chosen[name] = initial_raw[name]
        elif rep_ok:
            chosen[name] = repair_raw[name]

    if report_type == "weekly":
        init_j_ok = (
            initial_result is not None
            and schemas.JUDGMENT_SECTION in initial_result.sections
            and initial_result.sections[schemas.JUDGMENT_SECTION].ok
        )
        rep_j_ok = (
            repair_result is not None
            and schemas.JUDGMENT_SECTION in repair_result.sections
            and repair_result.sections[schemas.JUDGMENT_SECTION].ok
        )
        if init_j_ok and initial_raw is not None and "judgment" in initial_raw:
            chosen["judgment"] = initial_raw.get("judgment")
        elif rep_j_ok and repair_raw is not None and "judgment" in repair_raw:
            chosen["judgment"] = repair_raw.get("judgment")
        judgment_failed = (
            (initial_result is None or not init_j_ok)
            and (repair_result is None or not rep_j_ok)
            and (initial_result is not None or repair_result is not None)
        )

    if report_type == "daily":
        for field in schemas.DAILY_OPTIONAL_FIELDS:
            value: Any = None
            found = False
            if (
                initial_raw is not None
                and field in initial_raw
                and _envelope_field_valid(field, initial_raw[field])
                and field not in initial_bad_fields
            ):
                value = initial_raw[field]
                found = True
            elif (
                repair_raw is not None
                and field in repair_raw
                and _envelope_field_valid(field, repair_raw[field])
                and field not in repair_bad_fields
            ):
                value = repair_raw[field]
                found = True
            if found:
                chosen[field] = value

    final_result = validate_report(
        chosen,
        report_type=report_type,
        window_start=context["window_start"],
        window_end=context["window_end"],
        evidence_urls=evidence,
        previous_reports=previous_texts,
    )
    if final_result.global_errors:
        if report_type == "daily":
            dropped = False
            for field in schemas.DAILY_OPTIONAL_FIELDS:
                if any(error.startswith(field) for error in final_result.global_errors):
                    chosen.pop(field, None)
                    dropped = True
            if dropped:
                final_result = validate_report(
                    chosen,
                    report_type=report_type,
                    window_start=context["window_start"],
                    window_end=context["window_end"],
                    evidence_urls=evidence,
                    previous_reports=previous_texts,
                )
        if final_result.global_errors:
            raise GenerationError(
                "最终报告存在信封级校验错误: " + "; ".join(final_result.global_errors[:10])
            )

    publishable = any(
        name in final_result.sections and final_result.sections[name].ok
        for name in schemas.MAIN_SECTIONS[report_type]
    )
    if not publishable:
        raise GenerationError("所有主栏目均未通过校验，按失败策略不发布")

    section_errors = _errors_for_sections([initial_result, repair_result])
    for name in schemas.SECTION_ORDER[report_type]:
        if name not in section_errors and name in final_result.sections:
            section_errors[name] = list(final_result.sections[name].errors)

    final_summary = chosen.get("summary") if report_type == "daily" else None
    final_extended = chosen.get("extended") if report_type == "daily" else None
    stored = _build_stored_report(
        chosen,
        final_result,
        context,
        summary=final_summary if isinstance(final_summary, str) else None,
        extended=final_extended if isinstance(final_extended, bool) else None,
        judgment_failed=judgment_failed,
        section_errors=section_errors,
    )
    main_markdown = _render_main(stored)
    final_units = count_units(main_markdown)
    if final_units > UNIT_LIMIT:
        raise GenerationError(
            f"最终渲染正文 {final_units} units 超过 {UNIT_LIMIT} units 上限，不发布"
        )
    markdown = main_markdown
    deep_dive_units: int | None = None
    deep_usage: Mapping[str, Any] = {}
    deep_attempted = False
    deep_plan_sha: str | None = None
    deep_dive_audit: dict[str, Any] = {"enabled": False, "status": "disabled"}
    if deep_dive_enabled:
        try:
            deep_result = _run_deep_dive(
                context=context,
                cfg=cfg,
                repo_root=resolved_repo,
                raw_dir=raw_dir,
                image_name=image_name,
                api_key=api_key,
                model=model,
                main_usage=usage_snapshot,
                runs=runs,
                attempts=attempts,
                evidence=evidence,
            )
        except Exception as exc:  # experimental feature must not block main
            deep_result = {
                "status": "skipped",
                "skip_reason": f"长篇解读运行时错误（{type(exc).__name__}）",
                "archive": None,
                "plan": None,
                "plan_changed": False,
                "units": None,
                "usage": {},
                "prompt_sha256": None,
                "remaining_before": None,
            }
        raw_deep_usage = deep_result.get("usage")
        deep_usage = raw_deep_usage if isinstance(raw_deep_usage, Mapping) else {}
        deep_attempted = bool(deep_result.get("usage_attempted"))
        plan = deep_result.get("plan")
        archive = deep_result.get("archive")
        units_candidate = deep_result.get("units")
        published = (
            deep_result.get("status") == "published"
            and isinstance(archive, Mapping)
            and isinstance(units_candidate, int)
            and DEEP_DIVE_MIN_UNITS <= units_candidate <= DEEP_DIVE_MAX_UNITS
        )
        plan_written = False
        if isinstance(plan, Mapping) and (
            deep_result.get("plan_changed") or published
        ):
            plan_text = (
                json.dumps(plan, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            )
            (out_dir / "deep-dive-plan.json").write_text(plan_text, encoding="utf-8")
            deep_plan_sha = _sha256_text(plan_text)
            plan_written = True
        if published and isinstance(archive, Mapping):
            stored["deep_dive"] = dict(archive)
            markdown = render_report(stored)
            deep_dive_units = int(units_candidate)
        else:
            reason = deep_result.get("skip_reason")
            if not isinstance(reason, str) or not reason.strip():
                reason = "长篇解读未生成"
            stored["deep_dive"] = {"status": "skipped", "reason": reason}
        archive_map = archive if isinstance(archive, Mapping) else {}
        deep_dive_audit = {
            "enabled": True,
            "status": "published" if published else "skipped",
            "skip_reason": (
                None if published else (deep_result.get("skip_reason") or "长篇解读未生成")
            ),
            "topic_id": archive_map.get("topic_id") if published else None,
            "segment": archive_map.get("segment") if published else None,
            "total_segments": archive_map.get("total_segments") if published else None,
            "units": deep_dive_units,
            "plan_changed": plan_written,
            "plan_sha256": deep_plan_sha,
            "prompt_sha256": deep_result.get("prompt_sha256"),
            "remaining_before": deep_result.get("remaining_before"),
            "usage_attempted": deep_attempted,
        }

    failed_sections = tuple(
        name
        for name in schemas.MAIN_SECTIONS[report_type]
        if not (name in final_result.sections and final_result.sections[name].ok)
    ) + (("judgment",) if judgment_failed else ())

    tool_entries = _tool_log_entries(runs)
    tool_entries_text = "".join(
        json.dumps(item, ensure_ascii=False, sort_keys=True) + "\n" for item in tool_entries
    )
    main_total, main_requests = _main_usage_totals(usage_snapshot, runs)
    if deep_attempted:
        deep_total = _nonneg_int(deep_usage.get("total_tokens"))
        deep_requests = _nonneg_int(deep_usage.get("requests"))
    else:
        deep_total, deep_requests = 0, 0
    total_tokens = (
        main_total + deep_total
        if main_total is not None and deep_total is not None
        else None
    )
    requests = (
        main_requests + deep_requests
        if main_requests is not None and deep_requests is not None
        else None
    )
    token_usage = {
        "max_tokens": cfg.max_tokens,
        "total_tokens": total_tokens,
        "requests": requests,
        "exhausted": (
            (total_tokens is not None and total_tokens >= cfg.max_tokens)
            or bool(usage_snapshot.get("exhausted"))
            or bool(deep_usage.get("exhausted"))
        ),
    }
    report_json_text = json.dumps(stored, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    audit = {
        "schema_version": 1,
        "report_id": report_id,
        "report_type": report_type,
        "publish_date": publish_date.isoformat(),
        "window": {
            "start": context["window_start"].isoformat(),
            "end": context["window_end"].isoformat(),
        },
        "dry_run": context["dry_run"],
        "generated_at": datetime.now(UTC).isoformat(),
        "config": {
            "report_type": cfg.report_type,
            "weekday": cfg.weekday,
            "time": cfg.time.strftime("%H:%M"),
            "run_ahead_hours": cfg.run_ahead_hours,
            "timezone": cfg.timezone,
            "deep_dive": cfg.deep_dive,
            "max_tokens": cfg.max_tokens,
        },
        "model": model,
        "image": image_name,
        "prompt_sha256": prompt_hash,
        "repair_prompt_sha256": repair_prompt_hash,
        "previous_reports": [date_text for date_text, _ in previous],
        "attempts": attempts,
        "deep_dive": deep_dive_audit,
        "repair": {
            "attempted": repair_attempted,
            "skipped_reason": repair_skipped_reason,
            "errors_prompted": initial_errors,
            "post_repair_errors": repair_errors,
        },
        "validation": {
            "initial": _validation_summary(initial_result),
            "repaired": _validation_summary(repair_result),
            "final": _validation_summary(final_result),
        },
        "failed_sections": list(failed_sections),
        "lengths": {
            "limit": UNIT_LIMIT,
            "initial_projected_units": initial_units,
            "final_units": final_units,
            "deep_dive_min_units": DEEP_DIVE_MIN_UNITS,
            "deep_dive_max_units": DEEP_DIVE_MAX_UNITS,
            "deep_dive_units": deep_dive_units,
            "total_units": final_units + (deep_dive_units or 0),
        },
        "token_usage": token_usage,
        "evidence_urls_count": len(evidence),
        "tool_calls_count": len(tool_entries),
        "workflow": _workflow_info(env),
        "outputs": {
            "report.md_sha256": _sha256_text(markdown),
            "report.json_sha256": _sha256_text(report_json_text),
        },
    }
    _write_json(out_dir / "audit" / "run.json", audit)
    (out_dir / "audit" / "tool-calls.jsonl").write_text(tool_entries_text, encoding="utf-8")
    (out_dir / "report.json").write_text(report_json_text, encoding="utf-8")
    (out_dir / "report.md").write_text(markdown, encoding="utf-8")

    try:
        files_to_scan = [p for p in out_dir.rglob("*") if p.is_file()] + [
            p for p in raw_dir.rglob("*") if p.is_file()
        ]
        scan_files_for_secrets(files_to_scan, exact_values=(api_key,))
    except SecretLeakError:
        _cleanup_on_leak(out_dir, raw_dir, resolved_repo)
        raise GenerationError("检测到疑似密钥泄露，已中止并清理全部产物") from None

    return GenerationResult(
        report_id=report_id,
        report_type=report_type,
        publish_date=publish_date.isoformat(),
        failed_sections=failed_sections,
        units=final_units,
        report_markdown=markdown,
        stored_report=stored,
        attempts=tuple(attempts),
        token_usage=token_usage,
    )


__all__ = [
    "GenerationError",
    "GenerationResult",
    "UNIT_LIMIT",
    "generate_report",
    "load_previous_reports",
]
