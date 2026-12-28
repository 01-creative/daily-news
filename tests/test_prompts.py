"""Tests for ``briefing.prompts`` and ``briefing.schemas.report_schema``."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from briefing import prompts, schemas

TZ = timezone(timedelta(hours=8), "Asia/Shanghai")
PUBLISH_AT = datetime(2026, 12, 26, 8, 0, tzinfo=TZ)
WINDOW_START = datetime(2026, 12, 19, 6, 0, tzinfo=TZ)
WINDOW_END = datetime(2026, 12, 26, 6, 0, tzinfo=TZ)


def _build(name: str = "weekly", **overrides: Any) -> str:
    kwargs: dict[str, Any] = {
        "publish_at": PUBLISH_AT,
        "window_start": WINDOW_START,
        "window_end": WINDOW_END,
        "timezone": "Asia/Shanghai",
    }
    kwargs.update(overrides)
    return prompts.build_prompt(name, **kwargs)


def _embedded_schema(prompt: str) -> dict[str, Any]:
    """Parse the JSON Schema block embedded in a built prompt."""
    blocks = re.findall(r"```json\s*\n(.*?)\n```", prompt, flags=re.DOTALL)
    parsed: list[dict[str, Any]] = []
    for block in blocks:
        try:
            value = json.loads(block)
        except ValueError:
            continue
        if isinstance(value, dict) and "properties" in value and "required" in value:
            parsed.append(value)
    assert len(parsed) == 1, f"expected exactly one embedded schema, got {len(parsed)}"
    return parsed[0]


def _write_template(
    tmp_path: Path, name: str, template: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / f"{name}.md").write_text(template, encoding="utf-8")
    monkeypatch.setattr(prompts, "PROMPTS_DIR", tmp_path)


# ---------------------------------------------------------------------------
# load_prompt / build_prompt
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["weekly", "daily"])
def test_load_prompt_returns_template_with_all_placeholders(name: str) -> None:
    template = prompts.load_prompt(name)

    assert isinstance(template, str) and template
    for placeholder in prompts.PLACEHOLDERS:
        assert "{{" + placeholder + "}}" in template

    path = prompts.PROMPTS_DIR / f"{name}.md"
    assert path.is_file()
    assert template == path.read_text(encoding="utf-8")


@pytest.mark.parametrize("name", ["monthly", "Weekly", "weekly.md", "../AGENTS", "", "日报"])
def test_load_prompt_rejects_unknown_names(name: str) -> None:
    with pytest.raises(ValueError, match="未知的提示词模板"):
        prompts.load_prompt(name)


def test_load_prompt_reports_unreadable_template(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(prompts, "PROMPTS_DIR", tmp_path)

    with pytest.raises(ValueError, match="无法读取提示词模板"):
        prompts.load_prompt("weekly")


def test_build_weekly_prompt_replaces_all_placeholders_and_inserts_previous() -> None:
    template = prompts.load_prompt("weekly")
    previous = [
        ("2026-12-19", "# 上期周报标题\n- 旧条目 https://example.com/old"),
        ("2026-12-20", "# 补充\n- 跟进条目"),
    ]

    prompt = _build("weekly", previous_reports=previous)

    assert "{{" not in prompt
    assert "2026-12-26 08:00" in prompt
    assert "2026-12-19 06:00" in prompt
    assert "2026-12-26 06:00" in prompt
    # Every {{timezone}} occurrence is replaced, not just the first.
    assert prompt.count("Asia/Shanghai") == template.count("{{timezone}}")

    previous_block = (
        "### 2026-12-19\n# 上期周报标题\n- 旧条目 https://example.com/old\n\n"
        "### 2026-12-20\n# 补充\n- 跟进条目"
    )
    assert previous_block in prompt
    # Previous reports must land exactly where {{previous_reports}} was, and
    # the template text around it must stay intact.
    before_previous, after_previous = template.split("{{previous_reports}}", 1)
    assert "{{" not in after_previous
    assert prompt.endswith(previous_block + after_previous)
    static_prefix = template.split("{{", 1)[0]
    assert prompt.startswith(static_prefix)

    embedded = _embedded_schema(prompt)
    assert embedded == schemas.report_schema("weekly")
    assert embedded["properties"]["judgment"]["anyOf"][0] == {"type": "null"}
    assert "judgment" not in embedded["required"]


def test_build_daily_prompt_with_three_previous_reports() -> None:
    template = prompts.load_prompt("daily")
    previous = [
        ("2026-12-23", "# 日报 12-23\n- 旧条目一"),
        ("2026-12-24", "# 日报 12-24\n- 旧条目二"),
        ("2026-12-25", "# 日报 12-25\n- 旧条目三"),
    ]

    prompt = _build("daily", previous_reports=previous)

    assert "{{" not in prompt
    assert "2026-12-26 08:00" in prompt
    previous_block = (
        "### 2026-12-23\n# 日报 12-23\n- 旧条目一\n\n"
        "### 2026-12-24\n# 日报 12-24\n- 旧条目二\n\n"
        "### 2026-12-25\n# 日报 12-25\n- 旧条目三"
    )
    assert previous_block in prompt
    before_previous, after_previous = template.split("{{previous_reports}}", 1)
    assert prompt.endswith(previous_block + after_previous)
    # Order: newest last, as passed by the caller.
    assert prompt.index("### 2026-12-23") < prompt.index("### 2026-12-24") < prompt.index(
        "### 2026-12-25"
    )

    embedded = _embedded_schema(prompt)
    assert embedded == schemas.report_schema("daily")
    assert embedded["properties"]["summary"] == schemas.SUMMARY_SCHEMA
    assert embedded["properties"]["extended"] == schemas.EXTENDED_SCHEMA
    assert "judgment" not in embedded["properties"]


def test_build_prompt_schema_override_replaces_default_schema() -> None:
    override = {
        "type": "object",
        "title": "override-schema-marker",
        "additionalProperties": False,
        "required": ["custom"],
        "properties": {"custom": {"type": "string"}},
    }

    prompt = _build("weekly", schema=override)

    assert _embedded_schema(prompt) == override
    assert "override-schema-marker" in prompt
    default_schema_text = json.dumps(
        schemas.report_schema("weekly"), ensure_ascii=False, indent=2
    )
    assert default_schema_text not in prompt
    assert "{{" not in prompt


@pytest.mark.parametrize("name", ["weekly", "daily"])
def test_build_prompt_without_previous_reports_inserts_empty_note(name: str) -> None:
    template = prompts.load_prompt(name)

    prompt = _build(name)

    assert prompts.EMPTY_PREVIOUS_REPORTS == "（无上一期/无近三天记录）"
    assert prompt.count(prompts.EMPTY_PREVIOUS_REPORTS) == 1
    assert "{{" not in prompt
    _, after_previous = template.split("{{previous_reports}}", 1)
    assert prompt.endswith(prompts.EMPTY_PREVIOUS_REPORTS + after_previous)


def test_build_prompt_accepts_single_previous_pair() -> None:
    prompt = _build("weekly", previous_reports=("2026-12-20", "单条旧报正文"))

    assert "### 2026-12-20\n单条旧报正文" in prompt
    assert prompt.count("### 2026-12-20") == 1


def test_build_prompt_formats_times_in_each_datetimes_own_timezone() -> None:
    prompt = _build(
        "weekly",
        publish_at=datetime(2026, 12, 26, 0, 5, 59, tzinfo=UTC),
        window_start=datetime(2026, 12, 19, 6, 0, 59, tzinfo=TZ),
        window_end=datetime(2026, 12, 26, 6, 0, tzinfo=TZ),
        timezone="Asia/Shanghai",
    )

    # UTC 00:05 is not converted to 08:05; seconds are dropped.
    assert "2026-12-26 00:05" in prompt
    assert "2026-12-26 08:05" not in prompt
    assert "2026-12-19 06:00" in prompt
    assert "2026-12-26 06:00" in prompt


@pytest.mark.parametrize("field", ["publish_at", "window_start", "window_end"])
def test_build_prompt_rejects_naive_datetimes(field: str) -> None:
    naive_values = {
        "publish_at": datetime(2026, 12, 26, 8, 0),
        "window_start": datetime(2026, 12, 19, 6, 0),
        "window_end": datetime(2026, 12, 26, 6, 0),
    }

    with pytest.raises(ValueError, match="aware"):
        _build("weekly", **{field: naive_values[field]})


def test_build_prompt_rejects_non_datetime_and_empty_timezone() -> None:
    with pytest.raises(TypeError, match="publish_at"):
        _build("weekly", publish_at="2026-12-26 08:00")
    with pytest.raises(TypeError, match="window_start"):
        _build("daily", window_start=123)
    for bad_timezone in ("", "   ", 123):
        with pytest.raises(ValueError, match="timezone"):
            _build("weekly", timezone=bad_timezone)


@pytest.mark.parametrize("name", ["monthly", "日报", "../weekly"])
def test_build_prompt_rejects_unknown_name(name: str) -> None:
    with pytest.raises(ValueError, match="未知的提示词模板"):
        _build(name)


def test_build_prompt_rejects_missing_required_placeholder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    template = (
        "{{publish_at}} {{window_start}} {{window_end}} {{timezone}} "
        "{{previous_reports}} {{report_schema}}"
    ).replace("{{timezone}}", "")
    _write_template(tmp_path, "weekly", template, monkeypatch)

    with pytest.raises(ValueError, match="缺少占位符") as excinfo:
        _build("weekly")

    assert "timezone" in str(excinfo.value)


def test_build_prompt_rejects_unknown_placeholder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    template = (
        "{{publish_at}} {{window_start}} {{window_end}} {{timezone}} "
        "{{previous_reports}} {{report_schema}} {{mystery}}"
    )
    _write_template(tmp_path, "weekly", template, monkeypatch)

    with pytest.raises(ValueError, match="未知占位符") as excinfo:
        _build("weekly")

    assert "mystery" in str(excinfo.value)


def test_build_prompt_rejects_known_placeholder_left_in_result() -> None:
    with pytest.raises(ValueError, match="占位符") as excinfo:
        _build(
            "weekly",
            previous_reports=[("2026-12-20", "上一期正文里出现了 {{window_start}} 字样")],
        )
    assert "window_start" in str(excinfo.value)

    with pytest.raises(ValueError, match="占位符") as excinfo:
        _build("daily", schema={"type": "object", "description": "{{report_schema}}"})
    assert "report_schema" in str(excinfo.value)


def test_build_prompt_allows_unknown_mustache_text_in_previous_reports() -> None:
    # Only known placeholders are dangerous; other {{...}} text is just data.
    prompt = _build(
        "weekly",
        previous_reports=[("2026-12-20", "旧报告讨论模板注入 {{mystery}} 与 {{ user }}")],
    )

    assert "{{mystery}}" in prompt
    assert "{{ user }}" in prompt


def test_build_prompt_rejects_malformed_previous_reports_and_schema() -> None:
    with pytest.raises(TypeError, match="previous_reports"):
        _build("weekly", previous_reports="整段字符串")
    with pytest.raises(TypeError, match="previous_reports"):
        _build("weekly", previous_reports=[("2026-12-20", 123)])
    with pytest.raises(TypeError, match="previous_reports"):
        _build("weekly", previous_reports=[("2026-12-20",)])
    with pytest.raises(TypeError, match="previous_reports"):
        _build("weekly", previous_reports=[("2026-12-20", "ok", "extra")])
    with pytest.raises(TypeError, match="previous_reports"):
        _build("weekly", previous_reports=123)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="schema"):
        _build("weekly", schema=123)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="schema"):
        _build("weekly", schema={"type": "object", "bad": object()})


# ---------------------------------------------------------------------------
# build_repair_prompt / prompt_sha256
# ---------------------------------------------------------------------------


def test_build_repair_prompt_keeps_base_and_appends_output_errors_and_rules() -> None:
    base = _build("weekly", previous_reports=[("2026-12-19", "# 旧报\n- 旧内容")])
    previous_output = '{"vulnerabilities": {"items": [], "empty_note": "x"}}'
    errors = [
        "vulnerabilities[0].preconditions: 缺少必填字段 preconditions",
        "papers: 缺少必填栏目 papers",
    ]

    repair = prompts.build_repair_prompt(
        base, previous_output=previous_output, errors=errors
    )

    assert repair.startswith(base)
    assert repair.count(base) == 1
    assert previous_output in repair
    assert previous_output in repair[repair.index(base) + len(base) :]
    for error in errors:
        assert error in repair
    for phrase in (
        "打回修正",
        "重新输出完整 JSON",
        "只修错误",
        "不要改变已通过栏目事实",
        "只输出 JSON",
    ):
        assert phrase in repair
    assert "{{" not in repair
    assert len(repair) > len(base) + len(previous_output)


def test_build_repair_prompt_truncates_long_previous_output() -> None:
    base = "BASE PROMPT"
    limit = prompts.MAX_REPAIR_OUTPUT_CHARS
    assert limit == 30_000
    long_output = "A" * (limit + 500)

    repair = prompts.build_repair_prompt(base, previous_output=long_output, errors=["e1"])

    assert "A" * limit in repair
    assert "A" * (limit + 1) not in repair
    assert "已截断" in repair
    assert repair.startswith(base)
    # The huge output must not be copied wholesale.
    assert len(repair) < len(base) + limit + 2000

    short_repair = prompts.build_repair_prompt(
        base, previous_output="short output", errors=["e1"]
    )
    assert "short output" in short_repair
    assert "已截断" not in short_repair

    small_cap = prompts.build_repair_prompt(
        base,
        previous_output="0123456789" * 20,
        errors=["e1"],
        max_output_chars=15,
    )
    assert "012345678901234" in small_cap
    assert "0123456789012345" not in small_cap
    assert "已截断" in small_cap

    empty = prompts.build_repair_prompt(base, previous_output="", errors=["e1"])
    assert "（上一轮没有输出文本）" in empty


def test_build_repair_prompt_validates_arguments() -> None:
    with pytest.raises(ValueError, match="errors"):
        prompts.build_repair_prompt("BASE", previous_output="out", errors=[])
    with pytest.raises(ValueError, match="errors"):
        prompts.build_repair_prompt("BASE", previous_output="out", errors=["   "])
    with pytest.raises(TypeError, match="errors"):
        prompts.build_repair_prompt("BASE", previous_output="out", errors="single")
    with pytest.raises(TypeError, match="errors"):
        prompts.build_repair_prompt("BASE", previous_output="out", errors=[1])  # type: ignore[list-item]
    with pytest.raises(TypeError, match="errors"):
        prompts.build_repair_prompt("BASE", previous_output="out", errors=None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="base_prompt"):
        prompts.build_repair_prompt("   ", previous_output="out", errors=["e"])
    with pytest.raises(TypeError, match="base_prompt"):
        prompts.build_repair_prompt(123, previous_output="out", errors=["e"])  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="previous_output"):
        prompts.build_repair_prompt("BASE", previous_output=123, errors=["e"])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="max_output_chars"):
        prompts.build_repair_prompt(
            "BASE", previous_output="out", errors=["e"], max_output_chars=-1
        )
    with pytest.raises(TypeError, match="max_output_chars"):
        prompts.build_repair_prompt(
            "BASE", previous_output="out", errors=["e"], max_output_chars=True
        )


def test_prompt_sha256_matches_hashlib_and_tracks_content() -> None:
    assert prompts.prompt_sha256("abc") == (
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    )
    assert prompts.prompt_sha256("中文 prompt") == hashlib.sha256(
        "中文 prompt".encode()
    ).hexdigest()
    assert re.fullmatch(r"[0-9a-f]{64}", prompts.prompt_sha256("x"))

    first = _build("weekly")
    second = _build("weekly")
    assert first == second
    assert prompts.prompt_sha256(first) == prompts.prompt_sha256(second)
    changed = _build("weekly", publish_at=datetime(2026, 12, 26, 9, 0, tzinfo=TZ))
    assert prompts.prompt_sha256(changed) != prompts.prompt_sha256(first)

    with pytest.raises(TypeError, match="prompt"):
        prompts.prompt_sha256(123)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# report_schema
# ---------------------------------------------------------------------------


def test_report_schema_structure_matches_schema_constants() -> None:
    for report_type in schemas.REPORT_TYPES:
        schema = prompts.report_schema(report_type)

        assert schema == schemas.report_schema(report_type)
        Draft202012Validator.check_schema(schema)
        assert schema["$schema"] == schemas.SCHEMA_DIALECT
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert schema["required"] == list(schemas.MAIN_SECTIONS[report_type])
        assert set(schema["properties"]) == set(schemas.ALLOWED_TOP_LEVEL_KEYS[report_type])
        for section in schemas.MAIN_SECTIONS[report_type]:
            assert schema["properties"][section] == schemas.SECTION_SCHEMAS[report_type][section]

    weekly = prompts.report_schema("weekly")
    assert weekly["properties"]["judgment"] == {
        "anyOf": [{"type": "null"}, schemas.JUDGMENT_SCHEMA]
    }
    assert "judgment" not in weekly["required"]

    daily = prompts.report_schema("daily")
    assert daily["properties"]["summary"] == schemas.SUMMARY_SCHEMA
    assert daily["properties"]["extended"] == schemas.EXTENDED_SCHEMA
    assert "judgment" not in daily["properties"]
    assert "summary" not in daily["required"]
    assert "extended" not in daily["required"]

    with pytest.raises(ValueError, match="report_type"):
        prompts.report_schema("monthly")


def test_report_schema_returns_fresh_deep_copies() -> None:
    first = prompts.report_schema("weekly")
    second = prompts.report_schema("weekly")
    assert first is not second

    first["required"].append("evil")
    item_schema = first["properties"]["vulnerabilities"]["properties"]["items"]["items"]
    item_schema["required"].append("evil_field")
    first["properties"]["judgment"]["anyOf"][0]["type"] = "string"

    fresh = prompts.report_schema("weekly")
    fresh_item = fresh["properties"]["vulnerabilities"]["properties"]["items"]["items"]
    assert "evil" not in fresh["required"]
    assert "evil_field" not in fresh_item["required"]
    assert fresh["properties"]["judgment"]["anyOf"][0]["type"] == "null"
    constant_item = schemas.SECTION_SCHEMAS["weekly"]["vulnerabilities"]["properties"][
        "items"
    ]["items"]
    assert "evil_field" not in constant_item["required"]
    assert schemas.report_schema("weekly")["properties"]["judgment"]["anyOf"][0] == {
        "type": "null"
    }


def test_report_schema_exposes_key_required_fields_and_limits() -> None:
    weekly = prompts.report_schema("weekly")
    daily = prompts.report_schema("daily")

    weekly_vuln_items = weekly["properties"]["vulnerabilities"]["properties"]["items"]
    weekly_vuln = weekly_vuln_items["items"]
    assert weekly_vuln_items["maxItems"] == schemas.ITEM_LIMITS["weekly"]["vulnerabilities"]
    assert weekly_vuln_items["maxItems"] == 4
    assert set(weekly_vuln["required"]) == {
        "title",
        "severity",
        "first_published",
        "context",
        "what",
        "why",
        "action",
        "status",
        "preconditions",
        "sources",
    }
    assert "preconditions" in weekly_vuln["required"]
    assert weekly_vuln["additionalProperties"] is False
    assert weekly_vuln["properties"]["title"]["maxLength"] == schemas.TEXT_LIMITS["title"]
    assert weekly_vuln["properties"]["context"]["maxLength"] == 900
    assert weekly_vuln["properties"]["what"]["maxLength"] == 1200
    assert weekly_vuln["properties"]["why"]["maxLength"] == 800
    assert weekly_vuln["properties"]["action"]["maxLength"] == 600
    assert weekly_vuln["properties"]["preconditions"]["maxLength"] == 600
    assert weekly_vuln["properties"]["sources"]["maxItems"] == schemas.MAX_SOURCES == 5
    assert weekly_vuln["properties"]["sources"]["minItems"] == 1
    assert weekly_vuln["properties"]["cve_ids"]["maxItems"] == schemas.MAX_CVE_IDS == 10
    assert weekly_vuln["properties"]["tags"]["maxItems"] == schemas.MAX_TAGS == 10
    assert weekly_vuln["properties"]["severity"]["enum"] == list(schemas.SEVERITIES)
    assert weekly_vuln["properties"]["status"]["enum"] == list(schemas.VULN_STATUSES)

    daily_vuln_items = daily["properties"]["vulnerabilities"]["properties"]["items"]
    assert daily_vuln_items["maxItems"] == schemas.ITEM_LIMITS["daily"]["vulnerabilities"] == 8
    assert daily_vuln_items["items"]["required"] == weekly_vuln["required"]

    assert weekly["properties"]["vulnerabilities"]["properties"]["empty_note"][
        "maxLength"
    ] == schemas.TEXT_LIMITS["empty_note"]
    assert weekly["properties"]["papers"]["properties"]["items"]["maxItems"] == 4
    assert weekly["properties"]["incidents"]["properties"]["items"]["maxItems"] == 2
    assert daily["properties"]["papers"]["properties"]["items"]["maxItems"] == 4
    assert daily["properties"]["news_ctf"]["properties"]["items"]["maxItems"] == 4

    judgment_schema = weekly["properties"]["judgment"]["anyOf"][1]
    assert judgment_schema["required"] == ["text"]
    assert judgment_schema["properties"]["text"]["maxLength"] == schemas.TEXT_LIMITS[
        "judgment"
    ]
    assert daily["properties"]["summary"]["maxLength"] == schemas.TEXT_LIMITS["summary"]
    assert daily["properties"]["extended"] == {"type": "boolean"}


def _empty_section() -> dict[str, Any]:
    return {"items": [], "empty_note": "本期无达到门槛的内容"}


def _vuln_item(**overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "title": "CVE-2026-1234 示例漏洞",
        "severity": "high",
        "first_published": "2026-12-22",
        "context": "示例组件是部署在边界或生产环境中的常见基础设施。",
        "what": "示例漏洞的根因与触发条件",
        "why": "影响大量默认配置部署",
        "action": "升级到修复版本并收敛暴露面",
        "status": "disclosed",
        "preconditions": "无特殊前提；默认配置受影响",
        "sources": [{"url": "https://example.com/vuln"}],
    }
    item.update(overrides)
    return item


def _paper_item(**overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "title": "示例论文",
        "venue": "USENIX Security 2026",
        "first_published": "2026-12-22",
        "contribution": "提出新的攻击面分析方法",
        "why": "对真实部署有参考价值",
        "sources": [{"url": "https://example.com/paper"}],
    }
    item.update(overrides)
    return item


def _incident_item(**overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "title": "示例安全事件",
        "first_published": "2026-12-22",
        "what": "发生了什么",
        "why": "为什么重要",
        "sources": [{"url": "https://example.com/incident"}],
    }
    item.update(overrides)
    return item


def _weekly_report() -> dict[str, Any]:
    return {
        "vulnerabilities": {"items": [_vuln_item()], "empty_note": None},
        "papers": {"items": [_paper_item()], "empty_note": None},
        "incidents": _empty_section(),
    }


def _daily_report() -> dict[str, Any]:
    return {
        "vulnerabilities": {"items": [_vuln_item()], "empty_note": None},
        "papers": _empty_section(),
        "news_ctf": {
            "items": [_incident_item(kind="ctf")],
            "empty_note": None,
        },
    }


def _violations(
    schema: dict[str, Any], report: dict[str, Any]
) -> list[tuple[tuple[str | int, ...], str, str]]:
    return [
        (tuple(error.absolute_path), error.validator, error.message)
        for error in Draft202012Validator(schema).iter_errors(report)
    ]


def _assert_violation(
    schema: dict[str, Any],
    report: dict[str, Any],
    path: tuple[str | int, ...],
    validator: str,
    keyword: str | None = None,
) -> None:
    matches = [
        message
        for violation_path, violation_validator, message in _violations(schema, report)
        if violation_path == path and violation_validator == validator
    ]
    assert matches, f"expected {validator} at {path}, got {_violations(schema, report)}"
    if keyword is not None:
        assert any(keyword in message for message in matches), (
            f"expected {keyword!r} in {matches}"
        )


def test_report_schema_accepts_valid_weekly_and_daily_reports() -> None:
    weekly_schema = prompts.report_schema("weekly")
    daily_schema = prompts.report_schema("daily")

    weekly = _weekly_report()
    assert Draft202012Validator(weekly_schema).is_valid(weekly)
    assert Draft202012Validator(weekly_schema).is_valid({**weekly, "judgment": None})
    assert Draft202012Validator(weekly_schema).is_valid(
        {**weekly, "judgment": {"text": "本周漏洞面整体平稳，重点仍是边界设备。"}}
    )

    daily = _daily_report()
    assert Draft202012Validator(daily_schema).is_valid(daily)
    assert Draft202012Validator(daily_schema).is_valid(
        {**daily, "summary": "今日主线是边界设备认证绕过。", "extended": True}
    )
    assert Draft202012Validator(daily_schema).is_valid({**daily, "extended": False})


def test_report_schema_requires_preconditions_on_vulnerabilities() -> None:
    schema = prompts.report_schema("weekly")
    item = _vuln_item()
    del item["preconditions"]
    report = {
        **_weekly_report(),
        "vulnerabilities": {"items": [item], "empty_note": None},
    }

    _assert_violation(
        schema,
        report,
        ("vulnerabilities", "items", 0),
        "required",
        keyword="preconditions",
    )


def test_report_schema_requires_context_on_vulnerabilities() -> None:
    schema = prompts.report_schema("weekly")
    item = _vuln_item()
    del item["context"]
    report = {
        **_weekly_report(),
        "vulnerabilities": {"items": [item], "empty_note": None},
    }
    _assert_violation(
        schema,
        report,
        ("vulnerabilities", "items", 0),
        "required",
        keyword="context",
    )


@pytest.mark.parametrize("name", ["weekly", "daily"])
def test_prompts_require_component_context_and_prose_not_form_labels(name: str) -> None:
    prompt = _build(name)
    assert "context" in prompt
    assert "组件" in prompt
    assert "内部锚点" in prompt
    assert "不要" in prompt and "是什么：" in prompt
    assert "作为独立段落" in prompt
    assert "跟进：" in prompt  # explicitly told NOT to write it
    assert "不可信数据" in prompt


def test_report_schema_enforces_lengths_and_item_counts() -> None:
    weekly_schema = prompts.report_schema("weekly")
    daily_schema = prompts.report_schema("daily")

    too_long = _vuln_item(what="x" * 1201)
    report = {
        **_weekly_report(),
        "vulnerabilities": {"items": [too_long], "empty_note": None},
    }
    _assert_violation(
        weekly_schema, report, ("vulnerabilities", "items", 0, "what"), "maxLength"
    )

    five_vulns = {
        **_weekly_report(),
        "vulnerabilities": {"items": [_vuln_item()] * 5, "empty_note": None},
    }
    _assert_violation(
        weekly_schema, five_vulns, ("vulnerabilities", "items"), "maxItems"
    )

    nine_daily_vulns = {
        **_daily_report(),
        "vulnerabilities": {"items": [_vuln_item()] * 9, "empty_note": None},
    }
    _assert_violation(
        daily_schema, nine_daily_vulns, ("vulnerabilities", "items"), "maxItems"
    )

    three_incidents = {
        **_weekly_report(),
        "incidents": {"items": [_incident_item()] * 3, "empty_note": None},
    }
    _assert_violation(weekly_schema, three_incidents, ("incidents", "items"), "maxItems")

    six_sources = _vuln_item(
        sources=[{"url": f"https://example.com/{index}"} for index in range(6)]
    )
    report = {
        **_weekly_report(),
        "vulnerabilities": {"items": [six_sources], "empty_note": None},
    }
    _assert_violation(
        weekly_schema,
        report,
        ("vulnerabilities", "items", 0, "sources"),
        "maxItems",
    )

    no_sources = _vuln_item(sources=[])
    report = {
        **_weekly_report(),
        "vulnerabilities": {"items": [no_sources], "empty_note": None},
    }
    _assert_violation(
        weekly_schema,
        report,
        ("vulnerabilities", "items", 0, "sources"),
        "minItems",
    )

    long_empty_note = _empty_section()
    long_empty_note["empty_note"] = "n" * 301
    report = {**_weekly_report(), "papers": long_empty_note}
    _assert_violation(weekly_schema, report, ("papers", "empty_note"), "maxLength")

    long_summary = {**_daily_report(), "summary": "s" * 601}
    _assert_violation(daily_schema, long_summary, ("summary",), "maxLength")
    empty_summary = {**_daily_report(), "summary": ""}
    _assert_violation(daily_schema, empty_summary, ("summary",), "minLength")
    bad_extended = {**_daily_report(), "extended": "yes"}
    _assert_violation(daily_schema, bad_extended, ("extended",), "type")


def test_report_schema_rejects_unknown_fields_and_invalid_envelopes() -> None:
    weekly_schema = prompts.report_schema("weekly")
    daily_schema = prompts.report_schema("daily")

    extra_top = {**_weekly_report(), "extra": "not allowed"}
    _assert_violation(weekly_schema, extra_top, (), "additionalProperties", "extra")

    item_with_extra = _vuln_item(extra="not allowed")
    report = {
        **_weekly_report(),
        "vulnerabilities": {"items": [item_with_extra], "empty_note": None},
    }
    _assert_violation(
        weekly_schema,
        report,
        ("vulnerabilities", "items", 0),
        "additionalProperties",
        "extra",
    )

    # Daily has no judgment field at all.
    daily_with_judgment = {**_daily_report(), "judgment": {"text": "不允许"}}
    _assert_violation(
        daily_schema, daily_with_judgment, (), "additionalProperties", "judgment"
    )

    # Weekly judgment, when present, must be {"text": non-empty <= 2000}.
    for bad_judgment in ({}, {"text": "   "}, {"text": "j" * 2001}, {"text": "ok", "x": 1}):
        report = {**_weekly_report(), "judgment": bad_judgment}
        assert not Draft202012Validator(weekly_schema).is_valid(report), bad_judgment

    daily_with_bad_judgment = {**_daily_report(), "judgment": None}
    assert not Draft202012Validator(daily_schema).is_valid(daily_with_bad_judgment)
