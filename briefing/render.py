"""Deterministic Markdown rendering from archived briefing state.

The input is archived state (what the pipeline stores), not the agent's raw
payload::

    {
      "schema_version": 1,
      "report_type": "weekly" | "daily",
      "publish_date": "YYYY-MM-DD",
      "window": {"start": iso, "end": iso},
      "sections": {
        "<name>": {"status": "ok" | "failed" | "skipped",
                   "items": [...], "empty_note": ...},
        "judgment": {"status": ..., "text": ...},   # weekly only
      },
      "summary": "...",   # daily optional
      "extended": true,   # daily optional
      "deep_dive": null,  # reserved; ignored by this renderer
    }

Rendering is pure: no network, no model, no mutation of the input.  Text fields
are emitted verbatim (no escaping or rewriting); callers guarantee they were
validated.  Visibility rules:

* ``cve_ids`` missing from a vulnerability title are prefixed to the title
  (``CVE-... / CNVD-... — <title>``) so later reports keep the identifiers.
* daily ``kind`` prefixes events with ``📰 `` (news) or ``🏁 `` (ctf); weekly
  ``kind`` is ignored.
* ``follow_up_reason`` is rendered as ``跟进：<reason>`` when ``follow_up`` is
  true and the reason is non-blank.
* a paper with ``first_published == "unknown"`` renders ``时间未确认``.
* ``sources[].title``, weekly ``tags``, ``deep_dive`` and ``follow_up`` without
  a usable reason are not expanded.

List sections whose status is not ``"ok"`` (``failed`` or ``skipped``) keep
their heading and show ``FAILED_SECTION_NOTE``; a weekly ``judgment`` that is
missing or not ``"ok"`` is omitted entirely.

Invalid archived state (unknown report type, missing header data, malformed
sections) raises ``ValueError``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any

REPORT_TYPES: tuple[str, ...] = ("weekly", "daily")

SEVERITY_LABELS: dict[str, str] = {
    "critical": "严重",
    "high": "高危",
    "medium": "中危",
    "low": "低危",
    "unknown": "未分级",
}

STATUS_LABELS: dict[str, str] = {
    "in_wild": "已发现在野利用",
    "poc": "PoC 已公开",
    "disclosed": "仅披露/已修复",
    "disputed": "有争议",
    "unknown": "状态未明",
}

HEADING_RULE = "━━━━"
FOOTER_DIVIDER = "━━━━━━━━━━━━━━━━━━━━"
FOOTER_TEXT = "Powered by Claude Code | 自动生成"

TITLE_WEEKLY_PREFIX = "网安周报"
TITLE_DAILY_PREFIX = "网安每日早报"
EXTENDED_SUFFIX = " [特别加长版]"
SUMMARY_PREFIX = "📌 本窗口主线："
FAILED_SECTION_NOTE = "（本期未通过校验，暂缺）"

JUDGMENT_HEADING = "本周判断"

WEEKLY_SECTIONS: tuple[tuple[str, str], ...] = (
    ("vulnerabilities", "一、重大漏洞"),
    ("papers", "二、学术进展"),
    ("incidents", "三、安全事件"),
)
DAILY_SECTIONS: tuple[tuple[str, str], ...] = (
    ("vulnerabilities", "漏洞情报"),
    ("papers", "学术论文"),
    ("news_ctf", "安全资讯 & CTF"),
)


def _heading(label: str) -> str:
    return f"{HEADING_RULE} {label} {HEADING_RULE}"


def _window_date(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} 必须是 ISO 日期时间字符串")
    try:
        return datetime.fromisoformat(value.strip()).date().isoformat()
    except ValueError as exc:
        raise ValueError(f"{label} 无法解析: {value!r}") from exc


def _date_text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} 必须是 YYYY-MM-DD")
    try:
        return date.fromisoformat(value.strip()).isoformat()
    except ValueError as exc:
        raise ValueError(f"{label} 无法解析: {value!r}") from exc


def _header_lines(
    report: Mapping[str, Any], title: str, *, include_summary: bool
) -> list[str]:
    lines = [title]
    summary = report.get("summary")
    if include_summary and isinstance(summary, str) and summary != "":
        lines.extend(["", f"{SUMMARY_PREFIX}{summary}"])
    return lines


def _sources_lines(item: Mapping[str, Any]) -> list[str]:
    sources = item.get("sources")
    lines: list[str] = []
    if isinstance(sources, list):
        for source in sources:
            if isinstance(source, Mapping) and isinstance(source.get("url"), str):
                lines.append(f"→ {source['url']}")
    return lines


def _identifier_present(identifier: str, title: str) -> bool:
    pattern = rf"(?<![A-Za-z0-9]){re.escape(identifier)}(?![A-Za-z0-9])"
    return re.search(pattern, title, re.IGNORECASE) is not None


def _missing_vulnerability_ids(item: Mapping[str, Any], title: str) -> list[str]:
    """``cve_ids`` not already present in the title, order preserved, de-duplicated."""
    raw_ids = item.get("cve_ids")
    if not isinstance(raw_ids, list):
        return []
    missing: list[str] = []
    seen: set[str] = set()
    for raw in raw_ids:
        if not isinstance(raw, str):
            continue
        identifier = raw.strip()
        if not identifier:
            continue
        key = identifier.upper()
        if key in seen:
            continue
        seen.add(key)
        if not _identifier_present(identifier, title):
            missing.append(identifier)
    return missing


def _follow_up_lines(item: Mapping[str, Any]) -> list[str]:
    if item.get("follow_up") is not True:
        return []
    reason = item.get("follow_up_reason")
    if isinstance(reason, str) and reason.strip():
        return [f"跟进：{reason}"]
    return []


def _published_display(value: object) -> str:
    if value == "unknown":
        return "时间未确认"
    return value if isinstance(value, str) else str(value)


def _render_vulnerability(item: Mapping[str, Any], *, daily: bool) -> list[str]:
    severity = SEVERITY_LABELS.get(item["severity"], str(item["severity"]))
    labels = [severity]
    if daily:
        tags = item.get("tags")
        if isinstance(tags, list):
            labels.extend(str(tag) for tag in tags)
    title = item["title"]
    missing_ids = _missing_vulnerability_ids(item, title)
    display_title = f"{' / '.join(missing_ids)} — {title}" if missing_ids else title
    lines = [
        f"【{'·'.join(labels)}】{display_title}",
        f"是什么：{item['what']}",
        f"为什么重要：{item['why']}",
        f"现在能做什么：{item['action']}",
    ]
    status = STATUS_LABELS.get(item["status"], str(item["status"]))
    status_line = f"状态：{status}"
    status_note = item.get("status_note")
    if isinstance(status_note, str) and status_note:
        status_line += f"（{status_note}）"
    lines.append(status_line)
    preconditions = item.get("preconditions")
    if isinstance(preconditions, str) and preconditions:
        lines.append(f"前提/不受影响：{preconditions}")
    lines.extend(_follow_up_lines(item))
    lines.extend(_sources_lines(item))
    return lines


def _render_paper(item: Mapping[str, Any]) -> list[str]:
    lines = [
        f"{item['title']}（{item['venue']}，{_published_display(item['first_published'])}）",
        f"贡献：{item['contribution']}",
        f"为什么重要：{item['why']}",
    ]
    boundary = item.get("boundary")
    if isinstance(boundary, str) and boundary:
        lines.append(f"边界：{boundary}")
    lines.extend(_follow_up_lines(item))
    lines.extend(_sources_lines(item))
    return lines


def _render_incident(item: Mapping[str, Any], *, daily: bool) -> list[str]:
    prefix = ""
    if daily:
        kind = item.get("kind")
        if kind == "news":
            prefix = "📰 "
        elif kind == "ctf":
            prefix = "🏁 "
    lines = [
        f"{prefix}{item['title']}",
        f"发生了什么：{item['what']}",
        f"为什么重要：{item['why']}",
    ]
    lines.extend(_follow_up_lines(item))
    lines.extend(_sources_lines(item))
    return lines


def _list_section_block(
    name: str, label: str, section: object, *, daily: bool
) -> list[str]:
    heading = _heading(label)
    if not isinstance(section, Mapping) or section.get("status") != "ok":
        return [heading, "", FAILED_SECTION_NOTE]

    raw_items = section.get("items", [])
    if not isinstance(raw_items, list):
        raise ValueError(f"栏目 {name} 的 items 必须是数组")
    body: list[str] = []
    for item in raw_items:
        if not isinstance(item, Mapping):
            raise ValueError(f"栏目 {name} 的条目必须是对象")
        if body:
            body.append("")
        if name == "vulnerabilities":
            body.extend(_render_vulnerability(item, daily=daily))
        elif name == "papers":
            body.extend(_render_paper(item))
        else:
            body.extend(_render_incident(item, daily=daily))

    if not body:
        empty_note = section.get("empty_note")
        if isinstance(empty_note, str) and empty_note != "":
            body = [empty_note]

    return [heading, "", *body] if body else [heading]


def _judgment_block(section: object) -> list[str] | None:
    if not isinstance(section, Mapping) or section.get("status") != "ok":
        return None
    text = section.get("text")
    if not isinstance(text, str) or text == "":
        return None
    return [_heading(JUDGMENT_HEADING), "", text]


def _assemble(blocks: Sequence[list[str]]) -> str:
    lines: list[str] = []
    for block in blocks:
        if not block:
            continue
        if lines:
            lines.append("")
        lines.extend(block)
    lines.extend(["", FOOTER_DIVIDER, FOOTER_TEXT])
    return "\n".join(lines) + "\n"


def _render_weekly(report: Mapping[str, Any], sections: Mapping[str, Any]) -> str:
    window = report.get("window")
    if not isinstance(window, Mapping):
        raise ValueError("周报缺少 window（start/end）")
    start = _window_date(window.get("start"), "window.start")
    end = _window_date(window.get("end"), "window.end")
    title = f"{TITLE_WEEKLY_PREFIX} | {start} → {end}"
    blocks: list[list[str]] = [_header_lines(report, title, include_summary=False)]
    for name, label in WEEKLY_SECTIONS:
        blocks.append(_list_section_block(name, label, sections.get(name), daily=False))
    judgment = _judgment_block(sections.get("judgment"))
    if judgment is not None:
        blocks.append(judgment)
    return _assemble(blocks)


def _render_daily(report: Mapping[str, Any], sections: Mapping[str, Any]) -> str:
    publish_date = _date_text(report.get("publish_date"), "publish_date")
    title = f"{TITLE_DAILY_PREFIX} | {publish_date}"
    if report.get("extended") is True:
        title += EXTENDED_SUFFIX
    blocks: list[list[str]] = [_header_lines(report, title, include_summary=True)]
    for name, label in DAILY_SECTIONS:
        blocks.append(_list_section_block(name, label, sections.get(name), daily=True))
    return _assemble(blocks)


def render_report(report: Mapping[str, Any]) -> str:
    """Render archived briefing state as deterministic Markdown (ending in ``\\n``).

    Raises ``ValueError`` when the archived state is structurally invalid.
    """
    if not isinstance(report, Mapping):
        raise ValueError("render_report 需要归档态报告对象（Mapping）")
    report_type = report.get("report_type")
    sections = report.get("sections")
    if not isinstance(sections, Mapping):
        raise ValueError("归档态报告缺少 sections 对象")
    if report_type == "weekly":
        return _render_weekly(report, sections)
    if report_type == "daily":
        return _render_daily(report, sections)
    raise ValueError(f"不支持的 report_type: {report_type!r}")
