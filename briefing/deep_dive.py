"""Experimental weekly long-form "deep dive" (default off).

The deep dive is a serialized column with one independent agent call.  The
program owns bookkeeping (history, segment counters, statuses), while the model
chooses topics and writes the segment.  Plan files are validated before they
can be published; an invalid plan or segment skips only the deep dive, never
the main weekly report.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any

from briefing.render import render_deep_dive
from briefing.text import count_units
from briefing.validate import (
    _check_source_url,
    _unsafe_reasons,
    has_form_label_prefix,
    normalize_url,
)

SEEDS: tuple[str, ...] = ("cairn", "artex", "REA", "artexPOT")
MIN_UNITS = 1000
MAX_UNITS = 3000
MIN_REMAINING_TOKENS = 150_000
PLAN_REL_PATH = "content/deep-dive-plan.json"
PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
MAX_TOPICS = 6
MAX_CANDIDATES = 10
MAX_HISTORY = 40

TOPIC_STATUSES = frozenset({"planned", "active", "paused", "completed"})
TOPIC_KEYS = frozenset(
    {
        "id",
        "title",
        "seed",
        "status",
        "target_segments",
        "segments_done",
        "started",
        "summary",
        "covered",
        "next_plan",
        "sources",
    }
)
CANDIDATE_KEYS = frozenset({"seed", "title", "why", "sources"})
HISTORY_KEYS = frozenset({"report_date", "topic_id", "segment", "title", "status"})
SEGMENT_KEYS = frozenset(
    {
        "topic_id",
        "title",
        "segment",
        "total_segments",
        "background",
        "analysis",
        "impact",
        "outlook",
        "sources",
    }
)
PAYLOAD_KEYS = frozenset({"deep_dive", "plan", "skip_reason"})

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,39}$")
_MARKER_RE = re.compile(r"<<[A-Z_]+>>")

SEGMENT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": sorted(SEGMENT_KEYS),
    "properties": {
        "topic_id": {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]{1,39}$"},
        "title": {"type": "string", "minLength": 4, "maxLength": 120},
        "segment": {"type": "integer", "minimum": 1, "maximum": 4},
        "total_segments": {"type": "integer", "minimum": 1, "maximum": 4},
        "background": {"type": "string", "minLength": 100, "maxLength": 1500},
        "analysis": {"type": "string", "minLength": 200, "maxLength": 2000},
        "impact": {"type": "string", "minLength": 100, "maxLength": 1200},
        "outlook": {"type": "string", "minLength": 50, "maxLength": 800},
        "sources": {
            "type": "array",
            "minItems": 1,
            "maxItems": 5,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["url"],
                "properties": {
                    "url": {"type": "string"},
                    "title": {"type": "string", "maxLength": 200},
                },
            },
        },
    },
}

PLAN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["schema_version", "seeds", "updated_at", "topics", "candidates"],
    "properties": {
        "schema_version": {"const": 1},
        "seeds": {
            "type": "array",
            "minItems": len(SEEDS),
            "maxItems": len(SEEDS),
            "items": {"type": "string"},
        },
        "updated_at": {"type": "string", "pattern": "^\\d{4}-\\d{2}-\\d{2}$"},
        "topics": {
            "type": "array",
            "maxItems": MAX_TOPICS,
            "items": {
                "type": "object",
                "required": ["id", "title", "seed", "target_segments"],
                "properties": {
                    "id": {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]{1,39}$"},
                    "title": {"type": "string", "maxLength": 160},
                    "seed": {"type": "string", "maxLength": 40},
                    "status": {"type": "string"},
                    "target_segments": {"type": "integer", "minimum": 1, "maximum": 4},
                    "segments_done": {"type": "integer"},
                    "started": {"type": ["string", "null"]},
                    "summary": {"type": "string", "maxLength": 800},
                    "covered": {"type": "array", "maxItems": 12, "items": {"type": "string"}},
                    "next_plan": {"type": "string", "maxLength": 800},
                    "sources": {"type": "array", "maxItems": 6},
                },
            },
        },
        "candidates": {
            "type": "array",
            "maxItems": MAX_CANDIDATES,
            "items": {
                "type": "object",
                "required": ["seed", "title", "why"],
                "properties": {
                    "seed": {"type": "string"},
                    "title": {"type": "string", "maxLength": 160},
                    "why": {"type": "string", "maxLength": 600},
                    "sources": {"type": "array", "maxItems": 6},
                },
            },
        },
        "history": {
            "type": "array",
            "maxItems": MAX_HISTORY,
            "description": "由程序维护；可回传现有值，程序会重算",
        },
    },
}


class DeepDiveError(ValueError):
    """Deep-dive plan/segment failed validation or could not be generated."""


def _text(value: object, label: str, *, min_len: int = 1, max_len: int) -> str:
    if not isinstance(value, str):
        raise DeepDiveError(f"{label} 必须是字符串")
    text = value.strip()
    if len(text) < min_len:
        raise DeepDiveError(f"{label} 不能为空" if min_len <= 1 else f"{label} 至少 {min_len} 字符")
    if len(text) > max_len:
        raise DeepDiveError(f"{label} 超过最大长度 {max_len}（当前 {len(text)}）")
    reasons = _unsafe_reasons(text)
    if reasons:
        raise DeepDiveError(f"{label} 含不允许的内容（{reasons[0]}）")
    return text


def _optional_text(value: object, label: str, *, max_len: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise DeepDiveError(f"{label} 必须是字符串")
    text = value.strip()
    if len(text) > max_len:
        raise DeepDiveError(f"{label} 超过最大长度 {max_len}（当前 {len(text)}）")
    reasons = _unsafe_reasons(text)
    if reasons:
        raise DeepDiveError(f"{label} 含不允许的内容（{reasons[0]}）")
    return text


def _slug(value: object, label: str) -> str:
    if not isinstance(value, str) or not _SLUG_RE.fullmatch(value.strip()):
        raise DeepDiveError(f"{label} 必须是 2–40 位小写字母/数字/连字符的 slug")
    return value.strip()


def _date_text(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise DeepDiveError(f"{label} 必须是 YYYY-MM-DD")
    try:
        parsed = date.fromisoformat(value.strip())
    except ValueError:
        raise DeepDiveError(f"{label} 必须是 YYYY-MM-DD: {value!r}") from None
    return parsed.isoformat()


def _url(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise DeepDiveError(f"{label} 必须是字符串 URL")
    normalized, error = _check_source_url(value)
    if error is not None or normalized is None:
        raise DeepDiveError(f"{label} 不安全（{error or '无效 URL'}）")
    return normalized


def _url_list(value: object, label: str, *, max_items: int, required: bool = False) -> list[str]:
    if value is None:
        value = []
    if not isinstance(value, list):
        raise DeepDiveError(f"{label} 必须是数组")
    if required and not value:
        raise DeepDiveError(f"{label} 至少需要 1 个来源")
    if len(value) > max_items:
        raise DeepDiveError(f"{label} 最多 {max_items} 个")
    urls: list[str] = []
    for index, raw in enumerate(value):
        if isinstance(raw, Mapping):
            if set(raw) - {"url", "title"} or "url" not in raw:
                raise DeepDiveError(f"{label}[{index}] 只允许 url/title 字段")
            raw = raw.get("url")
        urls.append(_url(raw, f"{label}[{index}].url"))
    return urls


def _format_time(value: datetime, label: str) -> str:
    if not isinstance(value, datetime):
        raise DeepDiveError(f"{label} 必须是带时区的 datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise DeepDiveError(f"{label} 必须带时区")
    return value.strftime("%Y-%m-%d %H:%M")


def _normalize_topic(
    raw: object,
    *,
    index: int,
    fallback: Mapping[str, Any] | None = None,
    done: int = 0,
    started: str | None = None,
) -> dict[str, Any]:
    label = f"plan.topics[{index}]"
    if not isinstance(raw, Mapping):
        raise DeepDiveError(f"{label} 必须是对象")
    unknown = set(raw) - TOPIC_KEYS
    if unknown:
        raise DeepDiveError(f"{label} 含未知字段: {', '.join(sorted(unknown))}")
    slug = _slug(raw.get("id"), f"{label}.id")
    title = _text(raw.get("title"), f"{label}.title", min_len=2, max_len=160)
    seed = _text(raw.get("seed"), f"{label}.seed", min_len=1, max_len=40)
    target_raw = raw.get("target_segments")
    if isinstance(target_raw, bool) or not isinstance(target_raw, int):
        raise DeepDiveError(f"{label}.target_segments 必须是整数")
    target = target_raw
    if target < 1 or target > 4:
        raise DeepDiveError(f"{label}.target_segments 必须在 1–4")
    if target < done:
        raise DeepDiveError(f"{label}.target_segments 不能小于已发布段数 {done}")
    summary = _optional_text(raw.get("summary"), f"{label}.summary", max_len=800)
    covered_raw = raw.get("covered", [])
    if not isinstance(covered_raw, list) or len(covered_raw) > 12:
        raise DeepDiveError(f"{label}.covered 必须是最多 12 项的数组")
    covered = [
        _text(item, f"{label}.covered[{i}]", min_len=1, max_len=300)
        for i, item in enumerate(covered_raw)
    ]
    next_plan = _optional_text(raw.get("next_plan"), f"{label}.next_plan", max_len=800)
    sources = _url_list(raw.get("sources", []), f"{label}.sources", max_items=6)
    status_raw = raw.get("status")
    if status_raw is not None:
        if not isinstance(status_raw, str) or status_raw not in TOPIC_STATUSES:
            raise DeepDiveError(f"{label}.status 不合法: {status_raw!r}")
    if done >= target:
        status = "completed"
    elif done == 0:
        status = "planned"
    elif status_raw == "paused" and not isinstance(raw.get("status"), bool):
        status = "paused"
    else:
        status = "active"
    return {
        "id": slug,
        "title": title,
        "seed": seed,
        "status": status,
        "target_segments": target,
        "segments_done": done,
        "started": started,
        "summary": summary,
        "covered": covered,
        "next_plan": next_plan,
        "sources": sources,
    }


def _normalize_candidates(raw: object) -> list[dict[str, Any]]:
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise DeepDiveError("plan.candidates 必须是数组")
    if len(raw) > MAX_CANDIDATES:
        raise DeepDiveError(f"plan.candidates 最多 {MAX_CANDIDATES} 项")
    result: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        label = f"plan.candidates[{index}]"
        if not isinstance(item, Mapping):
            raise DeepDiveError(f"{label} 必须是对象")
        unknown = set(item) - CANDIDATE_KEYS
        if unknown:
            raise DeepDiveError(f"{label} 含未知字段: {', '.join(sorted(unknown))}")
        result.append(
            {
                "seed": _text(item.get("seed"), f"{label}.seed", min_len=1, max_len=40),
                "title": _text(item.get("title"), f"{label}.title", min_len=2, max_len=160),
                "why": _text(item.get("why"), f"{label}.why", min_len=1, max_len=600),
                "sources": _url_list(
                    item.get("sources", []), f"{label}.sources", max_items=6
                ),
            }
        )
    return result


def _validate_history(raw: object, topic_ids: set[str]) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or len(raw) > MAX_HISTORY:
        raise DeepDiveError(f"plan.history 必须是最多 {MAX_HISTORY} 项的数组")
    result: list[dict[str, Any]] = []
    seen_dates: set[str] = set()
    seen_pairs: set[tuple[str, str]] = set()
    for index, item in enumerate(raw):
        label = f"plan.history[{index}]"
        if not isinstance(item, Mapping) or set(item) != HISTORY_KEYS:
            raise DeepDiveError(f"{label} 字段必须恰好是 {sorted(HISTORY_KEYS)}")
        report_date = _date_text(item.get("report_date"), f"{label}.report_date")
        topic_id = _slug(item.get("topic_id"), f"{label}.topic_id")
        segment = item.get("segment")
        if isinstance(segment, bool) or not isinstance(segment, int) or segment < 1 or segment > 4:
            raise DeepDiveError(f"{label}.segment 必须在 1–4")
        title = _text(item.get("title"), f"{label}.title", min_len=2, max_len=160)
        if item.get("status") != "published":
            raise DeepDiveError(f"{label}.status 只能是 published")
        if topic_id not in topic_ids:
            raise DeepDiveError(f"{label}.topic_id 不在 topics 中: {topic_id}")
        if report_date in seen_dates:
            raise DeepDiveError(f"plan.history 中 {report_date} 有多个已发布段（每周最多 0–1 段）")
        pair = (topic_id, report_date)
        if pair in seen_pairs:
            raise DeepDiveError(f"plan.history 重复记录 {pair}")
        seen_dates.add(report_date)
        seen_pairs.add(pair)
        result.append(
            {
                "report_date": report_date,
                "topic_id": topic_id,
                "segment": segment,
                "title": title,
                "status": "published",
            }
        )
    grouped: dict[str, list[dict[str, Any]]] = {}
    for entry in result:
        grouped.setdefault(entry["topic_id"], []).append(entry)
    for topic_id, entries in grouped.items():
        ordered = sorted(entries, key=lambda entry: entry["report_date"])
        numbers = [entry["segment"] for entry in ordered]
        if numbers != list(range(1, len(ordered) + 1)):
            raise DeepDiveError(
                f"plan.history 主题 {topic_id} 的分段必须按时间连续为 1..N，"
                f"当前为 {numbers}"
            )
    return sorted(result, key=lambda entry: entry["report_date"])


def _history_counts(history: Sequence[Mapping[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    counts: dict[str, list[dict[str, Any]]] = {}
    for entry in history:
        counts.setdefault(str(entry["topic_id"]), []).append(dict(entry))
    return counts


def initial_plan(publish_date: date | None = None) -> dict[str, Any]:
    """Return the seed-only plan for a fresh repository."""
    updated = publish_date.isoformat() if publish_date is not None else date.today().isoformat()
    return {
        "schema_version": 1,
        "seeds": list(SEEDS),
        "updated_at": updated,
        "topics": [],
        "candidates": [],
        "history": [],
    }


def _validate_existing_plan(plan: object) -> dict[str, Any]:
    if not isinstance(plan, Mapping):
        raise DeepDiveError("deep-dive-plan 必须是 JSON 对象")
    allowed = {"schema_version", "seeds", "updated_at", "topics", "candidates", "history"}
    unknown = set(plan) - allowed
    if unknown:
        raise DeepDiveError(f"deep-dive-plan 含未知字段: {', '.join(sorted(unknown))}")
    if plan.get("schema_version") != 1:
        raise DeepDiveError("deep-dive-plan.schema_version 必须为 1")
    seeds = plan.get("seeds")
    if (
        not isinstance(seeds, list)
        or not all(isinstance(seed, str) for seed in seeds)
        or set(seeds) != set(SEEDS)
        or len(seeds) != len(SEEDS)
    ):
        raise DeepDiveError(f"deep-dive-plan.seeds 必须恰好是 {list(SEEDS)}")
    updated = _date_text(plan.get("updated_at"), "deep-dive-plan.updated_at")
    raw_topics = plan.get("topics")
    if not isinstance(raw_topics, list) or len(raw_topics) > MAX_TOPICS:
        raise DeepDiveError(f"deep-dive-plan.topics 必须是最多 {MAX_TOPICS} 项的数组")
    raw_history = _validate_history(
        plan.get("history", []),
        {
            _slug(item.get("id"), f"plan.topics[{i}].id")
            for i, item in enumerate(raw_topics)
            if isinstance(item, Mapping)
        },
    )
    counts = _history_counts(raw_history)
    topics: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for index, raw in enumerate(raw_topics):
        if not isinstance(raw, Mapping):
            raise DeepDiveError(f"plan.topics[{index}] 必须是对象")
        topic_id = _slug(raw.get("id"), f"plan.topics[{index}].id")
        if topic_id in seen_ids:
            raise DeepDiveError(f"plan.topics id 重复: {topic_id}")
        seen_ids.add(topic_id)
        entries = counts.get(topic_id, [])
        done = len(entries)
        started = entries[0]["report_date"] if entries else None
        topic = _normalize_topic(raw, index=index, done=done, started=started)
        if any(entry["segment"] > topic["target_segments"] for entry in entries):
            raise DeepDiveError(
                f"plan.topics[{index}].target_segments 小于已发布段号"
            )
        if raw.get("segments_done") is not None and raw.get("segments_done") != done:
            raise DeepDiveError(f"plan.topics[{index}].segments_done 与 history 不一致")
        if raw.get("started") is not None and raw.get("started") != started:
            raise DeepDiveError(f"plan.topics[{index}].started 与 history 不一致")
        topics.append(topic)
    if set(counts) - seen_ids:
        raise DeepDiveError("plan.history 引用了不存在的 topic")
    return {
        "schema_version": 1,
        "seeds": list(SEEDS),
        "updated_at": updated,
        "topics": topics,
        "candidates": _normalize_candidates(plan.get("candidates", [])),
        "history": raw_history,
    }


def load_plan(repo_root: Path, *, publish_date: date) -> dict[str, Any]:
    """Read and validate ``content/deep-dive-plan.json``; missing file = seed plan."""
    path = Path(repo_root) / PLAN_REL_PATH
    if not path.exists():
        return initial_plan(publish_date)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DeepDiveError(f"无法读取深读计划: {exc}") from None
    return _validate_existing_plan(raw)


def has_published_for_date(plan: Mapping[str, Any], publish_date: date) -> bool:
    return any(
        entry.get("report_date") == publish_date.isoformat()
        and entry.get("status") == "published"
        for entry in plan.get("history", [])
    )


def plan_content_changed(previous: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
    """Compare plan content, ignoring the run-time ``updated_at`` bump."""
    return json.dumps(
        {key: value for key, value in previous.items() if key != "updated_at"},
        ensure_ascii=False,
        sort_keys=True,
    ) != json.dumps(
        {key: value for key, value in current.items() if key != "updated_at"},
        ensure_ascii=False,
        sort_keys=True,
    )


def previous_deep_dive_segments(
    repo_root: Path, *, publish_date: date, limit: int = 3
) -> list[dict[str, Any]]:
    """Read prior archived deep-dive segments (older than publish_date), oldest first."""
    directory = Path(repo_root) / "ctf-training" / "周报" / "json"
    if not directory.is_dir():
        return []
    candidates: list[tuple[date, dict[str, Any]]] = []
    for path in sorted(directory.glob("*.json")):
        try:
            report_date = date.fromisoformat(path.stem)
        except ValueError:
            continue
        if report_date >= publish_date:
            continue
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        deep = report.get("deep_dive") if isinstance(report, Mapping) else None
        if isinstance(deep, Mapping) and deep.get("status") == "published":
            candidates.append((report_date, dict(deep)))
    candidates.sort(key=lambda item: item[0])
    return [segment for _, segment in candidates[-limit:]]


def build_deep_dive_prompt(
    *,
    plan: Mapping[str, Any],
    previous_segments: Sequence[Mapping[str, Any]],
    publish_at: datetime,
    window_start: datetime,
    window_end: datetime,
    timezone: str,
) -> str:
    """Render the deep-dive prompt with plan, prior segments and schemas."""
    if not isinstance(timezone, str) or not timezone.strip():
        raise DeepDiveError("timezone 必须是非空字符串")
    template_path = PROMPTS_DIR / "deep_dive.md"
    try:
        template = template_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise DeepDiveError(f"无法读取深读提示词: {exc}") from None
    previous_text = (
        json.dumps(list(previous_segments), ensure_ascii=False, indent=2)
        if previous_segments
        else "[]"
    )
    values = {
        "<<PLAN_JSON>>": json.dumps(plan, ensure_ascii=False, indent=2),
        "<<PREVIOUS_SEGMENTS>>": previous_text,
        "<<PUBLISH_AT>>": _format_time(publish_at, "publish_at"),
        "<<WINDOW_START>>": _format_time(window_start, "window_start"),
        "<<WINDOW_END>>": _format_time(window_end, "window_end"),
        "<<TIMEZONE>>": timezone.strip(),
        "<<SEEDS>>": "、".join(SEEDS),
        "<<MIN_UNITS>>": str(MIN_UNITS),
        "<<MAX_UNITS>>": str(MAX_UNITS),
        "<<SEGMENT_SCHEMA>>": json.dumps(SEGMENT_SCHEMA, ensure_ascii=False, indent=2),
        "<<PLAN_SCHEMA>>": json.dumps(PLAN_SCHEMA, ensure_ascii=False, indent=2),
    }
    required = set(values)
    found = set(_MARKER_RE.findall(template))
    missing = sorted(required - found)
    unknown = sorted(found - required)
    if missing:
        raise DeepDiveError(f"深读提示词缺少占位符: {', '.join(missing)}")
    if unknown:
        raise DeepDiveError(f"深读提示词含未知占位符: {', '.join(unknown)}")
    # Single pass: markers inside untrusted plan/previous-segment data are
    # emitted literally and never re-expanded.
    return _MARKER_RE.sub(lambda match: values[match.group(0)], template)


def _evidence_set(evidence_urls: Sequence[str] | set[str]) -> set[str]:
    normalized: set[str] = set()
    for raw in evidence_urls:
        try:
            normalized.add(normalize_url(raw))
        except ValueError:
            continue
    return normalized


def _validate_segment(
    raw: object,
    *,
    topics: Sequence[Mapping[str, Any]],
    history: Sequence[Mapping[str, Any]],
    publish_date: date,
    evidence: set[str],
) -> tuple[dict[str, Any], dict[str, Any]]:
    if not isinstance(raw, Mapping) or set(raw) != SEGMENT_KEYS:
        raise DeepDiveError(
            f"deep_dive 字段必须恰好是 {sorted(SEGMENT_KEYS)}"
            "（或为 null 并填 skip_reason）"
        )
    topic_id = _slug(raw.get("topic_id"), "deep_dive.topic_id")
    topic = next((item for item in topics if item["id"] == topic_id), None)
    if topic is None:
        raise DeepDiveError(f"deep_dive.topic_id 不在 plan.topics 中: {topic_id}")
    done = sum(
        1
        for entry in history
        if entry["topic_id"] == topic_id and entry["status"] == "published"
    )
    segment = raw.get("segment")
    if isinstance(segment, bool) or not isinstance(segment, int):
        raise DeepDiveError("deep_dive.segment 必须是整数")
    total = raw.get("total_segments")
    if isinstance(total, bool) or not isinstance(total, int):
        raise DeepDiveError("deep_dive.total_segments 必须是整数")
    if total != topic["target_segments"]:
        raise DeepDiveError("deep_dive.total_segments 必须等于 plan.topics[].target_segments")
    if segment != done + 1:
        raise DeepDiveError(f"deep_dive.segment 应为 {done + 1}（该主题已发布 {done} 段）")
    if segment > topic["target_segments"]:
        raise DeepDiveError("该主题已达到 target_segments，不能继续增加分段")
    title = _text(raw.get("title"), "deep_dive.title", min_len=4, max_len=120)
    background = _text(raw.get("background"), "deep_dive.background", min_len=100, max_len=1500)
    analysis = _text(raw.get("analysis"), "deep_dive.analysis", min_len=200, max_len=2000)
    impact = _text(raw.get("impact"), "deep_dive.impact", min_len=100, max_len=1200)
    outlook = _text(raw.get("outlook"), "deep_dive.outlook", min_len=50, max_len=800)
    for label, value in (
        ("deep_dive.title", title),
        ("deep_dive.background", background),
        ("deep_dive.analysis", analysis),
        ("deep_dive.impact", impact),
        ("deep_dive.outlook", outlook),
        ("plan.topic.title", topic["title"]),
    ):
        if has_form_label_prefix(value):
            raise DeepDiveError(f"{label} 不得以字段标签开头（如'背景/时间线：'）；请写成完整段落")
    sources = _url_list(raw.get("sources"), "deep_dive.sources", max_items=5, required=True)
    for index, url in enumerate(sources):
        if url not in evidence:
            raise DeepDiveError(f"deep_dive.sources[{index}] 未出现在本次工具结果中: {url}")
    archive = {
        "status": "published",
        "topic_id": topic_id,
        "topic_title": topic["title"],
        "title": title,
        "segment": segment,
        "total_segments": total,
        "background": background,
        "analysis": analysis,
        "impact": impact,
        "outlook": outlook,
        "sources": [{"url": url} for url in sources],
    }
    units = count_units(render_deep_dive(archive))
    if units < MIN_UNITS or units > MAX_UNITS:
        raise DeepDiveError(
            f"长篇解读正文 {units} units，不在 {MIN_UNITS}–{MAX_UNITS} 范围内"
        )
    archive["units"] = units
    entry = {
        "report_date": publish_date.isoformat(),
        "topic_id": topic_id,
        "segment": segment,
        "title": title,
        "status": "published",
    }
    return archive, entry


def validate_deep_dive_output(
    payload: object,
    *,
    previous_plan: Mapping[str, Any],
    publish_date: date,
    evidence_urls: Sequence[str] | set[str],
) -> tuple[dict[str, Any] | None, dict[str, Any], str | None]:
    """Validate the model's ``{deep_dive, plan, skip_reason}`` answer.

    Returns ``(published_segment_or_None, normalized_plan, skip_reason)``.
    Bookkeeping (history, counters, statuses, updated_at) is owned by program.
    """
    if not isinstance(payload, Mapping) or set(payload) != PAYLOAD_KEYS:
        raise DeepDiveError(f"回答必须恰好包含字段 {sorted(PAYLOAD_KEYS)}")
    if has_published_for_date(previous_plan, publish_date):
        raise DeepDiveError(f"plan.history 已包含 {publish_date.isoformat()} 的发布段")
    raw_plan = payload.get("plan")
    if not isinstance(raw_plan, Mapping):
        raise DeepDiveError("plan 必须是对象")
    plan_keys = {"seeds", "topics", "candidates"}
    # Allow metadata fields from the existing plan; they will be overwritten.
    allowed = plan_keys | {"schema_version", "updated_at", "history"}
    unknown = set(raw_plan) - allowed
    if unknown:
        raise DeepDiveError(f"plan 含未知字段: {', '.join(sorted(unknown))}")
    seeds = raw_plan.get("seeds")
    if (
        not isinstance(seeds, list)
        or not all(isinstance(seed, str) for seed in seeds)
        or set(seeds) != set(SEEDS)
        or len(seeds) != len(SEEDS)
    ):
        raise DeepDiveError(f"plan.seeds 必须恰好是 {list(SEEDS)}")
    raw_topics = raw_plan.get("topics")
    raw_candidates = raw_plan.get("candidates")
    if not isinstance(raw_topics, list) or len(raw_topics) > MAX_TOPICS:
        raise DeepDiveError(f"plan.topics 必须是最多 {MAX_TOPICS} 项的数组")
    if not isinstance(raw_candidates, list) or len(raw_candidates) > MAX_CANDIDATES:
        raise DeepDiveError(f"plan.candidates 必须是最多 {MAX_CANDIDATES} 项的数组")

    previous_history = _validate_history(
        list(previous_plan.get("history", [])),
        {str(topic["id"]) for topic in previous_plan.get("topics", [])},
    )
    previous_done: dict[str, int] = {
        topic_id: len(entries) for topic_id, entries in _history_counts(previous_history).items()
    }
    previous_topic_map = {
        str(topic["id"]): topic for topic in previous_plan.get("topics", [])
    }
    seen_ids: set[str] = set()
    for index, raw in enumerate(raw_topics):
        if not isinstance(raw, Mapping):
            raise DeepDiveError(f"plan.topics[{index}] 必须是对象")
        topic_id = _slug(raw.get("id"), f"plan.topics[{index}].id")
        if topic_id in seen_ids:
            raise DeepDiveError(f"plan.topics id 重复: {topic_id}")
        seen_ids.add(topic_id)
    previous_history_topics = set(_history_counts(previous_history))
    retired_topics = previous_history_topics - seen_ids
    for topic_id in sorted(retired_topics):
        old_topic = previous_topic_map.get(topic_id)
        if old_topic is None or old_topic.get("status") != "completed":
            raise DeepDiveError(
                "未完结主题不能从 plan.topics 移除: " + topic_id
            )
    # Completed topics that are removed retire their history with them; old
    # reports still contain the published segments, so the plan can roll over.
    history = [
        entry for entry in previous_history if entry["topic_id"] in seen_ids
    ]

    segment = payload.get("deep_dive")
    skip_reason_raw = payload.get("skip_reason")
    evidence = _evidence_set(evidence_urls)
    new_entry: dict[str, Any] | None = None
    archive: dict[str, Any] | None = None
    skip_reason: str | None = None

    # First build normalized topics using previous history counts; segment
    # validation below may add one history entry and recompute counters.
    if segment is not None:
        if skip_reason_raw not in (None, ""):
            raise DeepDiveError("deep_dive 非 null 时 skip_reason 必须为 null")
    else:
        if not isinstance(skip_reason_raw, str) or not skip_reason_raw.strip():
            raise DeepDiveError("deep_dive 为 null 时必须给出非空 skip_reason")
        skip_reason = _text(skip_reason_raw, "skip_reason", min_len=1, max_len=300)

    # Validate segment against the new topics/history (if present).
    if segment is not None:
        # Temporary topic list with previous counts for segment checks.
        temp_topics = []
        for index, raw in enumerate(raw_topics):
            topic_id = str(raw.get("id", "")).strip()
            done = previous_done.get(topic_id, 0)
            entries = [
                entry
                for entry in previous_history
                if entry["topic_id"] == topic_id
            ]
            temp_topics.append(
                _normalize_topic(
                    raw,
                    index=index,
                    done=done,
                    started=entries[0]["report_date"] if entries else None,
                )
            )
        archive, new_entry = _validate_segment(
            segment,
            topics=temp_topics,
            history=previous_history,
            publish_date=publish_date,
            evidence=evidence,
        )
        history.append(new_entry)
        history.sort(key=lambda entry: entry["report_date"])

    counts = _history_counts(history)
    topics: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_topics):
        topic_id = str(raw.get("id", "")).strip()
        entries = counts.get(topic_id, [])
        done = len(entries)
        started = entries[0]["report_date"] if entries else None
        # For a paused topic, preserve AI's paused status unless it just
        # published a segment or completed.
        raw_topic_id = (
            raw.get("id").strip() if isinstance(raw.get("id"), str) else ""
        )
        topic_for_norm = dict(raw)
        if new_entry is not None and raw_topic_id == new_entry["topic_id"]:
            topic_for_norm["status"] = "active"
        topic = _normalize_topic(
            topic_for_norm,
            index=index,
            done=done,
            started=started,
        )
        topics.append(topic)
    new_plan = {
        "schema_version": 1,
        "seeds": list(SEEDS),
        "updated_at": publish_date.isoformat(),
        "topics": topics,
        "candidates": _normalize_candidates(raw_candidates),
        "history": history,
    }
    # Validate what we produced as an existing plan (strict, catches mistakes).
    _validate_existing_plan(new_plan)
    return archive, new_plan, skip_reason


__all__ = [
    "CANDIDATE_KEYS",
    "DeepDiveError",
    "HISTORY_KEYS",
    "MAX_CANDIDATES",
    "MAX_HISTORY",
    "MAX_TOPICS",
    "MAX_UNITS",
    "MIN_REMAINING_TOKENS",
    "MIN_UNITS",
    "PLAN_REL_PATH",
    "SEGMENT_KEYS",
    "SEGMENT_SCHEMA",
    "SEEDS",
    "build_deep_dive_prompt",
    "has_published_for_date",
    "initial_plan",
    "load_plan",
    "plan_content_changed",
    "previous_deep_dive_segments",
    "validate_deep_dive_output",
]
