"""Rendering tests for ``briefing.render`` (deterministic prose Markdown from archived state)."""

from __future__ import annotations

from typing import Any

import pytest

from briefing.render import (
    DEEP_DIVE_HEADING,
    FOOTER_DIVIDER,
    FOOTER_TEXT,
    SEVERITY_LABELS,
    STATUS_LABELS,
    STATUS_SENTENCES,
    render_deep_dive,
    render_report,
)

WEEKLY_WINDOW = {
    "start": "2026-12-19T06:00:00+08:00",
    "end": "2026-12-26T06:00:00+08:00",
}
DAILY_WINDOW = {
    "start": "2026-11-10T06:00:00+08:00",
    "end": "2026-11-11T06:00:00+08:00",
}
FOOTER = "━━━━━━━━━━━━━━━━━━━━\nPowered by Claude Code | 自动生成"
PLACEHOLDER = "（本期未通过校验，暂缺）"

#: Fill-in-the-blank labels that must never appear in rendered prose.
FORBIDDEN_LABELS = (
    "是什么：",
    "为什么重要：",
    "现在能做什么：",
    "状态：",
    "前提/不受影响：",
    "贡献：",
    "边界：",
    "发生了什么：",
    "跟进：",
    "标题：",
    "背景/时间线：",
    "技术/事件拆解：",
    "影响/争议/未知：",
    "下一步观察：",
)


def _assert_no_labels(text: str) -> None:
    for label in FORBIDDEN_LABELS:
        assert label not in text, f"fill-in label leaked: {label}"


def vuln(**overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "title": "示例漏洞",
        "severity": "high",
        "first_published": "2026-12-21",
        "context": "受影响的组件是示例网关，用于统一接入外部流量。",
        "what": "这是漏洞说明。",
        "why": "影响面大。",
        "action": "尽快升级。",
        "status": "in_wild",
        "preconditions": "无特殊前提。",
        "sources": [{"url": "https://example.com/vuln-1"}],
    }
    item.update(overrides)
    return item


def paper(**overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "title": "示例论文",
        "venue": "USENIX Security 2026",
        "first_published": "2026-12-22",
        "contribution": "提出新方法。",
        "why": "揭示新风险。",
        "sources": [{"url": "https://example.com/paper-1"}],
    }
    item.update(overrides)
    return item


def incident(**overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "title": "示例事件",
        "first_published": "2026-12-22",
        "what": "某公司遭攻击。",
        "why": "影响大量用户。",
        "sources": [{"url": "https://example.com/incident-1"}],
    }
    item.update(overrides)
    return item


def deep_dive(**overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "status": "published",
        "topic_id": "topic-2026-12-26-01",
        "topic_title": "示例专题",
        "title": "示例长篇解读",
        "segment": 2,
        "total_segments": 3,
        "background": "背景与时间线内容。",
        "analysis": "技术/事件拆解内容。",
        "impact": "影响与争议内容。",
        "outlook": "下一步观察内容。",
        "sources": [
            {"url": "https://example.com/deep-1", "title": "来源一"},
            {"url": "https://example.com/deep-2"},
        ],
    }
    item.update(overrides)
    return item


EXPECTED_DEEP_DIVE_BLOCK = (
    "━━━━ 长篇解读 ━━━━\n"
    "\n"
    "【连载 2/3】示例专题\n"
    "\n"
    "示例长篇解读\n"
    "\n"
    "背景与时间线内容。\n"
    "\n"
    "技术/事件拆解内容。\n"
    "\n"
    "影响与争议内容。\n"
    "\n"
    "下一步观察内容。\n"
    "\n"
    "→ https://example.com/deep-1\n"
    "→ https://example.com/deep-2\n"
)


def archived_weekly(**overrides: Any) -> dict[str, Any]:
    state: dict[str, Any] = {
        "schema_version": 1,
        "report_type": "weekly",
        "publish_date": "2026-12-26",
        "window": dict(WEEKLY_WINDOW),
        "sections": {
            "vulnerabilities": {"status": "ok", "items": [vuln()], "empty_note": None},
            "papers": {"status": "ok", "items": [paper()], "empty_note": None},
            "incidents": {"status": "ok", "items": [incident()], "empty_note": None},
            "judgment": {"status": "ok", "text": "本周判断。"},
        },
        "deep_dive": None,
    }
    state.update(overrides)
    return state


def archived_daily(**overrides: Any) -> dict[str, Any]:
    state: dict[str, Any] = {
        "schema_version": 1,
        "report_type": "daily",
        "publish_date": "2026-11-11",
        "window": dict(DAILY_WINDOW),
        "sections": {
            "vulnerabilities": {"status": "ok", "items": [vuln()], "empty_note": None},
            "papers": {"status": "ok", "items": [paper()], "empty_note": None},
            "news_ctf": {"status": "ok", "items": [incident()], "empty_note": None},
        },
    }
    state.update(overrides)
    return state


# ---------------------------------------------------------------------------
# Golden outputs
# ---------------------------------------------------------------------------


def test_weekly_golden_output() -> None:
    state = archived_weekly(
        sections={
            "vulnerabilities": {
                "status": "ok",
                "items": [
                    vuln(
                        title="示例漏洞",
                        severity="critical",
                        status="in_wild",
                        status_note="仅针对特定版本",
                        preconditions="仅 1.x 版本受影响。",
                        tags=["EDUSRC"],
                        cve_ids=["CVE-2026-10001", "CNVD-2026-20002"],
                        follow_up=True,
                        follow_up_reason="上期已报道，本期有更新",
                        sources=[
                            {"url": "https://example.com/vuln-1", "title": "来源一"},
                            {"url": "https://example.com/vuln-2"},
                        ],
                    )
                ],
                "empty_note": None,
            },
            "papers": {
                "status": "ok",
                "items": [
                    paper(
                        boundary="仅限模拟环境。",
                        follow_up=True,
                        follow_up_reason="续报",
                    )
                ],
                "empty_note": None,
            },
            "incidents": {
                "status": "ok",
                "items": [incident(kind="ctf")],
                "empty_note": None,
            },
            "judgment": {"status": "ok", "text": "本周主线是……"},
        }
    )
    expected = (
        "网安周报 | 2026-12-19 → 2026-12-26\n"
        "\n"
        "━━━━ 一、重大漏洞 ━━━━\n"
        "\n"
        "【严重】CVE-2026-10001 / CNVD-2026-20002 — 示例漏洞\n"
        "\n"
        "受影响的组件是示例网关，用于统一接入外部流量。\n"
        "\n"
        "这是漏洞说明。\n"
        "\n"
        "影响面大。\n"
        "\n"
        "尽快升级。\n"
        "\n"
        "该漏洞已发现在野利用。仅针对特定版本 仅 1.x 版本受影响。\n"
        "\n"
        "上期已报道，本期有更新\n"
        "\n"
        "→ https://example.com/vuln-1\n"
        "→ https://example.com/vuln-2\n"
        "\n"
        "━━━━ 二、学术进展 ━━━━\n"
        "\n"
        "示例论文（USENIX Security 2026，2026-12-22）\n"
        "\n"
        "提出新方法。\n"
        "\n"
        "揭示新风险。\n"
        "\n"
        "仅限模拟环境。\n"
        "\n"
        "续报\n"
        "\n"
        "→ https://example.com/paper-1\n"
        "\n"
        "━━━━ 三、安全事件 ━━━━\n"
        "\n"
        "示例事件\n"
        "\n"
        "某公司遭攻击。\n"
        "\n"
        "影响大量用户。\n"
        "\n"
        "→ https://example.com/incident-1\n"
        "\n"
        "━━━━ 本周判断 ━━━━\n"
        "\n"
        "本周主线是……\n"
        "\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Powered by Claude Code | 自动生成\n"
    )
    output = render_report(state)
    assert output == expected
    _assert_no_labels(output)
    assert "\n\n\n" not in output
    # Fields that are deliberately not expanded.
    assert "follow_up" not in output
    assert "EDUSRC" not in output  # weekly tags are not rendered
    assert "来源一" not in output  # source titles are not rendered
    assert "ctf" not in output  # weekly kind is not rendered
    assert "2026-12-21" not in output  # vulnerability first_published is not rendered
    assert "学习点" not in output


def test_daily_golden_output_with_summary_and_extended() -> None:
    state = archived_daily(
        summary="微软补丁日与 hyperglass 事件。",
        extended=True,
        sections={
            "vulnerabilities": {
                "status": "ok",
                "items": [
                    vuln(
                        severity="high",
                        status="poc",
                        tags=["EDUSRC", "KEV"],
                        cve_ids=["CVE-2026-10001", "CNVD-2026-20002"],
                        follow_up=True,
                        follow_up_reason="上期已报道，本期有补充",
                        sources=[{"url": "https://example.com/vuln-1"}],
                    )
                ],
                "empty_note": None,
            },
            "papers": {"status": "ok", "items": [], "empty_note": "本期无论文。"},
            "news_ctf": {
                "status": "ok",
                "items": [
                    incident(
                        title="示例资讯",
                        what="某平台出现大规模凭据泄露。",
                        why="影响大量用户。",
                        kind="news",
                        follow_up=True,
                        follow_up_reason="上期已报道",
                        sources=[{"url": "https://example.com/incident-1"}],
                    ),
                    incident(
                        title="示例 CTF",
                        what="CTF 发生了什么。",
                        why="CTF 为什么重要。",
                        kind="ctf",
                        sources=[{"url": "https://example.com/incident-2"}],
                    ),
                ],
                "empty_note": None,
            },
        },
    )
    expected = (
        "网安每日早报 | 2026-11-11 [特别加长版]\n"
        "\n"
        "📌 本窗口主线：微软补丁日与 hyperglass 事件。\n"
        "\n"
        "━━━━ 漏洞情报 ━━━━\n"
        "\n"
        "【高危·EDUSRC·KEV】CVE-2026-10001 / CNVD-2026-20002 — 示例漏洞\n"
        "\n"
        "受影响的组件是示例网关，用于统一接入外部流量。\n"
        "\n"
        "这是漏洞说明。\n"
        "\n"
        "影响面大。\n"
        "\n"
        "尽快升级。\n"
        "\n"
        "该漏洞已有公开 PoC，但尚未确认在野利用。无特殊前提。\n"
        "\n"
        "上期已报道，本期有补充\n"
        "\n"
        "→ https://example.com/vuln-1\n"
        "\n"
        "━━━━ 学术论文 ━━━━\n"
        "\n"
        "本期无论文。\n"
        "\n"
        "━━━━ 安全资讯 & CTF ━━━━\n"
        "\n"
        "📰 示例资讯\n"
        "\n"
        "某平台出现大规模凭据泄露。\n"
        "\n"
        "影响大量用户。\n"
        "\n"
        "上期已报道\n"
        "\n"
        "→ https://example.com/incident-1\n"
        "\n"
        "🏁 示例 CTF\n"
        "\n"
        "CTF 发生了什么。\n"
        "\n"
        "CTF 为什么重要。\n"
        "\n"
        "→ https://example.com/incident-2\n"
        "\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Powered by Claude Code | 自动生成\n"
    )
    output = render_report(state)
    assert output == expected
    _assert_no_labels(output)
    assert "\n\n\n" not in output
    assert "学习点" not in output
    assert "follow_up" not in output
    assert "2026-12-21" not in output  # daily vulnerability first_published is not rendered


def test_footer_constants_match_taskbook() -> None:
    assert FOOTER_DIVIDER == "━━━━━━━━━━━━━━━━━━━━"
    assert FOOTER_TEXT == "Powered by Claude Code | 自动生成"
    assert f"{FOOTER_DIVIDER}\n{FOOTER_TEXT}" == FOOTER
    assert len(FOOTER_DIVIDER) == 20


# ---------------------------------------------------------------------------
# Titles, summary, extended
# ---------------------------------------------------------------------------


def test_weekly_title_uses_window_dates_from_iso_window() -> None:
    state = archived_weekly(
        window={
            "start": "2026-12-18T22:00:00+00:00",
            "end": "2026-12-25T22:00:00+00:00",
        }
    )
    output = render_report(state)
    assert output.splitlines()[0] == "网安周报 | 2026-12-18 → 2026-12-25"


def test_weekly_ignores_daily_only_summary_and_extended_fields() -> None:
    state = archived_weekly(summary="不应出现在周报", extended=True)
    output = render_report(state)
    assert output.splitlines()[0] == "网安周报 | 2026-12-19 → 2026-12-26"
    assert "📌" not in output
    assert "不应出现在周报" not in output
    assert "特别加长版" not in output


def test_daily_defaults_without_extended_or_summary() -> None:
    output = render_report(archived_daily())
    assert output.startswith("网安每日早报 | 2026-11-11\n\n━━━━ 漏洞情报 ━━━━\n")
    assert "特别加长版" not in output
    assert "📌" not in output


def test_daily_summary_with_extended_false_has_no_suffix() -> None:
    state = archived_daily(summary="仅主线", extended=False)
    output = render_report(state)
    assert output.startswith(
        "网安每日早报 | 2026-11-11\n\n📌 本窗口主线：仅主线\n\n━━━━ 漏洞情报 ━━━━\n"
    )
    assert "特别加长版" not in output


def test_daily_extended_true_without_summary() -> None:
    state = archived_daily(extended=True)
    output = render_report(state)
    assert output.startswith("网安每日早报 | 2026-11-11 [特别加长版]\n\n━━━━ 漏洞情报")
    assert "📌" not in output


# ---------------------------------------------------------------------------
# Legend mappings and daily tags
# ---------------------------------------------------------------------------


def test_constant_mappings_match_spec() -> None:
    assert SEVERITY_LABELS == {
        "critical": "严重",
        "high": "高危",
        "medium": "中危",
        "low": "低危",
        "unknown": "未分级",
    }
    assert STATUS_SENTENCES == {
        "in_wild": "该漏洞已发现在野利用。",
        "poc": "该漏洞已有公开 PoC，但尚未确认在野利用。",
        "disclosed": "目前仅有披露与补丁，尚未见公开利用。",
        "disputed": "该漏洞的影响或定级存在争议。",
        "unknown": "该漏洞的利用状态尚不明确。",
    }
    # Retained for API compatibility; prose rendering no longer emits these labels.
    assert STATUS_LABELS == {
        "in_wild": "已发现在野利用",
        "poc": "PoC 已公开",
        "disclosed": "仅披露/已修复",
        "disputed": "有争议",
        "unknown": "状态未明",
    }


@pytest.mark.parametrize(
    ("severity", "label"),
    [
        ("critical", "严重"),
        ("high", "高危"),
        ("medium", "中危"),
        ("low", "低危"),
        ("unknown", "未分级"),
    ],
)
def test_severity_labels_render(severity: str, label: str) -> None:
    state = archived_weekly()
    state["sections"]["vulnerabilities"]["items"] = [vuln(severity=severity)]
    assert f"\n【{label}】示例漏洞\n" in render_report(state)


@pytest.mark.parametrize(
    ("status", "sentence"),
    [
        ("in_wild", "该漏洞已发现在野利用。"),
        ("poc", "该漏洞已有公开 PoC，但尚未确认在野利用。"),
        ("disclosed", "目前仅有披露与补丁，尚未见公开利用。"),
        ("disputed", "该漏洞的影响或定级存在争议。"),
        ("unknown", "该漏洞的利用状态尚不明确。"),
    ],
)
def test_status_sentences_render(status: str, sentence: str) -> None:
    state = archived_weekly()
    state["sections"]["vulnerabilities"]["items"] = [vuln(status=status)]
    output = render_report(state)
    assert f"\n{sentence}无特殊前提。\n" in output
    _assert_no_labels(output)


def test_unexpected_status_falls_back_to_natural_sentence() -> None:
    state = archived_weekly()
    state["sections"]["vulnerabilities"]["items"] = [vuln(status="with_patch")]
    output = render_report(state)
    assert "\n该漏洞的利用状态为 with_patch。无特殊前提。\n" in output
    _assert_no_labels(output)


@pytest.mark.parametrize(
    ("note", "separator"),
    [
        ("仅针对特定版本", " "),
        ("仅针对特定版本。", ""),
        ("仅针对特定版本！", ""),
        ("仅针对特定版本？", ""),
        ("Only 1.x.", ""),
        ("Only 1.x!", ""),
        ("Only 1.x?", ""),
        ("仅针对特定版本；", ""),
        ("Only 1.x;", ""),
    ],
)
def test_status_note_and_preconditions_are_joined_as_sentences(
    note: str, separator: str
) -> None:
    state = archived_weekly()
    state["sections"]["vulnerabilities"]["items"] = [
        vuln(status="in_wild", status_note=note, preconditions="仅 1.x 版本受影响。")
    ]
    output = render_report(state)
    expected = f"该漏洞已发现在野利用。{note}{separator}仅 1.x 版本受影响。"
    assert f"\n{expected}\n" in output


def test_status_paragraph_preserves_field_text_unchanged() -> None:
    state = archived_weekly()
    state["sections"]["vulnerabilities"]["items"] = [
        vuln(status_note=" 仅特定版本", preconditions="仅 1.x 版本受影响。 ")
    ]
    output = render_report(state)
    expected = "该漏洞已发现在野利用。 仅特定版本 仅 1.x 版本受影响。 "
    assert f"\n{expected}\n" in output


@pytest.mark.parametrize("status_note", [None, "", "   "])
def test_empty_status_note_is_omitted(status_note: object) -> None:
    state = archived_weekly()
    state["sections"]["vulnerabilities"]["items"] = [
        vuln(status="poc", status_note=status_note)
    ]
    output = render_report(state)
    assert "\n该漏洞已有公开 PoC，但尚未确认在野利用。无特殊前提。\n" in output
    assert "状态：" not in output


def test_daily_tags_variants() -> None:
    state = archived_daily()
    state["sections"]["vulnerabilities"]["items"] = [
        vuln(title="单标签", severity="high", tags=["EDUSRC"]),
        vuln(title="多标签", severity="medium", tags=["EDUSRC", "CNVD"]),
        vuln(title="空标签", severity="low", tags=[]),
        vuln(title="无标签", severity="unknown"),
    ]
    output = render_report(state)
    assert "【高危·EDUSRC】单标签" in output
    assert "【中危·EDUSRC·CNVD】多标签" in output
    assert "【低危】空标签" in output
    assert "【未分级】无标签" in output


# ---------------------------------------------------------------------------
# context (new component-background paragraph)
# ---------------------------------------------------------------------------


def test_context_renders_as_first_paragraph_before_what() -> None:
    state = archived_weekly()
    state["sections"]["vulnerabilities"]["items"] = [
        vuln(
            context="示例组件是媒体资产管理服务器，常用于影视后期团队。",
            what="漏洞根因在认证缺失。",
        )
    ]
    output = render_report(state)
    block = (
        "【高危】示例漏洞\n"
        "\n"
        "示例组件是媒体资产管理服务器，常用于影视后期团队。\n"
        "\n"
        "漏洞根因在认证缺失。\n"
        "\n"
        "影响面大。\n"
        "\n"
        "尽快升级。\n"
        "\n"
        "该漏洞已发现在野利用。无特殊前提。\n"
        "\n"
        "→ https://example.com/vuln-1\n"
    )
    assert block in output
    _assert_no_labels(output)


def test_legacy_archive_without_context_still_renders() -> None:
    block = (
        "【高危】示例漏洞\n"
        "\n"
        "这是漏洞说明。\n"
        "\n"
        "影响面大。\n"
        "\n"
        "尽快升级。\n"
        "\n"
        "该漏洞已发现在野利用。无特殊前提。\n"
        "\n"
        "→ https://example.com/vuln-1\n"
    )
    for factory in (archived_weekly, archived_daily):
        legacy = vuln()
        del legacy["context"]
        state = factory()
        state["sections"]["vulnerabilities"]["items"] = [legacy]
        output = render_report(state)
        assert block in output
        assert "\n\n\n" not in output


@pytest.mark.parametrize("context", [None, "", "   "])
def test_blank_context_is_omitted(context: object) -> None:
    state = archived_weekly()
    state["sections"]["vulnerabilities"]["items"] = [vuln(context=context)]
    output = render_report(state)
    assert "【高危】示例漏洞\n\n这是漏洞说明。\n" in output
    assert "\n\n\n" not in output


# ---------------------------------------------------------------------------
# cve_ids carry-over
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "expected_line"),
    [
        ({"title": "普通标题"}, "【高危】普通标题"),
        ({"title": "普通标题", "cve_ids": []}, "【高危】普通标题"),
        (
            {"title": "普通标题", "cve_ids": ["CVE-2026-10001"]},
            "【高危】CVE-2026-10001 — 普通标题",
        ),
        (
            {"title": "CVE-2026-10001 漏洞", "cve_ids": ["CVE-2026-10001"]},
            "【高危】CVE-2026-10001 漏洞",
        ),
        (
            {"title": "cve-2026-10001 漏洞", "cve_ids": ["CVE-2026-10001"]},
            "【高危】cve-2026-10001 漏洞",
        ),
        (
            {
                "title": "CVE-2026-10001 漏洞",
                "cve_ids": ["CVE-2026-10001", "CNVD-2026-20002"],
            },
            "【高危】CNVD-2026-20002 — CVE-2026-10001 漏洞",
        ),
        (
            {
                "title": "普通标题",
                "cve_ids": [
                    "CVE-2026-10001",
                    "CNVD-2026-20002",
                    "GHSA-h42g-x9f9-rgvr",
                ],
            },
            "【高危】CVE-2026-10001 / CNVD-2026-20002 / GHSA-h42g-x9f9-rgvr — 普通标题",
        ),
        (
            {"title": "普通标题", "cve_ids": ["CVE-2026-10001", "CVE-2026-10001"]},
            "【高危】CVE-2026-10001 — 普通标题",
        ),
        (
            # Title contains a longer identifier: CVE-2026-10001 is still missing.
            {"title": "CVE-2026-100012 漏洞", "cve_ids": ["CVE-2026-10001"]},
            "【高危】CVE-2026-10001 — CVE-2026-100012 漏洞",
        ),
    ],
)
def test_cve_ids_are_prefixed_only_when_missing_from_title(
    overrides: dict[str, Any], expected_line: str
) -> None:
    state = archived_weekly()
    state["sections"]["vulnerabilities"]["items"] = [vuln(**overrides)]
    output = render_report(state)
    assert f"\n{expected_line}\n" in output


def test_cve_ids_prefix_combines_with_daily_tags() -> None:
    state = archived_daily()
    state["sections"]["vulnerabilities"]["items"] = [
        vuln(
            title="普通标题",
            severity="high",
            tags=["EDUSRC"],
            cve_ids=["CVE-2026-10001", "CNVD-2026-20002"],
        )
    ]
    output = render_report(state)
    assert "【高危·EDUSRC】CVE-2026-10001 / CNVD-2026-20002 — 普通标题" in output


# ---------------------------------------------------------------------------
# follow_up reason visibility
# ---------------------------------------------------------------------------


def test_follow_up_reason_is_own_unlabeled_paragraph_for_vulnerability() -> None:
    state = archived_weekly()
    state["sections"]["vulnerabilities"]["items"] = [
        vuln(follow_up=True, follow_up_reason="上期已报道。")
    ]
    output = render_report(state)
    assert (
        "\n该漏洞已发现在野利用。无特殊前提。\n"
        "\n"
        "上期已报道。\n"
        "\n"
        "→ https://example.com/vuln-1\n"
    ) in output
    _assert_no_labels(output)


def test_follow_up_reason_is_own_unlabeled_paragraph_for_paper() -> None:
    state = archived_weekly()
    state["sections"]["papers"]["items"] = [
        paper(follow_up=True, follow_up_reason="续报"),
        paper(
            title="有边界论文",
            boundary="仅限模拟环境。",
            follow_up=True,
            follow_up_reason="继续跟踪",
        ),
    ]
    output = render_report(state)
    assert (
        "\n揭示新风险。\n"
        "\n"
        "续报\n"
        "\n"
        "→ https://example.com/paper-1\n"
    ) in output
    assert (
        "\n仅限模拟环境。\n"
        "\n"
        "继续跟踪\n"
        "\n"
        "→ https://example.com/paper-1\n"
    ) in output
    _assert_no_labels(output)


def test_follow_up_reason_is_own_unlabeled_paragraph_for_incident() -> None:
    state = archived_daily()
    state["sections"]["news_ctf"]["items"] = [
        incident(kind="news", follow_up=True, follow_up_reason="上期已报道")
    ]
    output = render_report(state)
    assert (
        "\n影响大量用户。\n"
        "\n"
        "上期已报道\n"
        "\n"
        "→ https://example.com/incident-1\n"
    ) in output
    _assert_no_labels(output)


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"follow_up": False, "follow_up_reason": "不应出现"},
        {"follow_up": True},
        {"follow_up": True, "follow_up_reason": ""},
        {"follow_up": True, "follow_up_reason": "   "},
        {"follow_up": "true", "follow_up_reason": "不应出现"},
    ],
)
def test_follow_up_reason_is_not_rendered_without_true_and_non_blank_reason(
    overrides: dict[str, Any],
) -> None:
    state = archived_weekly()
    state["sections"]["vulnerabilities"]["items"] = [vuln(**overrides)]
    output = render_report(state)
    assert "跟进：" not in output
    assert "不应出现" not in output
    assert "\n\n\n" not in output
    _assert_no_labels(output)


# ---------------------------------------------------------------------------
# Daily event kind prefixes and paper unknown time
# ---------------------------------------------------------------------------


def test_daily_event_kind_prefixes() -> None:
    state = archived_daily()
    state["sections"]["news_ctf"]["items"] = [
        incident(title="资讯一", kind="news"),
        incident(title="比赛一", kind="ctf"),
        incident(title="无类型一"),
    ]
    output = render_report(state)
    assert "\n📰 资讯一\n" in output
    assert "\n🏁 比赛一\n" in output
    assert "\n无类型一\n" in output
    assert "📰 无类型一" not in output
    assert "🏁 无类型一" not in output


def test_weekly_ignores_kind_prefixes() -> None:
    state = archived_weekly()
    state["sections"]["incidents"]["items"] = [
        incident(title="资讯一", kind="news"),
        incident(title="比赛一", kind="ctf"),
    ]
    output = render_report(state)
    assert "\n资讯一\n" in output
    assert "\n比赛一\n" in output
    assert "📰" not in output
    assert "🏁" not in output


def test_paper_unknown_first_published_shows_unconfirmed_time() -> None:
    state = archived_daily()
    state["sections"]["papers"]["items"] = [
        paper(title="未知时间论文", venue="arXiv", first_published="unknown")
    ]
    output = render_report(state)
    assert "未知时间论文（arXiv，时间未确认）" in output
    assert "unknown" not in output


# ---------------------------------------------------------------------------
# Optional fields and verbatim text
# ---------------------------------------------------------------------------


def test_optional_fields_do_not_emit_labels_when_absent() -> None:
    state = archived_weekly()
    state["sections"]["vulnerabilities"]["items"] = [vuln(status="disclosed")]
    state["sections"]["papers"]["items"] = [paper()]
    output = render_report(state)
    assert "\n目前仅有披露与补丁，尚未见公开利用。无特殊前提。\n" in output
    assert "\n提出新方法。\n\n揭示新风险。\n\n→ https://example.com/paper-1\n" in output
    assert "边界：" not in output
    _assert_no_labels(output)


@pytest.mark.parametrize("boundary", [None, "", "   "])
def test_blank_boundary_is_omitted(boundary: object) -> None:
    state = archived_weekly()
    state["sections"]["papers"]["items"] = [paper(boundary=boundary)]
    output = render_report(state)
    assert "\n揭示新风险。\n\n→ https://example.com/paper-1\n" in output
    assert "\n\n\n" not in output


def test_text_fields_are_emitted_verbatim_without_escaping() -> None:
    raw = "保留 *星号*、_下划线_、`反引号`、[链接](https://example.com) 与 <tag> 原样。"
    state = archived_weekly()
    state["sections"]["vulnerabilities"]["items"] = [
        vuln(title="标题 *原样*", what=raw)
    ]
    output = render_report(state)
    assert "【高危】标题 *原样*\n" in output
    assert f"\n\n{raw}\n\n" in output
    assert "\\*" not in output
    assert "&lt;" not in output


# ---------------------------------------------------------------------------
# Failed / skipped / empty sections and judgment
# ---------------------------------------------------------------------------


def test_failed_section_keeps_heading_and_placeholder_without_leaking_items() -> None:
    state = archived_weekly()
    state["sections"]["papers"] = {
        "status": "failed",
        "items": [paper(title="不应出现的论文")],
        "empty_note": None,
    }
    output = render_report(state)
    assert f"━━━━ 二、学术进展 ━━━━\n\n{PLACEHOLDER}\n\n━━━━ 三、安全事件" in output
    assert "不应出现的论文" not in output


def test_daily_failed_section_renders_placeholder() -> None:
    state = archived_daily()
    state["sections"]["news_ctf"] = {
        "status": "failed",
        "items": [incident(title="不应出现的资讯")],
        "empty_note": None,
    }
    output = render_report(state)
    assert f"━━━━ 安全资讯 & CTF ━━━━\n\n{PLACEHOLDER}\n" in output
    assert "不应出现的资讯" not in output


def test_skipped_list_section_renders_placeholder() -> None:
    state = archived_weekly()
    state["sections"]["incidents"] = {"status": "skipped", "items": [], "empty_note": None}
    output = render_report(state)
    assert f"━━━━ 三、安全事件 ━━━━\n\n{PLACEHOLDER}\n" in output


def test_missing_section_entry_renders_placeholder() -> None:
    state = archived_weekly()
    del state["sections"]["papers"]
    output = render_report(state)
    assert f"━━━━ 二、学术进展 ━━━━\n\n{PLACEHOLDER}\n" in output


def test_empty_section_renders_empty_note() -> None:
    state = archived_weekly()
    state["sections"]["vulnerabilities"] = {
        "status": "ok",
        "items": [],
        "empty_note": "本周无达到门槛的漏洞。",
    }
    output = render_report(state)
    assert "━━━━ 一、重大漏洞 ━━━━\n\n本周无达到门槛的漏洞。\n\n━━━━ 二、学术进展" in output
    assert PLACEHOLDER not in output
    assert "【" not in output


@pytest.mark.parametrize(
    "judgment",
    [
        {"status": "failed", "text": "失败的判断"},
        {"status": "skipped", "text": "跳过的判断"},
        {"status": "ok", "text": ""},
    ],
)
def test_failed_skipped_or_empty_judgment_is_omitted(judgment: dict[str, Any]) -> None:
    state = archived_weekly()
    state["sections"]["judgment"] = judgment
    output = render_report(state)
    assert "本周判断" not in output
    assert "失败的判断" not in output
    assert "跳过的判断" not in output
    assert output.endswith(f"\n\n{FOOTER}\n")


def test_missing_judgment_is_omitted() -> None:
    state = archived_weekly()
    del state["sections"]["judgment"]
    output = render_report(state)
    assert "本周判断" not in output
    assert output.endswith(f"\n\n{FOOTER}\n")


def test_daily_never_renders_judgment_even_if_present_in_sections() -> None:
    state = archived_daily()
    state["sections"]["judgment"] = {"status": "ok", "text": "不应输出的判断"}
    output = render_report(state)
    assert "本周判断" not in output
    assert "不应输出的判断" not in output


def test_deep_dive_is_reserved_and_ignored() -> None:
    state = archived_weekly(deep_dive={"status": "ok", "text": "长篇解读内容"})
    output = render_report(state)
    assert "长篇解读内容" not in output
    assert "deep_dive" not in output


# ---------------------------------------------------------------------------
# Prose structure: paragraphs, separators, no fill-in labels
# ---------------------------------------------------------------------------


def test_each_item_title_is_followed_by_one_blank_line_before_prose() -> None:
    output = render_report(archived_weekly())
    assert "【高危】示例漏洞\n\n受影响的组件是示例网关，用于统一接入外部流量。\n" in output
    assert (
        "示例论文（USENIX Security 2026，2026-12-22）\n\n提出新方法。\n\n揭示新风险。\n"
    ) in output
    assert "示例事件\n\n某公司遭攻击。\n\n影响大量用户。\n" in output
    block = render_deep_dive(deep_dive())
    assert (
        "【连载 2/3】示例专题\n\n示例长篇解读\n\n背景与时间线内容。\n" in block
    )


def test_output_has_no_fill_in_labels_across_item_types_and_deep_dive() -> None:
    reasons = (
        "上期报道后新增在野利用证据。",
        "上期报道后补充了复现实验。",
        "上期报道后确认了影响范围。",
    )
    weekly = archived_weekly(
        sections={
            "vulnerabilities": {
                "status": "ok",
                "items": [
                    vuln(
                        status="disputed",
                        status_note="厂商与研究者对定级有分歧。",
                        follow_up=True,
                        follow_up_reason=reasons[0],
                    )
                ],
                "empty_note": None,
            },
            "papers": {
                "status": "ok",
                "items": [
                    paper(
                        boundary="仅限模拟环境。",
                        follow_up=True,
                        follow_up_reason=reasons[1],
                    )
                ],
                "empty_note": None,
            },
            "incidents": {
                "status": "ok",
                "items": [incident(follow_up=True, follow_up_reason=reasons[2])],
                "empty_note": None,
            },
            "judgment": {"status": "ok", "text": "本周判断。"},
        },
        deep_dive=deep_dive(),
    )
    output = render_report(weekly)
    _assert_no_labels(output)
    assert "\n\n\n" not in output
    for reason in reasons:
        assert f"\n\n{reason}\n\n" in output
    assert (
        "\n该漏洞的影响或定级存在争议。厂商与研究者对定级有分歧。无特殊前提。\n"
        in output
    )

    daily = archived_daily(
        sections={
            "vulnerabilities": {
                "status": "ok",
                "items": [
                    vuln(follow_up=True, follow_up_reason="上期报道后新增细节。")
                ],
                "empty_note": None,
            },
            "papers": {
                "status": "ok",
                "items": [paper(boundary="仅限模拟环境。")],
                "empty_note": None,
            },
            "news_ctf": {
                "status": "ok",
                "items": [
                    incident(
                        kind="news",
                        follow_up=True,
                        follow_up_reason="上期报道后新增确认。",
                    ),
                    incident(title="示例 CTF", kind="ctf"),
                ],
                "empty_note": None,
            },
        }
    )
    daily_output = render_report(daily)
    _assert_no_labels(daily_output)
    assert "\n\n\n" not in daily_output


# ---------------------------------------------------------------------------
# Deep dive (experimental weekly long-form segment)
# ---------------------------------------------------------------------------


def test_render_deep_dive_golden_block() -> None:
    block = render_deep_dive(deep_dive())
    assert block == EXPECTED_DEEP_DIVE_BLOCK
    assert block.startswith(f"━━━━ {DEEP_DIVE_HEADING} ━━━━\n\n")
    assert block.count("━━━━━━━━━━━━━━━━━━━━") == 0
    assert "\n\n\n" not in block
    _assert_no_labels(block)
    assert "deep_dive" not in block
    assert "topic-2026-12-26-01" not in block  # topic_id is archived, not rendered
    assert "来源一" not in block  # source titles are not rendered
    assert "学习点" not in block


def test_published_deep_dive_appended_after_judgment_before_footer() -> None:
    baseline = render_report(archived_weekly(deep_dive=None))
    output = render_report(archived_weekly(deep_dive=deep_dive()))
    block = render_deep_dive(deep_dive())

    footer_tail = f"\n\n{FOOTER}\n"
    assert baseline.endswith(footer_tail)
    expected = baseline[: -len(footer_tail)] + "\n\n" + block + "\n" + FOOTER + "\n"
    assert output == expected

    assert (
        output.index("本周判断。")
        < output.index(f"━━━━ {DEEP_DIVE_HEADING} ━━━━")
        < output.index(FOOTER_DIVIDER)
    )
    assert output.count(FOOTER_DIVIDER) == 1
    assert output.count(f"━━━━ {DEEP_DIVE_HEADING} ━━━━") == 1
    assert output.endswith(f"\n\n{FOOTER}\n")
    assert "学习点" not in output


@pytest.mark.parametrize(
    "deep_dive_value",
    [
        None,
        {"status": "skipped"},
        {"status": "skipped", "reason": "本期不生成"},
        {"status": "failed", "reason": "生成失败"},
        "not-a-mapping",
        ["not", "a", "mapping"],
    ],
    ids=["none", "skipped", "skipped-reason", "failed", "string", "list"],
)
def test_non_published_deep_dive_leaves_report_byte_identical(
    deep_dive_value: object,
) -> None:
    for factory in (archived_weekly, archived_daily):
        baseline = render_report(factory(deep_dive=None))
        output = render_report(factory(deep_dive=deep_dive_value))
        assert output == baseline
        assert DEEP_DIVE_HEADING not in output
        assert "本期不生成" not in output
        assert "生成失败" not in output


def test_published_deep_dive_is_ignored_in_daily_render() -> None:
    # Deep dive is a weekly-only feature; a crafted daily archive must not leak it.
    baseline = render_report(archived_daily(deep_dive=None))
    output = render_report(archived_daily(deep_dive=deep_dive()))
    assert output == baseline
    assert DEEP_DIVE_HEADING not in output


@pytest.mark.parametrize(
    ("segment", "total_segments"),
    [(1, 1), (1, 3), (3, 3), (10, 12)],
)
def test_published_deep_dive_segment_numbering(
    segment: int, total_segments: int
) -> None:
    state = archived_weekly(
        deep_dive=deep_dive(segment=segment, total_segments=total_segments)
    )
    output = render_report(state)
    assert f"【连载 {segment}/{total_segments}】示例专题\n" in output
    assert output.count("【连载 ") == 1


def test_deep_dive_multiple_sources_render_one_per_line_without_titles() -> None:
    block = render_deep_dive(
        deep_dive(
            sources=[
                {"url": " https://example.com/deep-1 ", "title": "不应渲染的来源标题"},
                {"url": "https://example.com/deep-2"},
                {"url": "https://example.com/deep-3"},
            ]
        )
    )
    assert block.endswith(
        "下一步观察内容。\n"
        "\n"
        "→ https://example.com/deep-1\n"
        "→ https://example.com/deep-2\n"
        "→ https://example.com/deep-3\n"
    )
    assert block.count("→ ") == 3
    assert "不应渲染的来源标题" not in block
    assert "来源一" not in block


def test_deep_dive_text_is_stripped_and_otherwise_verbatim() -> None:
    raw = "保留 *星号*、_下划线_、`反引号`、[链接](https://example.com) 与 <tag> 原样。"
    block = render_deep_dive(
        deep_dive(
            topic_title=" 专题 *原样* ",
            title=" 标题 *原样* ",
            background=f"  {raw}\n\n第二段。  ",
        )
    )
    assert "【连载 2/3】专题 *原样*\n" in block
    assert "\n\n标题 *原样*\n\n" in block
    # Only surrounding whitespace is stripped; internal blank lines and Markdown stay intact.
    assert f"\n\n{raw}\n\n第二段。\n\n" in block
    assert "\\*" not in block
    assert "&lt;" not in block
    assert " 标题" not in block
    _assert_no_labels(block)


def test_render_deep_dive_rejects_non_published_or_non_mapping() -> None:
    for value in (
        None,
        [],
        "published",
        {},
        {"status": "skipped"},
        {"status": "failed"},
    ):
        with pytest.raises(ValueError, match="render_deep_dive"):
            render_deep_dive(value)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"segment": 0}, "segment"),
        ({"segment": 4}, "segment"),
        ({"total_segments": 0}, "segment"),
        ({"segment": 4, "total_segments": 3}, "segment"),
        ({"segment": True}, "segment"),
        ({"segment": "2"}, "segment"),
        ({"total_segments": None}, "segment"),
        ({"topic_title": "  "}, "topic_title"),
        ({"title": 123}, "title"),
        ({"background": " \n "}, "background"),
        ({"analysis": None}, "analysis"),
        ({"impact": ""}, "impact"),
        ({"outlook": " "}, "outlook"),
        ({"sources": []}, "sources"),
        ({"sources": "https://example.com"}, "sources"),
        ({"sources": ["https://example.com"]}, "sources"),
        ({"sources": [{"url": "  "}]}, "sources"),
        ({"sources": [{"title": "没有 url"}]}, "sources"),
    ],
)
def test_render_deep_dive_rejects_malformed_published_segment(
    overrides: dict[str, Any], match: str
) -> None:
    with pytest.raises(ValueError, match=match):
        render_deep_dive(deep_dive(**overrides))


def test_render_report_propagates_malformed_published_deep_dive_error() -> None:
    state = archived_weekly(deep_dive=deep_dive(sources=[]))
    with pytest.raises(ValueError, match="deep_dive.sources"):
        render_report(state)


# ---------------------------------------------------------------------------
# Ordering, separators and footer
# ---------------------------------------------------------------------------


def test_section_order_is_fixed_regardless_of_input_order() -> None:
    weekly = archived_weekly()
    weekly["sections"] = dict(reversed(list(weekly["sections"].items())))
    output = render_report(weekly)
    positions = [
        output.index(heading)
        for heading in ("一、重大漏洞", "二、学术进展", "三、安全事件", "本周判断")
    ]
    assert positions == sorted(positions)

    daily = archived_daily()
    daily["sections"] = dict(reversed(list(daily["sections"].items())))
    daily_output = render_report(daily)
    daily_positions = [
        daily_output.index(heading)
        for heading in ("漏洞情报", "学术论文", "安全资讯 & CTF")
    ]
    assert daily_positions == sorted(daily_positions)


def test_item_order_and_blank_line_separation() -> None:
    state = archived_weekly()
    state["sections"]["vulnerabilities"]["items"] = [
        vuln(title="第一条"),
        vuln(title="第二条"),
    ]
    output = render_report(state)
    assert output.index("【高危】第一条") < output.index("【高危】第二条")
    assert "→ https://example.com/vuln-1\n\n【高危】第二条\n" in output
    assert "\n\n\n" not in output


def test_output_ends_with_exact_footer_and_single_trailing_newline() -> None:
    for state in (archived_weekly(), archived_daily()):
        output = render_report(state)
        assert output.endswith(f"\n\n{FOOTER}\n")
        assert not output.endswith("\n\n")
        assert output.count("━━━━━━━━━━━━━━━━━━━━") == 1
        assert output.count("Powered by Claude Code | 自动生成") == 1


def test_output_never_contains_learning_point_section() -> None:
    for state in (archived_weekly(), archived_daily()):
        assert "学习点" not in render_report(state)


# ---------------------------------------------------------------------------
# Invalid archived state
# ---------------------------------------------------------------------------


def test_invalid_report_type_raises() -> None:
    state = archived_weekly()
    state["report_type"] = "monthly"
    with pytest.raises(ValueError, match="report_type"):
        render_report(state)


def test_weekly_missing_or_malformed_window_raises() -> None:
    state = archived_weekly()
    del state["window"]
    with pytest.raises(ValueError, match="window"):
        render_report(state)
    state["window"] = {"start": "not-a-date", "end": "2026-12-26T06:00:00+08:00"}
    with pytest.raises(ValueError, match="window.start"):
        render_report(state)
    state["window"] = {"start": "2026-12-19T06:00:00+08:00", "end": 123}
    with pytest.raises(ValueError, match="window.end"):
        render_report(state)


def test_daily_missing_or_malformed_publish_date_raises() -> None:
    state = archived_daily()
    del state["publish_date"]
    with pytest.raises(ValueError, match="publish_date"):
        render_report(state)
    state["publish_date"] = "2026/11/11"
    with pytest.raises(ValueError, match="publish_date"):
        render_report(state)


def test_missing_sections_or_non_mapping_raises() -> None:
    state = archived_weekly()
    del state["sections"]
    with pytest.raises(ValueError, match="sections"):
        render_report(state)
    with pytest.raises(ValueError, match="归档态报告"):
        render_report(["not", "a", "mapping"])  # type: ignore[arg-type]


def test_ok_section_with_non_list_items_raises() -> None:
    state = archived_weekly()
    state["sections"]["vulnerabilities"]["items"] = "not-a-list"
    with pytest.raises(ValueError, match="items"):
        render_report(state)
