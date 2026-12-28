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
      "deep_dive": null | {"status": "published", ...} | {"status": "skipped", ...},
    }

Rendering is pure: no network, no model, no mutation of the input.  Text fields
are emitted verbatim (no escaping or rewriting); callers guarantee they were
validated.  The output is prose, not a form: items and deep-dive segments carry
no fill-in-the-blank labels (``是什么：``, ``为什么重要：``, ``状态：``, ...).

Every list item renders as a title line, then one paragraph per field in a
fixed order (paragraphs separated by exactly one blank line), then one blank
line and one ``→ <url>`` line per source (consecutive, no blank line between
them).  Items are separated by exactly one blank line.  Visibility and
composition rules:

* ``cve_ids`` missing from a vulnerability title are prefixed to the title
  (``CVE-... / CNVD-... — <title>``) so later reports keep the identifiers.
* daily ``kind`` prefixes events with ``📰 `` (news) or ``🏁 `` (ctf); weekly
  ``kind`` is ignored.
* vulnerability paragraphs, in order: ``context`` (when present and non-blank;
  legacy archives without it still render), ``what``, ``why``, ``action``, one
  status/preconditions paragraph, then the optional follow-up paragraph.
* the status/preconditions paragraph starts with
  ``STATUS_SENTENCES[status]`` (unexpected enum values fall back to
  ``该漏洞的利用状态为 <status>。``) and then appends ``status_note`` and
  ``preconditions`` when present.  Parts are joined as sentences: a single
  space is inserted before the next part when the text so far does not end
  with sentence punctuation ``。！？.!?；;``; field text is neither stripped
  nor rewritten.
* a paper renders ``contribution``, ``why``, optional ``boundary`` and the
  optional follow-up paragraph; an incident renders ``what``, ``why`` and the
  optional follow-up paragraph.
* ``follow_up_reason`` is its own paragraph when ``follow_up`` is ``true`` and
  the reason is non-blank; it has no prefix.
* a paper with ``first_published == "unknown"`` renders ``时间未确认``.
* ``sources[].title``, weekly ``tags`` and ``follow_up`` without a usable
  reason are not expanded.
* a ``deep_dive`` mapping is appended after the main report body (including
  the weekly judgment) and before the footer only when its ``status`` is
  ``"published"``; any other status or ``None`` leaves the main report
  byte-identical.  A published segment renders as heading, serial header,
  title, four body paragraphs and sources, each separated by one blank line,
  with no labels.

List sections whose status is not ``"ok"`` (``failed`` or ``skipped``) keep
their heading and show ``FAILED_SECTION_NOTE``; a weekly ``judgment`` that is
missing or not ``"ok"`` is omitted entirely.

Invalid archived state (unknown report type, missing header data, malformed
sections, malformed published ``deep_dive``) raises ``ValueError``.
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

#: Natural status sentences used in vulnerability prose paragraphs.
STATUS_SENTENCES: dict[str, str] = {
    "in_wild": "该漏洞已发现在野利用。",
    "poc": "该漏洞已有公开 PoC，但尚未确认在野利用。",
    "disclosed": "目前仅有披露与补丁，尚未见公开利用。",
    "disputed": "该漏洞的影响或定级存在争议。",
    "unknown": "该漏洞的利用状态尚不明确。",
}

#: Sentence-ending punctuation after which no separating space is inserted.
_SENTENCE_PUNCTUATION: tuple[str, ...] = ("。", "！", "？", ".", "!", "?", "；", ";")

HEADING_RULE = "━━━━"
FOOTER_DIVIDER = "━━━━━━━━━━━━━━━━━━━━"
FOOTER_TEXT = "Powered by Claude Code | 自动生成"

TITLE_WEEKLY_PREFIX = "网安周报"
TITLE_DAILY_PREFIX = "网安每日早报"
EXTENDED_SUFFIX = " [特别加长版]"
SUMMARY_PREFIX = "📌 本窗口主线："
FAILED_SECTION_NOTE = "（本期未通过校验，暂缺）"

JUDGMENT_HEADING = "本周判断"
DEEP_DIVE_HEADING = "长篇解读"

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


def _non_blank_text(value: object) -> str | None:
    """Return ``value`` unchanged when it is a non-blank string, else ``None``."""
    if isinstance(value, str) and value.strip():
        return value
    return None


def _follow_up_paragraphs(item: Mapping[str, Any]) -> list[str]:
    if item.get("follow_up") is not True:
        return []
    reason = _non_blank_text(item.get("follow_up_reason"))
    return [reason] if reason is not None else []


def _join_sentences(parts: Sequence[str]) -> str:
    """Append parts with a single space when the text so far has no final punctuation."""
    text = ""
    for part in parts:
        if text and not text.endswith(_SENTENCE_PUNCTUATION):
            text += " "
        text += part
    return text


def _status_paragraph(item: Mapping[str, Any]) -> str:
    raw_status = item["status"]
    sentence = STATUS_SENTENCES.get(raw_status, f"该漏洞的利用状态为 {raw_status}。")
    parts = [sentence]
    for key in ("status_note", "preconditions"):
        part = _non_blank_text(item.get(key))
        if part is not None:
            parts.append(part)
    return _join_sentences(parts)


def _item_lines(
    title: str, paragraphs: Sequence[str], sources: Sequence[str]
) -> list[str]:
    """Title, then blank-separated prose paragraphs, then a blank line and sources."""
    lines = [title]
    for paragraph in paragraphs:
        lines.extend(["", paragraph])
    if sources:
        lines.extend(["", *sources])
    return lines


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
    paragraphs: list[str] = []
    context = _non_blank_text(item.get("context"))
    if context is not None:
        paragraphs.append(context)
    paragraphs.extend(
        [
            str(item["what"]),
            str(item["why"]),
            str(item["action"]),
            _status_paragraph(item),
        ]
    )
    paragraphs.extend(_follow_up_paragraphs(item))
    return _item_lines(
        f"【{'·'.join(labels)}】{display_title}", paragraphs, _sources_lines(item)
    )


def _render_paper(item: Mapping[str, Any]) -> list[str]:
    title = f"{item['title']}（{item['venue']}，{_published_display(item['first_published'])}）"
    paragraphs = [str(item["contribution"]), str(item["why"])]
    boundary = _non_blank_text(item.get("boundary"))
    if boundary is not None:
        paragraphs.append(boundary)
    paragraphs.extend(_follow_up_paragraphs(item))
    return _item_lines(title, paragraphs, _sources_lines(item))


def _render_incident(item: Mapping[str, Any], *, daily: bool) -> list[str]:
    prefix = ""
    if daily:
        kind = item.get("kind")
        if kind == "news":
            prefix = "📰 "
        elif kind == "ctf":
            prefix = "🏁 "
    paragraphs = [str(item["what"]), str(item["why"])]
    paragraphs.extend(_follow_up_paragraphs(item))
    return _item_lines(f"{prefix}{item['title']}", paragraphs, _sources_lines(item))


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


def _deep_dive_text(deep_dive: Mapping[str, Any], key: str) -> str:
    value = deep_dive.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"deep_dive.{key} 必须是非空字符串")
    return value.strip()


def _deep_dive_segment(deep_dive: Mapping[str, Any]) -> tuple[int, int]:
    segment = deep_dive.get("segment")
    total_segments = deep_dive.get("total_segments")
    if (
        isinstance(segment, bool)
        or not isinstance(segment, int)
        or isinstance(total_segments, bool)
        or not isinstance(total_segments, int)
        or segment < 1
        or total_segments < 1
        or segment > total_segments
    ):
        raise ValueError(
            "deep_dive 的 segment/total_segments 必须是 1 ≤ segment ≤ total_segments 的整数"
        )
    return segment, total_segments


def _deep_dive_sources(deep_dive: Mapping[str, Any]) -> list[str]:
    raw_sources = deep_dive.get("sources")
    if not isinstance(raw_sources, list) or not raw_sources:
        raise ValueError("deep_dive.sources 必须是非空数组")
    urls: list[str] = []
    for source in raw_sources:
        if not isinstance(source, Mapping):
            raise ValueError("deep_dive.sources 的条目必须是对象")
        url = source.get("url")
        if not isinstance(url, str) or not url.strip():
            raise ValueError("deep_dive.sources[].url 必须是非空字符串")
        urls.append(url.strip())
    return urls


def render_deep_dive(deep_dive: Mapping[str, Any]) -> str:
    """Render an archived published deep-dive segment as a Markdown block.

    Returns the block ending in a single ``\\n`` (no footer).  The segment is
    rendered as heading, serial header, title, four body paragraphs and source
    lines, separated by single blank lines and carrying no fill-in labels.
    Text fields are stripped of surrounding whitespace and otherwise emitted
    verbatim.  Raises ``ValueError`` unless ``status`` is ``"published"`` and
    the rendered fields are well formed.
    """
    if not isinstance(deep_dive, Mapping):
        raise ValueError("render_deep_dive 需要对象（Mapping）")
    if deep_dive.get("status") != "published":
        raise ValueError("render_deep_dive 仅渲染 status='published' 的长篇解读")
    segment, total_segments = _deep_dive_segment(deep_dive)
    topic_title = _deep_dive_text(deep_dive, "topic_title")
    title = _deep_dive_text(deep_dive, "title")
    background = _deep_dive_text(deep_dive, "background")
    analysis = _deep_dive_text(deep_dive, "analysis")
    impact = _deep_dive_text(deep_dive, "impact")
    outlook = _deep_dive_text(deep_dive, "outlook")
    urls = _deep_dive_sources(deep_dive)
    lines = [
        _heading(DEEP_DIVE_HEADING),
        "",
        f"【连载 {segment}/{total_segments}】{topic_title}",
        "",
        title,
        "",
        background,
        "",
        analysis,
        "",
        impact,
        "",
        outlook,
        "",
    ]
    lines.extend(f"→ {url}" for url in urls)
    return "\n".join(lines) + "\n"


def _deep_dive_block(value: object) -> list[str] | None:
    """Deep-dive block lines for a published segment; ``None`` when not published."""
    if not isinstance(value, Mapping) or value.get("status") != "published":
        return None
    return render_deep_dive(value).splitlines()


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
    deep_dive = _deep_dive_block(report.get("deep_dive"))
    if deep_dive is not None:
        blocks.append(deep_dive)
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
    """Render archived briefing state as deterministic prose Markdown.

    The output ends in a single ``\\n``.  Raises ``ValueError`` when the
    archived state is structurally invalid.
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
