"""Validation tests for ``briefing.validate`` (schema + semantic rules)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from briefing.render import render_report
from briefing.validate import (
    SectionValidation,
    ValidationResult,
    normalize_url,
    validate_report,
)

TZ = timezone(timedelta(hours=8))
WINDOW_START = datetime(2026, 12, 19, 6, 0, tzinfo=TZ)
WINDOW_END = datetime(2026, 12, 26, 6, 0, tzinfo=TZ)

VULN_URL = "https://example.com/vuln-a"
PAPER_URL = "https://example.com/paper-a"
INCIDENT_URL = "https://example.com/incident-a"
EVIDENCE = (VULN_URL, PAPER_URL, INCIDENT_URL)

# Hosts that Unicode/IDNA normalization or invisible characters can turn into
# loopback/private addresses.  ``normalize_url`` must reject every one of them.
IDNA_BYPASS_URLS = (
    "http://localhost\u3002/x",  # ideographic full stop
    "http://localhost\uff0e/x",  # fullwidth full stop
    "http://localhost\uff61/x",  # halfwidth ideographic full stop
    "http://127\u30020\u30020\u30021/x",
    "http://\uff11\uff12\uff17.\uff10.\uff10.\uff11/x",  # fullwidth digits
    "http://\uff4c\uff4f\uff43\uff41\uff4c\uff48\uff4f\uff53\uff54/x",  # fullwidth localhost
    "http://sub\u3002localhost/x",
    "http://local\u200bhost/x",  # zero-width space
    "http://localhost\u00ad/x",  # soft hyphen
    "http://127.0.0.1\u200b/x",
    "http://10\u30020\u30020\u30021/x",
)

WEEKLY_SECTION_NAMES = ("vulnerabilities", "papers", "incidents", "judgment")
DAILY_SECTION_NAMES = ("vulnerabilities", "papers", "news_ctf")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def vuln_item(**overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "title": "示例漏洞",
        "severity": "high",
        "first_published": "2026-12-22",
        "context": "示例组件是某个广泛部署的基础设施组件。",
        "what": "漏洞说明",
        "why": "影响重要系统",
        "action": "尽快升级到修复版本",
        "status": "in_wild",
        "preconditions": "无特殊前提。",
        "sources": [{"url": VULN_URL}],
    }
    item.update(overrides)
    return item


def paper_item(**overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "title": "示例论文",
        "venue": "USENIX Security 2026",
        "first_published": "2026-12-22",
        "contribution": "提出新方法",
        "why": "揭示新风险",
        "sources": [{"url": PAPER_URL}],
    }
    item.update(overrides)
    return item


def incident_item(**overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "title": "示例事件",
        "first_published": "2026-12-22",
        "what": "发生了什么",
        "why": "为什么重要",
        "sources": [{"url": INCIDENT_URL}],
    }
    item.update(overrides)
    return item


def section(items: list[dict[str, Any]], empty_note: str | None = None) -> dict[str, Any]:
    return {"items": items, "empty_note": empty_note}


def weekly_report(**overrides: Any) -> dict[str, Any]:
    report: dict[str, Any] = {
        "vulnerabilities": section([vuln_item()]),
        "papers": section([paper_item()]),
        "incidents": section([incident_item()]),
        "judgment": {"text": "本周判断。"},
    }
    report.update(overrides)
    return report


def daily_report(**overrides: Any) -> dict[str, Any]:
    report: dict[str, Any] = {
        "vulnerabilities": section([vuln_item()]),
        "papers": section([paper_item()]),
        "news_ctf": section([incident_item()]),
    }
    report.update(overrides)
    return report


def _validate(report: object, report_type: str = "weekly", **kwargs: Any) -> ValidationResult:
    kwargs.setdefault("evidence_urls", EVIDENCE)
    kwargs.setdefault("window_start", WINDOW_START)
    kwargs.setdefault("window_end", WINDOW_END)
    return validate_report(report, report_type=report_type, **kwargs)


def _errors(result: ValidationResult, section_name: str) -> str:
    return "\n".join(result.sections[section_name].errors)


def _assert_ok(result: ValidationResult) -> None:
    assert result.ok, f"global={result.global_errors!r} sections={result.sections!r}"


def _assert_section_fails(
    result: ValidationResult, section_name: str, *fragments: str
) -> str:
    section_result = result.sections[section_name]
    assert section_result.ok is False
    assert result.ok is False
    text = "\n".join(section_result.errors)
    for fragment in fragments:
        assert fragment in text, f"{fragment!r} not in {text!r}"
    return text


# ---------------------------------------------------------------------------
# Happy paths and per-section isolation
# ---------------------------------------------------------------------------


def test_valid_weekly_report_with_all_optional_fields_passes() -> None:
    report = weekly_report(
        vulnerabilities=section(
            [
                vuln_item(
                    cve_ids=["CVE-2026-12345", "CNVD-2026-12345", "GHSA-h42g-x9f9-rgvr"],
                    tags=["EDUSRC", "KEV"],
                    status_note="仅针对特定版本",
                    preconditions="仅 1.x 版本受影响",
                    follow_up=True,
                    follow_up_reason="上期已报道，本期有新进展",
                )
            ]
        ),
        papers=section(
            [paper_item(boundary="仅限模拟环境", follow_up=True, follow_up_reason="续报")]
        ),
        incidents=section([incident_item(kind="news")]),
        judgment={"text": "本周判断。"},
    )
    result = _validate(report)
    _assert_ok(result)
    assert list(result.sections) == list(WEEKLY_SECTION_NAMES)
    assert all(item.ok for item in result.sections.values())
    assert result.sections["vulnerabilities"].item_count == 1
    assert result.sections["papers"].item_count == 1
    assert result.sections["incidents"].item_count == 1
    assert result.sections["judgment"].item_count == 1
    assert result.sections["vulnerabilities"].errors == ()
    assert result.global_errors == ()


def test_valid_daily_report_with_summary_and_extended_passes() -> None:
    report = daily_report(
        vulnerabilities=section([vuln_item(tags=["EDUSRC"], cve_ids=["CVE-2026-12345"])]),
        summary="本窗口主线是测试。",
        extended=True,
    )
    result = _validate(report, "daily")
    _assert_ok(result)
    assert list(result.sections) == list(DAILY_SECTION_NAMES)
    assert all(item.ok for item in result.sections.values())
    assert result.sections["news_ctf"].item_count == 1
    assert result.global_errors == ()


def test_daily_report_without_optional_fields_passes() -> None:
    result = _validate(daily_report(), "daily")
    _assert_ok(result)
    assert list(result.sections) == list(DAILY_SECTION_NAMES)


def test_missing_main_section_fails_only_that_section() -> None:
    report = weekly_report()
    del report["papers"]
    result = _validate(report)
    papers = result.sections["papers"]
    assert papers.ok is False
    assert papers.errors == ("缺少必填栏目 papers",)
    assert papers.item_count == 0
    assert result.sections["vulnerabilities"].ok
    assert result.sections["incidents"].ok
    assert result.sections["judgment"].ok
    assert result.global_errors == ()
    assert result.ok is False

    daily = daily_report()
    del daily["news_ctf"]
    daily_result = _validate(daily, "daily")
    assert daily_result.sections["news_ctf"].errors == ("缺少必填栏目 news_ctf",)
    assert daily_result.sections["vulnerabilities"].ok
    assert daily_result.ok is False


def test_schema_errors_are_isolated_to_one_section_and_locate_item_fields() -> None:
    report = weekly_report()
    report["vulnerabilities"]["items"][0]["title"] = ""
    report["vulnerabilities"]["items"][0]["severity"] = "urgent"
    result = _validate(report)
    errors = _assert_section_fails(
        result,
        "vulnerabilities",
        "vulnerabilities[0].title: 不能为空",
        "vulnerabilities[0].severity: 取值必须是 critical / high / medium / low / unknown 之一",
    )
    assert "urgent" in errors
    assert result.sections["vulnerabilities"].item_count == 1
    assert result.sections["papers"].ok
    assert result.sections["incidents"].ok
    assert result.sections["judgment"].ok
    assert result.global_errors == ()


@pytest.mark.parametrize("payload", [[], None, "text", 42])
def test_non_object_section_fails_that_section(payload: object) -> None:
    report = weekly_report(vulnerabilities=payload)
    result = _validate(report)
    _assert_section_fails(
        result,
        "vulnerabilities",
        "vulnerabilities: 类型应为 object",
    )
    assert result.sections["papers"].ok
    assert result.sections["incidents"].ok
    assert result.sections["judgment"].ok


def test_non_object_item_fails_only_that_section() -> None:
    report = weekly_report(vulnerabilities=section(["不是对象"]))  # type: ignore[list-item]
    result = _validate(report)
    _assert_section_fails(
        result,
        "vulnerabilities",
        "vulnerabilities[0]: 类型应为 object（实际为 string）",
    )
    assert result.sections["vulnerabilities"].item_count == 1
    assert result.sections["papers"].ok
    assert result.sections["incidents"].ok


def test_item_errors_are_indexed_and_do_not_hide_other_items() -> None:
    report = weekly_report(
        vulnerabilities=section([vuln_item(), vuln_item(title="   ")])
    )
    result = _validate(report)
    errors = _assert_section_fails(result, "vulnerabilities", "vulnerabilities[1].title")
    assert "vulnerabilities[0]" not in errors
    assert result.sections["vulnerabilities"].item_count == 2
    assert result.sections["papers"].ok


def test_section_level_extra_field_is_rejected() -> None:
    report = weekly_report(
        vulnerabilities={
            "items": [vuln_item()],
            "empty_note": None,
            "confidence": 0.9,
        }
    )
    result = _validate(report)
    _assert_section_fails(
        result,
        "vulnerabilities",
        "vulnerabilities: 不支持的字段: confidence",
    )
    assert result.sections["papers"].ok


def test_unknown_item_fields_are_rejected_per_section() -> None:
    report = weekly_report()
    report["vulnerabilities"]["items"][0]["learning_points"] = "不应存在"
    report["papers"]["items"][0]["confidence"] = 0.9
    report["incidents"]["items"][0]["severity"] = "high"
    result = _validate(report)
    assert (
        "vulnerabilities[0]: 不支持的字段: learning_points"
        in _errors(result, "vulnerabilities")
    )
    assert "papers[0]: 不支持的字段: confidence" in _errors(result, "papers")
    assert "incidents[0]: 不支持的字段: severity" in _errors(result, "incidents")
    assert result.sections["judgment"].ok

    daily = daily_report()
    daily["news_ctf"]["items"][0]["learning_points"] = "x"
    daily_result = _validate(daily, "daily")
    assert "news_ctf[0]: 不支持的字段: learning_points" in _errors(daily_result, "news_ctf")


def test_unknown_top_level_key_is_a_global_error() -> None:
    report = weekly_report()
    report["summary"] = "周报没有 summary"
    report["extra"] = 1
    result = _validate(report)
    assert result.global_errors == (
        "不支持的顶层字段 extra",
        "不支持的顶层字段 summary",
    )
    assert all(item.ok for item in result.sections.values())
    assert result.ok is False

    daily = daily_report()
    daily["judgment"] = {"text": "日报没有 judgment"}
    daily_result = _validate(daily, "daily")
    assert daily_result.global_errors == ("不支持的顶层字段 judgment",)
    assert all(item.ok for item in daily_result.sections.values())
    assert daily_result.ok is False


@pytest.mark.parametrize(
    ("payload", "type_name"),
    [([], "array"), ("text", "string"), (None, "null"), (42, "number")],
)
def test_non_object_report_fails_every_section(payload: object, type_name: str) -> None:
    result = _validate(payload)
    assert result.ok is False
    assert result.global_errors == (f"报告必须是 JSON 对象（实际为 {type_name}）",)
    assert list(result.sections) == list(WEEKLY_SECTION_NAMES)
    for name, section_result in result.sections.items():
        assert section_result.ok is False
        assert section_result.item_count == 0
        assert section_result.name == name
        assert section_result.errors == (result.global_errors[0],)

    daily_result = _validate(payload, "daily")
    assert list(daily_result.sections) == list(DAILY_SECTION_NAMES)
    assert all(section_result.ok is False for section_result in daily_result.sections.values())


def test_validation_result_ok_property() -> None:
    good = SectionValidation(name="a", ok=True, errors=())
    bad = SectionValidation(name="b", ok=False, errors=("boom",))
    assert good.item_count == 0
    assert ValidationResult({}).ok is False
    assert ValidationResult({"a": good}).ok is True
    assert ValidationResult({"a": good}, ("global",)).ok is False
    assert ValidationResult({"a": bad}).ok is False
    assert ValidationResult({"a": good, "b": bad}).ok is False
    assert ValidationResult({"a": good, "b": bad}, ("global",)).ok is False


# ---------------------------------------------------------------------------
# Judgment (weekly)
# ---------------------------------------------------------------------------


def test_weekly_missing_or_null_judgment_is_ok_and_empty() -> None:
    report = weekly_report()
    del report["judgment"]
    result = _validate(report)
    _assert_ok(result)
    judgment = result.sections["judgment"]
    assert judgment.ok is True
    assert judgment.errors == ()
    assert judgment.item_count == 0

    null_result = _validate(weekly_report(judgment=None))
    _assert_ok(null_result)
    assert null_result.sections["judgment"].ok is True
    assert null_result.sections["judgment"].item_count == 0


@pytest.mark.parametrize(
    ("judgment", "fragment"),
    [
        ({}, "judgment: 缺少必填字段 text"),
        ({"text": ""}, "judgment.text: 不能为空"),
        ({"text": "   "}, "judgment.text: 不能为空或仅空白"),
        ({"text": "字" * 2001}, "judgment.text: 超过最大长度 2000（当前 2001 字符）"),
        ({"text": 123}, "judgment.text: 类型应为 string（实际为 number）"),
        ("一段判断", "judgment: 类型应为 object（实际为 string）"),
        ({"text": "判断", "extra": 1}, "judgment: 不支持的字段: extra"),
        ({"text": "判断 <script>alert(1)</script>"}, "judgment.text: 含不允许的内容"),
    ],
)
def test_invalid_judgment_fails_only_judgment(judgment: object, fragment: str) -> None:
    result = _validate(weekly_report(judgment=judgment))
    assert result.sections["judgment"].ok is False
    assert fragment in _errors(result, "judgment")
    assert result.sections["vulnerabilities"].ok
    assert result.sections["papers"].ok
    assert result.sections["incidents"].ok
    assert result.ok is False


# ---------------------------------------------------------------------------
# Time window
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ("2026-12-19", True),
        ("2026-12-26", True),
        ("2026-12-18", False),
        ("2026-12-27", False),
        ("2026-11-30", False),
    ],
)
def test_date_only_first_published_uses_inclusive_date_range(value: str, ok: bool) -> None:
    report = weekly_report(vulnerabilities=section([vuln_item(first_published=value)]))
    result = _validate(report)
    if ok:
        _assert_ok(result)
    else:
        _assert_section_fails(
            result,
            "vulnerabilities",
            "vulnerabilities[0].first_published",
            "首次公开日期",
            "不在日期区间 2026-12-19..2026-12-26 内",
        )
        assert result.sections["papers"].ok


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ("2026-12-19T06:00:00+08:00", True),  # exact window start
        ("2026-12-26T06:00:00+08:00", True),  # exact window end
        ("2026-12-25T22:00:00Z", True),  # 2026-12-26 06:00+08:00, exact end in UTC
        ("2026-12-19 06:00", True),  # naive -> window timezone (boundary)
        ("2026-12-26 06:00", True),  # naive -> window timezone (boundary)
        ("2026-12-20 10:00", True),
        ("2026-12-19T05:59:59+08:00", False),
        ("2026-12-26T06:00:01+08:00", False),
        ("2026-12-25T22:00:01Z", False),
        ("2026-12-19 05:59", False),
        ("2026-12-26 06:01", False),
    ],
)
def test_timed_first_published_must_fall_in_window(value: str, ok: bool) -> None:
    report = weekly_report(vulnerabilities=section([vuln_item(first_published=value)]))
    result = _validate(report)
    if ok:
        _assert_ok(result)
    else:
        _assert_section_fails(
            result,
            "vulnerabilities",
            "vulnerabilities[0].first_published",
            "首次公开时间",
            "不在时间窗",
            "2026-12-19T06:00:00+08:00",
            "2026-12-26T06:00:00+08:00",
        )
        assert result.sections["papers"].ok


def test_naive_first_published_uses_window_timezone_for_utc_window() -> None:
    utc_start = datetime(2026, 12, 19, 0, 0, tzinfo=UTC)
    utc_end = datetime(2026, 12, 26, 0, 0, tzinfo=UTC)
    naive_end = weekly_report(
        vulnerabilities=section([vuln_item(first_published="2026-12-26 00:00")])
    )
    _assert_ok(
        _validate(naive_end, window_start=utc_start, window_end=utc_end)
    )
    naive_after = weekly_report(
        vulnerabilities=section([vuln_item(first_published="2026-12-26 00:01")])
    )
    result = _validate(naive_after, window_start=utc_start, window_end=utc_end)
    _assert_section_fails(result, "vulnerabilities", "不在时间窗")
    offset_start = weekly_report(
        vulnerabilities=section([vuln_item(first_published="2026-12-19T08:00:00+08:00")])
    )
    _assert_ok(
        _validate(offset_start, window_start=utc_start, window_end=utc_end)
    )


@pytest.mark.parametrize(
    "value",
    [
        "2026/12/22",
        "12-22-2026",
        "2026-02-30",
        "tomorrow",
        "2026-12-22T25:00",
        "2026-13-01",
        "2026-12-22 10:00:00+99:00",
    ],
)
def test_unparseable_first_published_fails_section(value: str) -> None:
    report = weekly_report(vulnerabilities=section([vuln_item(first_published=value)]))
    result = _validate(report)
    _assert_section_fails(
        result,
        "vulnerabilities",
        "vulnerabilities[0].first_published",
        "无法解析首次公开时间",
    )
    assert result.sections["papers"].ok


@pytest.mark.parametrize(
    ("section_name", "builder"),
    [
        ("vulnerabilities", vuln_item),
        ("papers", paper_item),
        ("incidents", incident_item),
    ],
)
def test_weekly_rejects_unknown_in_every_section(
    section_name: str, builder: Any
) -> None:
    report = weekly_report(**{section_name: section([builder(first_published="unknown")])})
    result = _validate(report)
    _assert_section_fails(
        result,
        section_name,
        f"{section_name}[0].first_published",
        "周报不允许 first_published='unknown'",
        "仅日报可用",
    )
    for other in WEEKLY_SECTION_NAMES:
        if other != section_name:
            assert result.sections[other].ok, other


def test_daily_allows_unknown_first_published_in_every_section() -> None:
    report = daily_report(
        vulnerabilities=section([vuln_item(first_published="unknown")]),
        papers=section([paper_item(first_published="unknown")]),
        news_ctf=section([incident_item(first_published="unknown")]),
    )
    result = _validate(report, "daily")
    _assert_ok(result)
    assert all(item.item_count == 1 for item in result.sections.values())


def test_daily_unknown_skips_window_but_still_checks_provenance() -> None:
    report = daily_report()
    report["vulnerabilities"]["items"][0]["first_published"] = "unknown"
    _assert_ok(_validate(report, "daily"))

    no_evidence = _validate(report, "daily", evidence_urls=())
    _assert_section_fails(
        no_evidence,
        "vulnerabilities",
        "vulnerabilities[0].sources[0].url",
        "未出现在本次工具记录 evidence_urls 中",
    )

    local_source = daily_report()
    local_source["vulnerabilities"]["items"][0]["first_published"] = "unknown"
    local_source["vulnerabilities"]["items"][0]["sources"] = [{"url": "http://localhost/x"}]
    local_result = _validate(local_source, "daily", evidence_urls=["http://localhost/x"])
    _assert_section_fails(
        local_result,
        "vulnerabilities",
        "vulnerabilities[0].sources[0].url",
        "来源 URL 不安全",
    )


@pytest.mark.parametrize("value", ["Unknown", "UNKNOWN"])
def test_unknown_must_be_exact_lowercase(value: str) -> None:
    daily = daily_report()
    daily["vulnerabilities"]["items"][0]["first_published"] = value
    daily_result = _validate(daily, "daily")
    _assert_section_fails(
        daily_result,
        "vulnerabilities",
        "只支持小写字符串 'unknown'",
    )
    weekly = weekly_report(vulnerabilities=section([vuln_item(first_published=value)]))
    weekly_result = _validate(weekly)
    _assert_section_fails(weekly_result, "vulnerabilities", "只支持小写字符串 'unknown'")


# ---------------------------------------------------------------------------
# URL normalization, safety, provenance and reuse
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://Example.COM/Path/", "https://example.com/Path"),
        ("https://example.com", "https://example.com/"),
        ("https://example.com/", "https://example.com/"),
        ("https://example.com/#frag", "https://example.com/"),
        ("https://example.com/a?x=1#f", "https://example.com/a?x=1"),
        ("https://example.com:443/a", "https://example.com/a"),
        ("http://example.com:80/a/", "http://example.com/a"),
        ("https://example.com:8443/a/", "https://example.com:8443/a"),
        ("https://example.com/a。", "https://example.com/a"),
        ("https://example.com/a).", "https://example.com/a"),
        ("(https://example.com/a)", "https://example.com/a"),
        ("(https://example.com/a).", "https://example.com/a"),
        ("<https://example.com/a>", "https://example.com/a"),
        ("**https://example.com/a**", "https://example.com/a"),
        ("https://en.wikipedia.org/wiki/Foo_(bar)", "https://en.wikipedia.org/wiki/Foo_(bar)"),
        ("  https://example.com/a  ", "https://example.com/a"),
        ("https://[2606:4700:4700::1111]/a/", "https://[2606:4700:4700::1111]/a"),
    ],
)
def test_normalize_url(raw: str, expected: str) -> None:
    assert normalize_url(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "ftp://example.com/a",
        "javascript:alert(1)",
        "data:text/html,x",
        "https://user:pass@example.com/a",
        "https://user@example.com/a",
        "https:///no-host",
        "http://",
        "//example.com/a",
        "https://example.com/a b",
        "https://example.com/a\\b",
        "",
    ],
)
def test_normalize_url_rejects_unsafe_or_malformed(raw: str) -> None:
    with pytest.raises(ValueError):
        normalize_url(raw)


@pytest.mark.parametrize("url", IDNA_BYPASS_URLS)
def test_normalize_url_rejects_non_ascii_or_invisible_hosts(url: str) -> None:
    with pytest.raises(ValueError, match="非 ASCII"):
        normalize_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://xn--bcher-kva.example/a",
        "https://xn--e1afmkfd.xn--p1ai/a",
        "https://example.com/a",
        "https://1.1.1.1/dns-query",
        "https://[2606:4700:4700::1111]/a",
    ],
)
def test_normalize_url_allows_ascii_and_punycode_hosts(url: str) -> None:
    assert normalize_url(url) == url


@pytest.mark.parametrize("url", IDNA_BYPASS_URLS)
def test_validate_rejects_non_ascii_source_hosts(url: str) -> None:
    report = weekly_report(vulnerabilities=section([vuln_item(sources=[{"url": url}])]))
    result = _validate(report, evidence_urls=[url, *EVIDENCE])
    _assert_section_fails(
        result,
        "vulnerabilities",
        "vulnerabilities[0].sources[0].url",
        "来源 URL 不安全",
        "非 ASCII",
        "不支持 IDN",
    )
    assert result.sections["papers"].ok


@pytest.mark.parametrize(
    "url",
    [
        "https://xn--bcher-kva.example/a",
        "https://xn--e1afmkfd.xn--p1ai/a",
        "https://example.com/a",
        "https://1.1.1.1/dns-query",
        "https://[2606:4700:4700::1111]/a",
    ],
)
def test_validate_allows_ascii_and_punycode_source_hosts(url: str) -> None:
    report = weekly_report(vulnerabilities=section([vuln_item(sources=[{"url": url}])]))
    _assert_ok(_validate(report, evidence_urls=[url, *EVIDENCE]))


def test_unicode_host_variants_do_not_poison_evidence_or_seen_history() -> None:
    report = weekly_report(
        vulnerabilities=section([vuln_item(sources=[{"url": "https://example.com/a"}])])
    )
    # A Unicode-lookalike URL in previous_reports is not normalized into the
    # valid ASCII URL, so it does not mark the ASCII source as already seen.
    _assert_ok(
        _validate(
            report,
            evidence_urls=["https://example.com/a", *EVIDENCE],
            previous_reports=["上期：https://example.com\u200b/a"],
        )
    )
    # Likewise, a Unicode-host URL in evidence cannot satisfy the ASCII source.
    result = _validate(report, evidence_urls=["https://example.com\u200b/a"])
    _assert_section_fails(
        result,
        "vulnerabilities",
        "vulnerabilities[0].sources[0].url",
        "未出现在本次工具记录 evidence_urls 中",
    )


@pytest.mark.parametrize(
    ("evidence_url", "source_url"),
    [
        ("https://example.com/a", "https://EXAMPLE.com/a"),
        ("https://example.com/a/", "https://example.com/a"),
        ("https://example.com/a#frag", "https://example.com/a"),
        ("https://example.com:443/a", "https://example.com/a"),
        ("https://example.com/a", "https://example.com/a/。"),
        ("<https://example.com/a>", "(https://example.com/a)"),
        ("https://example.com/a?x=1", "https://example.com/a?x=1#top"),
    ],
)
def test_evidence_matching_uses_url_normalization(evidence_url: str, source_url: str) -> None:
    report = weekly_report(
        vulnerabilities=section([vuln_item(sources=[{"url": source_url}])])
    )
    result = _validate(report, evidence_urls=[evidence_url, *EVIDENCE])
    _assert_ok(result)


def test_source_url_must_appear_in_evidence() -> None:
    report = weekly_report(
        vulnerabilities=section([vuln_item(sources=[{"url": "https://example.com/invented"}])])
    )
    result = _validate(report)
    _assert_section_fails(
        result,
        "vulnerabilities",
        "vulnerabilities[0].sources[0].url",
        "未出现在本次工具记录 evidence_urls 中",
        "https://example.com/invented",
    )
    assert result.sections["papers"].ok


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/search?onload=1",
        "https://example.com/search?q=onerror%3D1&onload=1",
        "https://example.com/search?onload=1&onerror=2",
    ],
)
def test_source_url_query_containing_event_names_is_allowed(url: str) -> None:
    # URL safety owns source URLs; the body HTML/event scan must not reject a
    # legitimate query string just because it contains "onload=" / "onerror=".
    report = weekly_report(vulnerabilities=section([vuln_item(sources=[{"url": url}])]))
    _assert_ok(_validate(report, evidence_urls=[url, *EVIDENCE]))


@pytest.mark.parametrize(
    ("url", "fragment"),
    [
        ("ftp://example.com/a", "只允许 http/https 协议"),
        ("https://user:pass@example.com/a", "userinfo"),
        ("https://user@example.com/a", "userinfo"),
        ("https://example.com/a b", "包含空白"),
        ("https:///no-host", "缺少主机名"),
        ("http://", "缺少主机名"),
        ("https://example.com/a\\b", "反斜杠"),
        ("javascript:alert(1)", "只允许 http/https 协议"),
        ("data:text/html,<script>alert(1)</script>", "只允许 http/https 协议"),
        ("https://example.com/<script>alert(1)</script>", "HTML 标记字符"),
        ("https://example.com/?q=<img/src=x/onerror=alert(1)>", "HTML 标记字符"),
    ],
)
def test_invalid_source_urls_are_rejected(url: str, fragment: str) -> None:
    report = weekly_report(vulnerabilities=section([vuln_item(sources=[{"url": url}])]))
    result = _validate(report, evidence_urls=[url, *EVIDENCE])
    _assert_section_fails(
        result,
        "vulnerabilities",
        "vulnerabilities[0].sources[0].url",
        "来源 URL 不安全",
        fragment,
    )
    assert result.sections["papers"].ok


@pytest.mark.parametrize(
    ("url", "fragment"),
    [
        ("http://localhost/x", "属于本地地址"),
        ("http://LOCALHOST./x", "属于本地地址"),
        ("http://api.localhost/x", "属于本地地址"),
        ("http://localhost%2e/x", "包含百分号编码"),
        ("http://127.0.0.1%25.evil.example/x", "包含百分号编码"),
        ("http://127.0.0.1/x", "环回地址"),
        ("http://[::1]/x", "环回地址"),
        ("http://[::ffff:127.0.0.1]/x", "环回地址"),
        ("http://10.0.0.1/x", "私网地址"),
        ("http://172.16.0.1/x", "私网地址"),
        ("http://192.168.1.1/x", "私网地址"),
        ("http://[fc00::1]/x", "私网地址"),
        ("http://169.254.169.254/latest/meta-data", "链路本地地址"),
        ("http://[fe80::1]/x", "链路本地地址"),
        ("http://0.0.0.0/x", "未指定地址"),
        ("http://224.0.0.1/x", "多播地址"),
        # Shared/documentation ranges: the exact reason text may differ across
        # Python versions (is_private vs is_global), but they must be rejected.
        ("http://100.64.0.1/x", "主机 100.64.0.1"),
        ("http://192.0.2.1/x", "主机 192.0.2.1"),
        ("http://[2001:db8::1]/x", "主机 2001:db8::1"),
        ("http://2130706433/x", "疑似 IP 地址写法"),
        ("http://127.1/x", "疑似 IP 地址写法"),
        ("http://0x7f.0.0.1/x", "疑似 IP 地址写法"),
    ],
)
def test_local_private_and_non_public_source_hosts_are_rejected(url: str, fragment: str) -> None:
    report = weekly_report(vulnerabilities=section([vuln_item(sources=[{"url": url}])]))
    result = _validate(report, evidence_urls=[url, *EVIDENCE])
    _assert_section_fails(
        result,
        "vulnerabilities",
        "vulnerabilities[0].sources[0].url",
        "来源 URL 不安全",
        fragment,
    )
    assert result.sections["papers"].ok


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/a",
        "http://example.com/a",
        "https://example.com:8443/a",
        "https://1.1.1.1/dns-query",
        "https://[2606:4700:4700::1111]/a",
        "https://sub.example.co.uk/path?x=1#frag",
    ],
)
def test_public_source_urls_are_allowed(url: str) -> None:
    report = weekly_report(vulnerabilities=section([vuln_item(sources=[{"url": url}])]))
    _assert_ok(_validate(report, evidence_urls=[url, *EVIDENCE]))


@pytest.mark.parametrize(
    ("sources", "fragment"),
    [
        ([], "vulnerabilities[0].sources: 至少需要 1 项（当前 0 项）"),
        (
            [{"url": VULN_URL, "title": "来源"}] * 6,
            "vulnerabilities[0].sources: 最多允许 5 项（当前 6 项）",
        ),
        ([{}], "vulnerabilities[0].sources[0]: 缺少必填字段 url"),
        ([{"url": ""}], "vulnerabilities[0].sources[0].url: 不能为空"),
        (
            [{"url": 123}],
            "vulnerabilities[0].sources[0].url: 类型应为 string（实际为 number）",
        ),
        (
            [{"url": VULN_URL, "extra": 1}],
            "vulnerabilities[0].sources[0]: 不支持的字段: extra",
        ),
        (
            [{"url": VULN_URL, "title": "x" * 301}],
            "vulnerabilities[0].sources[0].title: 超过最大长度 300（当前 301 字符）",
        ),
        (
            {"url": VULN_URL},
            "vulnerabilities[0].sources: 类型应为 array（实际为 object）",
        ),
    ],
)
def test_sources_shape_and_limits(sources: object, fragment: str) -> None:
    report = weekly_report(vulnerabilities=section([vuln_item(sources=sources)]))
    result = _validate(report)
    _assert_section_fails(result, "vulnerabilities", fragment)
    assert result.sections["papers"].ok


# ---------------------------------------------------------------------------
# Reuse of seen URLs/CVEs and follow_up
# ---------------------------------------------------------------------------


def test_reusing_seen_url_requires_follow_up() -> None:
    previous = f"上一期：{VULN_URL} 已报道。"
    result = _validate(weekly_report(), previous_reports=[previous])
    errors = _assert_section_fails(
        result,
        "vulnerabilities",
        "vulnerabilities[0].follow_up",
        "复用了已见来源或漏洞编号",
        f"已见 URL: {VULN_URL}",
        "必须设置 follow_up=true 并提供非空 follow_up_reason",
    )
    assert f"已见 URL: {VULN_URL}" in errors
    assert result.sections["papers"].ok


def test_reusing_seen_url_with_follow_up_and_reason_passes() -> None:
    report = weekly_report(
        vulnerabilities=section(
            [vuln_item(follow_up=True, follow_up_reason="上期已报道，本期有实质进展")]
        )
    )
    _assert_ok(_validate(report, previous_reports=[f"上一期：{VULN_URL} 已报道。"]))


def test_reuse_detection_normalizes_seen_urls() -> None:
    previous = "上一期：[报道](https://EXAMPLE.com/vuln-a/#top)。"
    report = weekly_report(vulnerabilities=section([vuln_item(sources=[{"url": VULN_URL}])]))
    result = _validate(report, previous_reports=[previous])
    _assert_section_fails(
        result,
        "vulnerabilities",
        "vulnerabilities[0].follow_up",
        f"已见 URL: {VULN_URL}",
    )


def test_previous_reports_accepts_single_string_as_one_report() -> None:
    result = _validate(weekly_report(), previous_reports=f"旧报告：{VULN_URL}")
    _assert_section_fails(result, "vulnerabilities", "vulnerabilities[0].follow_up")
    bare = _validate(weekly_report(), previous_reports=VULN_URL)
    _assert_section_fails(bare, "vulnerabilities", "vulnerabilities[0].follow_up")


@pytest.mark.parametrize("reason", [None, "", "   "])
def test_reusing_seen_url_with_follow_up_needs_non_blank_reason(reason: object) -> None:
    item = vuln_item(follow_up=True)
    if reason is not None:
        item["follow_up_reason"] = reason
    report = weekly_report(vulnerabilities=section([item]))
    result = _validate(report, previous_reports=[f"上一期：{VULN_URL}"])
    _assert_section_fails(
        result,
        "vulnerabilities",
        "vulnerabilities[0].follow_up_reason",
        "复用已见来源或漏洞编号",
        "follow_up_reason 不能为空",
    )


def test_reusing_seen_cve_requires_follow_up() -> None:
    previous = "上一期提到 CVE-2026-12345。"
    by_title = weekly_report(
        vulnerabilities=section([vuln_item(title="CVE-2026-12345 的新进展")])
    )
    result = _validate(by_title, previous_reports=[previous])
    _assert_section_fails(
        result,
        "vulnerabilities",
        "vulnerabilities[0].follow_up",
        "已见漏洞编号: CVE-2026-12345",
    )

    by_ids = weekly_report(
        vulnerabilities=section([vuln_item(cve_ids=["CVE-2026-12345"])])
    )
    result = _validate(by_ids, previous_reports=[previous])
    _assert_section_fails(result, "vulnerabilities", "已见漏洞编号: CVE-2026-12345")

    follow_up = weekly_report(
        vulnerabilities=section(
            [
                vuln_item(
                    cve_ids=["CVE-2026-12345"],
                    follow_up=True,
                    follow_up_reason="上期已报道，本期有更新",
                )
            ]
        )
    )
    _assert_ok(_validate(follow_up, previous_reports=[previous]))


@pytest.mark.parametrize(
    ("previous_id", "item_id", "normalized_id"),
    [
        ("CNVD-2026-12345", "CNVD-2026-12345", "CNVD-2026-12345"),
        ("cnvd-2026-12345", "CNVD-2026-12345", "CNVD-2026-12345"),
        ("CNNVD-202601-1234", "CNNVD-202601-1234", "CNNVD-202601-1234"),
        ("cnnvd-202601-1234", "CNNVD-202601-1234", "CNNVD-202601-1234"),
        ("CNNVD-2026-32826384", "CNNVD-2026-32826384", "CNNVD-2026-32826384"),
        ("GHSA-h42g-x9f9-rgvr", "GHSA-H42G-X9F9-RGVR", "GHSA-H42G-X9F9-RGVR"),
        ("ghsa-h42g-x9f9-rgvr", "GHSA-h42g-x9f9-rgvr", "GHSA-H42G-X9F9-RGVR"),
    ],
)
def test_reusing_seen_cnvd_cnnvd_ghsa_ids_requires_follow_up(
    previous_id: str, item_id: str, normalized_id: str
) -> None:
    previous = f"上一期提到 {previous_id}。"
    report = weekly_report(vulnerabilities=section([vuln_item(cve_ids=[item_id])]))
    result = _validate(report, previous_reports=[previous])
    _assert_section_fails(
        result,
        "vulnerabilities",
        "vulnerabilities[0].follow_up",
        "复用了已见来源或漏洞编号",
        f"已见漏洞编号: {normalized_id}",
    )
    follow_up = weekly_report(
        vulnerabilities=section(
            [
                vuln_item(
                    cve_ids=[item_id],
                    follow_up=True,
                    follow_up_reason="上期已报道，本期有更新",
                )
            ]
        )
    )
    _assert_ok(_validate(follow_up, previous_reports=[previous]))


def test_reusing_seen_cnvd_id_in_title_requires_follow_up() -> None:
    previous = "上一期提到 CNVD-2026-12345。"
    report = weekly_report(
        vulnerabilities=section([vuln_item(title="CNVD-2026-12345 的新进展")])
    )
    result = _validate(report, previous_reports=[previous])
    _assert_section_fails(
        result,
        "vulnerabilities",
        "vulnerabilities[0].follow_up",
        "已见漏洞编号: CNVD-2026-12345",
    )


def test_rendered_history_carries_cve_ids_into_next_dedupe() -> None:
    issue1 = weekly_report(
        vulnerabilities=section(
            [
                vuln_item(
                    title="示例漏洞",
                    cve_ids=["CNVD-2026-12345"],
                    sources=[{"url": "https://example.com/issue-1"}],
                )
            ]
        ),
        papers=section([], "本期无论文。"),
        incidents=section([], "本期无事件。"),
        judgment=None,
    )
    _assert_ok(_validate(issue1, evidence_urls=["https://example.com/issue-1"]))
    archived = {
        "schema_version": 1,
        "report_type": "weekly",
        "publish_date": "2026-12-26",
        "window": {"start": WINDOW_START.isoformat(), "end": WINDOW_END.isoformat()},
        "sections": {
            "vulnerabilities": {
                "status": "ok",
                "items": issue1["vulnerabilities"]["items"],
                "empty_note": None,
            },
            "papers": {"status": "ok", "items": [], "empty_note": "本期无论文。"},
            "incidents": {"status": "ok", "items": [], "empty_note": "本期无事件。"},
        },
    }
    rendered = render_report(archived)
    assert "CNVD-2026-12345 — 示例漏洞" in rendered

    issue2 = weekly_report(
        vulnerabilities=section(
            [
                vuln_item(
                    title="同一漏洞的新进展",
                    cve_ids=["CNVD-2026-12345"],
                    sources=[{"url": "https://example.com/issue-2"}],
                )
            ]
        ),
        papers=section([], "本期无论文。"),
        incidents=section([], "本期无事件。"),
        judgment=None,
    )
    second = _validate(
        issue2,
        evidence_urls=["https://example.com/issue-2"],
        previous_reports=[rendered],
    )
    _assert_section_fails(
        second,
        "vulnerabilities",
        "vulnerabilities[0].follow_up",
        "已见漏洞编号: CNVD-2026-12345",
    )
    issue2["vulnerabilities"]["items"][0].update(
        {"follow_up": True, "follow_up_reason": "上期已报道，本期有更新"}
    )
    third = _validate(
        issue2,
        evidence_urls=["https://example.com/issue-2"],
        previous_reports=[rendered],
    )
    _assert_ok(third)


def test_new_item_not_reusing_previous_passes() -> None:
    previous = "上一期：https://example.com/other 与 CVE-2026-99999。"
    _assert_ok(_validate(weekly_report(), previous_reports=[previous]))


def test_mentioning_seen_cve_outside_title_or_cve_ids_is_not_reuse() -> None:
    previous = "上一期提到 CVE-2026-12345。"
    report = weekly_report(
        vulnerabilities=section([vuln_item(what="与 CVE-2026-12345 类似的新漏洞")])
    )
    _assert_ok(_validate(report, previous_reports=[previous]))


@pytest.mark.parametrize("reason", [None, "  "])
def test_follow_up_true_without_reuse_still_requires_reason(reason: object) -> None:
    item = vuln_item(follow_up=True)
    if reason is not None:
        item["follow_up_reason"] = reason
    report = weekly_report(vulnerabilities=section([item]))
    result = _validate(report)
    _assert_section_fails(
        result,
        "vulnerabilities",
        "vulnerabilities[0].follow_up_reason",
        "follow_up=true 时必须提供非空 follow_up_reason",
    )


def test_follow_up_true_with_reason_and_no_reuse_passes() -> None:
    report = weekly_report(
        vulnerabilities=section([vuln_item(follow_up=True, follow_up_reason="延续跟踪")])
    )
    _assert_ok(_validate(report))


# Daily "unknown" items may not reuse anything from previous_reports.
def test_daily_unknown_forbids_reusing_seen_url_even_with_follow_up() -> None:
    previous = f"上一期：{VULN_URL}"
    report = daily_report()
    item = report["vulnerabilities"]["items"][0]
    item["first_published"] = "unknown"
    result = _validate(report, "daily", previous_reports=[previous])
    _assert_section_fails(
        result,
        "vulnerabilities",
        "vulnerabilities[0].first_published",
        "first_published 为 unknown 的条目不得复用已见来源或漏洞编号",
        f"已见 URL: {VULN_URL}",
    )

    item["follow_up"] = True
    item["follow_up_reason"] = "上期已报道"
    still_rejected = _validate(report, "daily", previous_reports=[previous])
    _assert_section_fails(
        still_rejected,
        "vulnerabilities",
        "first_published 为 unknown 的条目不得复用已见来源或漏洞编号",
    )

    # A dated item may reuse the same URL as a follow-up.
    item["first_published"] = "2026-12-22"
    _assert_ok(_validate(report, "daily", previous_reports=[previous]))


def test_daily_unknown_forbids_reusing_seen_cve_even_with_follow_up() -> None:
    previous = "上一期提到 CVE-2026-12345。"
    report = daily_report()
    item = report["vulnerabilities"]["items"][0]
    item.update(
        {
            "title": "CVE-2026-12345 的进一步利用",
            "first_published": "unknown",
            "follow_up": True,
            "follow_up_reason": "上期已报道",
        }
    )
    result = _validate(report, "daily", previous_reports=[previous])
    _assert_section_fails(
        result,
        "vulnerabilities",
        "first_published 为 unknown 的条目不得复用已见来源或漏洞编号",
        "已见漏洞编号: CVE-2026-12345",
    )
    item["first_published"] = "2026-12-22"
    _assert_ok(_validate(report, "daily", previous_reports=[previous]))


def test_daily_unknown_with_new_sources_passes() -> None:
    report = daily_report()
    report["vulnerabilities"]["items"][0]["first_published"] = "unknown"
    _assert_ok(
        _validate(report, "daily", previous_reports=["上一期：https://example.com/other"])
    )


def test_daily_unknown_cannot_be_follow_up_even_with_new_url_and_reason() -> None:
    report = daily_report()
    item = report["vulnerabilities"]["items"][0]
    item.update(
        {
            "first_published": "unknown",
            "follow_up": True,
            "follow_up_reason": "上期有类似内容",
        }
    )
    # No reuse at all: only the follow_up flag is wrong.
    result = _validate(report, "daily", previous_reports=[])
    _assert_section_fails(
        result,
        "vulnerabilities",
        "vulnerabilities[0].follow_up",
        "first_published 为 unknown 的条目不得设置 follow_up=true",
    )
    assert result.sections["papers"].ok

    item.pop("follow_up_reason")
    missing_reason = _validate(report, "daily", previous_reports=[])
    _assert_section_fails(
        missing_reason,
        "vulnerabilities",
        "vulnerabilities[0].follow_up",
        "不得设置 follow_up=true",
    )

    item["follow_up"] = False
    _assert_ok(_validate(report, "daily", previous_reports=[]))


def test_evidence_urls_accepts_iterator() -> None:
    result = _validate(weekly_report(), evidence_urls=iter(EVIDENCE))
    _assert_ok(result)


def test_single_evidence_string_is_treated_as_one_url() -> None:
    report = weekly_report(
        papers=section([], "本期无论文。"),
        incidents=section([], "本期无事件。"),
    )
    _assert_ok(_validate(report, evidence_urls=VULN_URL))


# ---------------------------------------------------------------------------
# Empty-section rule
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("item_count", "empty_note", "should_pass", "fragment"),
    [
        (0, "本周无达到门槛的内容。", True, ""),
        (0, None, False, "items 为空时 empty_note 必须是非空说明"),
        (0, "", False, "items 为空时 empty_note 必须是非空说明"),
        (0, "   ", False, "items 为空时 empty_note 必须是非空说明"),
        (1, "本周无达到门槛的内容。", False, "items 非空时 empty_note 必须为 null 或空字符串"),
        (1, " ", False, "items 非空时 empty_note 必须为 null 或空字符串"),
        (1, "", True, ""),
        (1, None, True, ""),
    ],
)
def test_empty_note_rule(
    item_count: int, empty_note: str | None, should_pass: bool, fragment: str
) -> None:
    report = weekly_report(
        vulnerabilities=section([vuln_item() for _ in range(item_count)], empty_note)
    )
    result = _validate(report)
    if should_pass:
        _assert_ok(result)
        assert result.sections["vulnerabilities"].item_count == item_count
    else:
        _assert_section_fails(result, "vulnerabilities", "vulnerabilities.empty_note", fragment)
        assert result.sections["papers"].ok


def test_missing_or_mistyped_empty_note_fails_schema() -> None:
    report = weekly_report(vulnerabilities={"items": []})
    result = _validate(report)
    _assert_section_fails(result, "vulnerabilities", "vulnerabilities: 缺少必填字段 empty_note")

    report = weekly_report(vulnerabilities={"items": [], "empty_note": 5})
    result = _validate(report)
    _assert_section_fails(
        result,
        "vulnerabilities",
        "vulnerabilities.empty_note: 类型应为 string/null（实际为 number）",
    )

    report = weekly_report(vulnerabilities=section([], "字" * 301))
    result = _validate(report)
    _assert_section_fails(
        result,
        "vulnerabilities",
        "vulnerabilities.empty_note: 超过最大长度 300（当前 301 字符）",
    )


# ---------------------------------------------------------------------------
# Count limits, required fields, enums, max lengths
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("report_type", "section_name", "count", "limit"),
    [
        ("weekly", "vulnerabilities", 5, 4),
        ("weekly", "papers", 5, 4),
        ("weekly", "incidents", 3, 2),
        ("daily", "vulnerabilities", 9, 8),
        ("daily", "papers", 5, 4),
        ("daily", "news_ctf", 5, 4),
    ],
)
def test_item_count_limits(
    report_type: str, section_name: str, count: int, limit: int
) -> None:
    builder = {
        "vulnerabilities": vuln_item,
        "papers": paper_item,
        "incidents": incident_item,
        "news_ctf": incident_item,
    }[section_name]
    report = weekly_report() if report_type == "weekly" else daily_report()
    report[section_name] = section([builder() for _ in range(count)])
    result = _validate(report, report_type)
    _assert_section_fails(
        result,
        section_name,
        f"{section_name}: 最多允许 {limit} 项（当前 {count} 项）",
    )
    assert result.sections[section_name].item_count == count


def test_item_counts_at_limit_pass() -> None:
    weekly = weekly_report(
        vulnerabilities=section([vuln_item() for _ in range(4)]),
        papers=section([paper_item() for _ in range(4)]),
        incidents=section([incident_item() for _ in range(2)]),
    )
    _assert_ok(_validate(weekly))
    daily = daily_report(
        vulnerabilities=section([vuln_item() for _ in range(8)]),
        papers=section([paper_item() for _ in range(4)]),
        news_ctf=section([incident_item() for _ in range(4)]),
    )
    _assert_ok(_validate(daily, "daily"))


@pytest.mark.parametrize(
    ("section_name", "builder", "field"),
    [
        *[("vulnerabilities", vuln_item, field) for field in (
            "title", "severity", "first_published", "context", "what", "why", "action",
            "status", "preconditions", "sources",
        )],
        *[("papers", paper_item, field) for field in (
            "title", "venue", "first_published", "contribution", "why", "sources"
        )],
        *[("incidents", incident_item, field) for field in (
            "title", "first_published", "what", "why", "sources"
        )],
    ],
)
def test_weekly_required_item_fields(
    section_name: str, builder: Any, field: str
) -> None:
    item = builder()
    del item[field]
    report = weekly_report(**{section_name: section([item])})
    result = _validate(report)
    _assert_section_fails(
        result,
        section_name,
        f"{section_name}[0]: 缺少必填字段 {field}",
    )
    for other in WEEKLY_SECTION_NAMES:
        if other != section_name:
            assert result.sections[other].ok, other


@pytest.mark.parametrize("field", ["title", "first_published", "what", "why", "sources"])
def test_daily_news_ctf_required_fields(field: str) -> None:
    item = incident_item()
    del item[field]
    report = daily_report(news_ctf=section([item]))
    result = _validate(report, "daily")
    _assert_section_fails(result, "news_ctf", f"news_ctf[0]: 缺少必填字段 {field}")
    assert result.sections["vulnerabilities"].ok


@pytest.mark.parametrize(
    ("field", "value", "fragment"),
    [
        ("severity", "urgent", "取值必须是 critical / high / medium / low / unknown 之一"),
        ("status", "fixed", "取值必须是 in_wild / poc / disclosed / disputed / unknown 之一"),
        ("follow_up", "yes", "类型应为 boolean（实际为 string）"),
        ("title", "   ", "不能为空或仅空白"),
        ("context", "   ", "不能为空或仅空白"),
        ("preconditions", "   ", "不能为空或仅空白"),
    ],
)
def test_vulnerability_field_validation(
    field: str, value: object, fragment: str
) -> None:
    report = weekly_report(vulnerabilities=section([vuln_item(**{field: value})]))
    result = _validate(report)
    _assert_section_fails(result, "vulnerabilities", f"vulnerabilities[0].{field}", fragment)
    assert result.sections["papers"].ok


def test_incident_kind_enum_and_paper_optional_types() -> None:
    report = weekly_report(incidents=section([incident_item(kind="rumor")]))
    result = _validate(report)
    _assert_section_fails(
        result,
        "incidents",
        "incidents[0].kind: 取值必须是 news / ctf 之一（实际为 'rumor'）",
    )
    assert result.sections["papers"].ok

    paper_report = weekly_report(papers=section([paper_item(boundary=5)]))
    paper_result = _validate(paper_report)
    _assert_section_fails(
        paper_result,
        "papers",
        "papers[0].boundary: 类型应为 string（实际为 number）",
    )
    assert paper_result.sections["vulnerabilities"].ok


@pytest.mark.parametrize(
    ("field", "value", "fragment"),
    [
        ("cve_ids", "CVE-2026-1234", "vulnerabilities[0].cve_ids: 类型应为 array"),
        ("tags", "EDUSRC", "vulnerabilities[0].tags: 类型应为 array"),
        ("status_note", 123, "vulnerabilities[0].status_note: 类型应为 string"),
        ("preconditions", ["x"], "vulnerabilities[0].preconditions: 类型应为 string"),
        ("follow_up", "true", "vulnerabilities[0].follow_up: 类型应为 boolean"),
        ("follow_up_reason", 1, "vulnerabilities[0].follow_up_reason: 类型应为 string"),
    ],
)
def test_vulnerability_field_type_errors(field: str, value: object, fragment: str) -> None:
    report = weekly_report(vulnerabilities=section([vuln_item(**{field: value})]))
    result = _validate(report)
    _assert_section_fails(result, "vulnerabilities", fragment)


@pytest.mark.parametrize("status_note", [None, "", "   "])
def test_disputed_requires_non_blank_status_note(status_note: object) -> None:
    item = vuln_item(status="disputed")
    if status_note is not None:
        item["status_note"] = status_note
    result = _validate(weekly_report(vulnerabilities=section([item])))
    _assert_section_fails(
        result,
        "vulnerabilities",
        "vulnerabilities[0].status_note",
        "status 为 disputed 时必须提供非空 status_note",
    )
    assert result.sections["papers"].ok


def test_disputed_with_status_note_passes() -> None:
    report = weekly_report(
        vulnerabilities=section(
            [vuln_item(status="disputed", status_note="官方与研究者对影响范围存在争议")]
        )
    )
    _assert_ok(_validate(report))


def test_non_disputed_status_does_not_require_status_note() -> None:
    report = weekly_report(vulnerabilities=section([vuln_item(status="in_wild")]))
    _assert_ok(_validate(report))


def test_missing_preconditions_fails_via_schema() -> None:
    item = vuln_item()
    del item["preconditions"]
    result = _validate(weekly_report(vulnerabilities=section([item])))
    _assert_section_fails(
        result,
        "vulnerabilities",
        "vulnerabilities[0]: 缺少必填字段 preconditions",
    )
    assert result.sections["papers"].ok


@pytest.mark.parametrize(
    ("section_name", "builder", "field", "value"),
    [
        ("vulnerabilities", vuln_item, "what", "是什么：根因与触发条件"),
        ("vulnerabilities", vuln_item, "context", "为什么重要：这是组件背景"),
        ("vulnerabilities", vuln_item, "preconditions", "背景句。\n状态：在野利用"),
        ("vulnerabilities", vuln_item, "preconditions", "前提：仅 1.x 受影响"),
        ("vulnerabilities", vuln_item, "what", "背景句。是什么：根因"),
        ("vulnerabilities", vuln_item, "what", "- 是什么：根因"),
        ("vulnerabilities", vuln_item, "what", "### 为什么重要：影响"),
        ("vulnerabilities", vuln_item, "follow_up_reason", "跟进：新增在野利用"),
        ("papers", paper_item, "contribution", "贡献：提出新方法"),
        ("papers", paper_item, "boundary", "边界：样本有限"),
        ("incidents", incident_item, "what", "发生了什么：攻击者入侵"),
    ],
)
def test_prose_fields_reject_form_label_prefixes(
    section_name: str, builder: Any, field: str, value: str
) -> None:
    overrides: dict[str, Any] = {field: value}
    if field == "follow_up_reason":
        overrides["follow_up"] = True
    item = builder(**overrides)
    report = weekly_report(**{section_name: section([item])})
    result = _validate(report)
    _assert_section_fails(
        result,
        section_name,
        f"{section_name}[0].{field}: 正文不得以字段标签开头",
    )


@pytest.mark.parametrize(
    ("section_name", "builder", "field", "limit"),
    [
        ("vulnerabilities", vuln_item, "title", 200),
        ("vulnerabilities", vuln_item, "context", 900),
        ("vulnerabilities", vuln_item, "what", 1200),
        ("vulnerabilities", vuln_item, "why", 800),
        ("vulnerabilities", vuln_item, "action", 600),
        ("vulnerabilities", vuln_item, "status_note", 300),
        ("vulnerabilities", vuln_item, "preconditions", 600),
        ("papers", paper_item, "contribution", 800),
        ("papers", paper_item, "boundary", 800),
        ("incidents", incident_item, "what", 1200),
        ("incidents", incident_item, "why", 800),
    ],
)
def test_text_field_max_lengths(
    section_name: str, builder: Any, field: str, limit: int
) -> None:
    item = builder(**{field: "字" * (limit + 1)})
    report = weekly_report(**{section_name: section([item])})
    result = _validate(report)
    _assert_section_fails(
        result,
        section_name,
        f"{section_name}[0].{field}: 超过最大长度 {limit}（当前 {limit + 1} 字符）",
    )


def test_text_at_max_length_passes() -> None:
    report = weekly_report(
        vulnerabilities=section(
            [
                vuln_item(
                    title="字" * 200,
                    context="字" * 900,
                    what="字" * 1200,
                    status_note="字" * 300,
                )
            ]
        ),
        papers=section([paper_item(contribution="字" * 800, boundary="字" * 800)]),
    )
    _assert_ok(_validate(report))


@pytest.mark.parametrize(
    "value",
    ["CVE-2026-12345", "CNVD-2026-12345", "CNNVD-202601-1234", "GHSA-h42g-x9f9-rgvr"],
)
def test_vulnerability_identifier_prefixes_accepted(value: str) -> None:
    report = weekly_report(vulnerabilities=section([vuln_item(cve_ids=[value])]))
    _assert_ok(_validate(report))


@pytest.mark.parametrize(
    ("value", "fragment"),
    [
        ("2026-12345", "漏洞编号格式应为 CVE-/CNVD-/CNNVD-/GHSA-"),
        ("cve-2026-12345", "漏洞编号格式应为 CVE-/CNVD-/CNNVD-/GHSA-"),
        ("CVE-2026-1234!", "漏洞编号格式应为 CVE-/CNVD-/CNNVD-/GHSA-"),
        ("GHSA_h42g", "漏洞编号格式应为 CVE-/CNVD-/CNNVD-/GHSA-"),
        ("CVE-", "漏洞编号格式应为 CVE-/CNVD-/CNNVD-/GHSA-"),
        ("CVE-" + "1" * 61, "超过最大长度 64"),
    ],
)
def test_invalid_vulnerability_identifiers_rejected(value: str, fragment: str) -> None:
    report = weekly_report(vulnerabilities=section([vuln_item(cve_ids=[value])]))
    result = _validate(report)
    _assert_section_fails(result, "vulnerabilities", "vulnerabilities[0].cve_ids[0]", fragment)
    assert result.sections["papers"].ok


@pytest.mark.parametrize(
    ("tags", "fragment"),
    [
        ([""], "vulnerabilities[0].tags[0]: 不能为空"),
        (["   "], "vulnerabilities[0].tags[0]: 不能为空或仅空白"),
        (["x" * 41], "vulnerabilities[0].tags[0]: 超过最大长度 40"),
        ([f"tag{i}" for i in range(11)], "vulnerabilities[0].tags: 最多允许 10 项"),
        ([123], "vulnerabilities[0].tags[0]: 类型应为 string（实际为 number）"),
    ],
)
def test_tags_validation(tags: list[object], fragment: str) -> None:
    report = weekly_report(vulnerabilities=section([vuln_item(tags=tags)]))
    result = _validate(report)
    _assert_section_fails(result, "vulnerabilities", fragment)


# ---------------------------------------------------------------------------
# Daily summary / extended envelope
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "value", "fragment"),
    [
        ("summary", "", "summary: 不能为空"),
        ("summary", "   ", "summary: 不能为空或仅空白"),
        ("summary", 123, "summary: 类型应为 string（实际为 number）"),
        ("summary", None, "summary: 类型应为 string（实际为 null）"),
        ("summary", "字" * 601, "summary: 超过最大长度 600（当前 601 字符）"),
        ("summary", "主线 <script>alert(1)</script>", "summary: 含不允许的内容（原始 HTML 标签）"),
        ("extended", "yes", "extended: 类型应为 boolean（实际为 string）"),
        ("extended", None, "extended: 类型应为 boolean（实际为 null）"),
    ],
)
def test_daily_summary_and_extended_are_validated_as_global_errors(
    field: str, value: object, fragment: str
) -> None:
    report = daily_report(**{field: value})
    result = _validate(report, "daily")
    assert any(fragment in error for error in result.global_errors), result.global_errors
    assert all(item.ok for item in result.sections.values())
    assert result.ok is False


def test_daily_extended_false_and_valid_summary_pass() -> None:
    _assert_ok(_validate(daily_report(summary="主线", extended=False), "daily"))


# ---------------------------------------------------------------------------
# HTML / dangerous links
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("payload", "fragment"),
    [
        ("<script>alert(1)</script>", "原始 HTML 标签"),
        ("<script", "原始 HTML 标签"),
        ("<iframe src='https://evil.example'></iframe>", "原始 HTML 标签"),
        ("<object data='x'>", "原始 HTML 标签"),
        ("<img src=x onerror=alert(1)>", "原始 HTML 标签"),
        ("<svg onload=alert(1)>", "原始 HTML 标签"),
        ("<b>加粗</b>", "原始 HTML 标签"),
        ("<!DOCTYPE html>", "原始 HTML 标签"),
        ("<!-- 注释 -->", "原始 HTML 标签"),
        ("点击 onerror=alert(1)", "HTML 事件属性"),
        ("点击 onload=alert(1)", "HTML 事件属性"),
        ("<a href=javascript:alert(1)>x</a>", "原始 HTML 标签"),
        ("javascript:alert(1)", "javascript:/data: 链接"),
        ("data:text/html;base64,PHNjcmlwdD4=", "javascript:/data: 链接"),
        ("vbscript:msgbox(1)", "javascript:/data: 链接"),
    ],
)
def test_unsafe_payloads_fail_the_section(payload: str, fragment: str) -> None:
    report = weekly_report(vulnerabilities=section([vuln_item(what=payload)]))
    result = _validate(report)
    _assert_section_fails(
        result,
        "vulnerabilities",
        "vulnerabilities[0].what: 含不允许的内容",
        fragment,
    )
    assert result.sections["papers"].ok
    assert result.sections["incidents"].ok


def test_safe_lookalikes_do_not_trigger_html_checks() -> None:
    safe = (
        "比较 n < 10 与 a < b > c；C++ 模板 vector<int>；"
        "on call = 1；only = 2；原始 data: 42 条记录，没有链接。"
    )
    report = weekly_report(
        vulnerabilities=section([vuln_item(what=safe, title="n < 10 与 a < b > c")]),
        papers=section([paper_item(contribution="std::vector<int> 的性能")]),
    )
    _assert_ok(_validate(report))


def test_html_safety_scans_every_item_text_field_including_sources_and_tags() -> None:
    cases = [
        ("vulnerabilities", vuln_item(title="<script>x</script>"), "vulnerabilities[0].title"),
        (
            "vulnerabilities",
            vuln_item(status_note="<svg onload=x>"),
            "vulnerabilities[0].status_note",
        ),
        (
            "vulnerabilities",
            vuln_item(tags=["<iframe src=x>"]),
            "vulnerabilities[0].tags[0]",
        ),
        (
            "vulnerabilities",
            vuln_item(
                sources=[{"url": VULN_URL, "title": "<img src=x onerror=y>"}]
            ),
            "vulnerabilities[0].sources[0].title",
        ),
        (
            "vulnerabilities",
            vuln_item(cve_ids=["CVE-2026-12345"], preconditions="<object data=x>"),
            "vulnerabilities[0].preconditions",
        ),
        ("papers", paper_item(boundary="<object data=x>"), "papers[0].boundary"),
        ("papers", paper_item(venue="<script>x</script>"), "papers[0].venue"),
        ("incidents", incident_item(why="javascript:alert(1)"), "incidents[0].why"),
        ("incidents", incident_item(what="<b>x</b>"), "incidents[0].what"),
    ]
    for section_name, item, path in cases:
        report = weekly_report(**{section_name: section([item])})
        result = _validate(report)
        _assert_section_fails(result, section_name, f"{path}: 含不允许的内容")
        for other in WEEKLY_SECTION_NAMES:
            if other != section_name:
                assert result.sections[other].ok, (path, other)


def test_html_safety_applies_to_empty_note() -> None:
    report = weekly_report(
        vulnerabilities=section([], "无内容 <script>alert(1)</script>")
    )
    result = _validate(report)
    _assert_section_fails(
        result,
        "vulnerabilities",
        "vulnerabilities.empty_note: 含不允许的内容（原始 HTML 标签）",
    )


def test_safety_error_can_list_multiple_reasons() -> None:
    report = weekly_report(
        vulnerabilities=section([vuln_item(what="<img src=x onerror=alert(1)>")])
    )
    result = _validate(report)
    text = _assert_section_fails(result, "vulnerabilities", "vulnerabilities[0].what")
    assert "原始 HTML 标签" in text
    assert "HTML 事件属性" in text


# ---------------------------------------------------------------------------
# Argument and input-shape errors
# ---------------------------------------------------------------------------


def test_invalid_report_type_or_window_raises() -> None:
    report = weekly_report()
    with pytest.raises(ValueError, match="report_type"):
        _validate(report, report_type="monthly")
    with pytest.raises(ValueError, match="带时区"):
        _validate(report, window_start=datetime(2026, 12, 19, 6, 0))
    with pytest.raises(ValueError, match="不能晚于"):
        _validate(report, window_start=WINDOW_END, window_end=WINDOW_START)
    with pytest.raises(TypeError, match="datetime"):
        _validate(report, window_start="2026-12-19")  # type: ignore[arg-type]


def test_non_string_evidence_or_previous_report_elements_raise() -> None:
    report = weekly_report()
    with pytest.raises(TypeError, match="evidence_urls"):
        _validate(report, evidence_urls=[None])
    with pytest.raises(TypeError, match="previous_reports"):
        _validate(report, previous_reports=[123])


def test_errors_are_deterministic() -> None:
    report = weekly_report()
    report["vulnerabilities"]["items"][0]["title"] = ""
    report["vulnerabilities"]["items"][0]["severity"] = "urgent"
    report["vulnerabilities"]["items"][0]["sources"] = [{"url": "http://localhost/x"}]
    first = _validate(report)
    second = _validate(report)
    assert first == second
    assert first.sections["vulnerabilities"].errors == second.sections["vulnerabilities"].errors
