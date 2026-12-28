"""Schema contract tests for ``briefing.schemas``.

These pin the raw-report contract independently of ``briefing.validate`` so a
schema edit (new field, loosened limit, dropped enum) fails here even before
semantic validation is exercised.
"""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from briefing import schemas

WEEKLY_SECTIONS = ("vulnerabilities", "papers", "incidents")
DAILY_SECTIONS = ("vulnerabilities", "papers", "news_ctf")
VULN_REQUIRED = {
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
VULN_OPTIONAL = {"cve_ids", "tags", "status_note", "follow_up", "follow_up_reason"}
PAPER_REQUIRED = {"title", "venue", "first_published", "contribution", "why", "sources"}
PAPER_OPTIONAL = {"boundary", "follow_up", "follow_up_reason"}
INCIDENT_REQUIRED = {"title", "first_published", "what", "why", "sources"}
INCIDENT_OPTIONAL = {"kind", "follow_up", "follow_up_reason"}


def _list_section_schema(report_type: str, name: str) -> dict[str, Any]:
    return schemas.SECTION_SCHEMAS[report_type][name]


def _item_schema(report_type: str, name: str) -> dict[str, Any]:
    return _list_section_schema(report_type, name)["properties"]["items"]["items"]


def _all_object_schemas() -> list[tuple[str, dict[str, Any]]]:
    found: list[tuple[str, dict[str, Any]]] = []
    for report_type, sections in schemas.SECTION_SCHEMAS.items():
        for name, schema in sections.items():
            found.append((f"{report_type}.{name}", schema))
            if name != schemas.JUDGMENT_SECTION:
                found.append((f"{report_type}.{name}.item", _item_schema(report_type, name)))
    found.append(("judgment", schemas.JUDGMENT_SCHEMA))
    found.append(("source", schemas.SOURCE_SCHEMA))
    return found


def test_every_schema_is_valid_draft_2020_12() -> None:
    for label, schema in _all_object_schemas():
        try:
            Draft202012Validator.check_schema(schema)
        except Exception as exc:  # pragma: no cover - failure message only
            raise AssertionError(f"invalid schema {label}: {exc}") from exc
    for field, schema in schemas.ENVELOPE_SCHEMAS.items():
        try:
            Draft202012Validator.check_schema(schema)
        except Exception as exc:  # pragma: no cover - failure message only
            raise AssertionError(f"invalid envelope schema {field}: {exc}") from exc
    for report_type, sections in schemas.SECTION_SCHEMAS.items():
        assert set(sections) == set(schemas.SECTION_ORDER[report_type])


def test_section_and_top_level_layout_matches_taskbook() -> None:
    assert schemas.REPORT_TYPES == ("weekly", "daily")
    assert schemas.MAIN_SECTIONS == {
        "weekly": WEEKLY_SECTIONS,
        "daily": DAILY_SECTIONS,
    }
    assert schemas.SECTION_ORDER == {
        "weekly": (*WEEKLY_SECTIONS, "judgment"),
        "daily": DAILY_SECTIONS,
    }
    assert schemas.SECTION_SCHEMAS["weekly"].keys() == set(schemas.SECTION_ORDER["weekly"])
    assert schemas.SECTION_SCHEMAS["daily"].keys() == set(schemas.SECTION_ORDER["daily"])
    assert schemas.ALLOWED_TOP_LEVEL_KEYS["weekly"] == {
        "vulnerabilities",
        "papers",
        "incidents",
        "judgment",
    }
    assert schemas.ALLOWED_TOP_LEVEL_KEYS["daily"] == {
        "vulnerabilities",
        "papers",
        "news_ctf",
        "summary",
        "extended",
    }
    assert schemas.DAILY_OPTIONAL_FIELDS == ("summary", "extended")
    assert "summary" not in schemas.ALLOWED_TOP_LEVEL_KEYS["weekly"]
    assert "judgment" not in schemas.ALLOWED_TOP_LEVEL_KEYS["daily"]


def test_list_section_schemas_are_strict_and_apply_item_limits() -> None:
    expected_limits = {
        ("weekly", "vulnerabilities"): 4,
        ("weekly", "papers"): 4,
        ("weekly", "incidents"): 2,
        ("daily", "vulnerabilities"): 8,
        ("daily", "papers"): 4,
        ("daily", "news_ctf"): 4,
    }
    assert schemas.ITEM_LIMITS == {
        "weekly": {"vulnerabilities": 4, "papers": 4, "incidents": 2},
        "daily": {"vulnerabilities": 8, "papers": 4, "news_ctf": 4},
    }
    for (report_type, name), limit in expected_limits.items():
        schema = _list_section_schema(report_type, name)
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == {"items", "empty_note"}
        items = schema["properties"]["items"]
        assert items["type"] == "array"
        assert items["maxItems"] == limit
        assert items["items"]["additionalProperties"] is False
        empty_note = schema["properties"]["empty_note"]
        assert empty_note["type"] == ["string", "null"]
        assert empty_note["maxLength"] == schemas.TEXT_LIMITS["empty_note"]


def test_item_schemas_are_strict_and_match_taskbook_fields() -> None:
    cases = [
        ("weekly", "vulnerabilities", VULN_REQUIRED, VULN_OPTIONAL),
        ("daily", "vulnerabilities", VULN_REQUIRED, VULN_OPTIONAL),
        ("weekly", "papers", PAPER_REQUIRED, PAPER_OPTIONAL),
        ("daily", "papers", PAPER_REQUIRED, PAPER_OPTIONAL),
        ("weekly", "incidents", INCIDENT_REQUIRED, INCIDENT_OPTIONAL),
        ("daily", "news_ctf", INCIDENT_REQUIRED, INCIDENT_OPTIONAL),
    ]
    for report_type, name, required, optional in cases:
        item = _item_schema(report_type, name)
        assert item["type"] == "object"
        assert item["additionalProperties"] is False
        assert set(item["required"]) == required
        assert set(item["properties"]) == required | optional
        for field in required:
            assert field in item["properties"]


def test_same_item_schema_is_reused_between_report_types() -> None:
    assert _item_schema("weekly", "vulnerabilities") == _item_schema("daily", "vulnerabilities")
    assert _item_schema("weekly", "papers") == _item_schema("daily", "papers")
    assert _item_schema("weekly", "incidents") == _item_schema("daily", "news_ctf")


def test_enum_fields_match_taskbook() -> None:
    vuln = _item_schema("weekly", "vulnerabilities")["properties"]
    assert vuln["severity"]["enum"] == ["critical", "high", "medium", "low", "unknown"]
    assert vuln["status"]["enum"] == ["in_wild", "poc", "disclosed", "disputed", "unknown"]
    incident = _item_schema("weekly", "incidents")["properties"]
    assert incident["kind"]["enum"] == ["news", "ctf"]
    assert incident["kind"]["type"] == "string"
    assert schemas.SEVERITIES == ("critical", "high", "medium", "low", "unknown")
    assert schemas.VULN_STATUSES == ("in_wild", "poc", "disclosed", "disputed", "unknown")
    assert schemas.INCIDENT_KINDS == ("news", "ctf")


def test_cve_ids_accept_cve_cnvd_cnnvd_and_ghsa_identifiers() -> None:
    assert schemas.VULN_ID_PATTERN == r"^(?:CVE|CNVD|CNNVD|GHSA)-[A-Za-z0-9-]+$"
    cve_ids = _item_schema("weekly", "vulnerabilities")["properties"]["cve_ids"]
    assert cve_ids["type"] == "array"
    assert cve_ids["maxItems"] == schemas.MAX_CVE_IDS == 10
    item = cve_ids["items"]
    assert item["type"] == "string"
    assert item["pattern"] == schemas.VULN_ID_PATTERN
    assert item["maxLength"] == schemas.MAX_VULN_ID_LENGTH == 64
    for value in ("CVE-2026-12345", "CNVD-2026-12345", "CNNVD-202601-1234", "GHSA-h42g-x9f9-rgvr"):
        assert re.fullmatch(item["pattern"], value), value
    for value in ("2026-12345", "cve-2026-12345", "CVE-2026-1234!", "GHSA_h42g", "CVE-"):
        assert not re.fullmatch(item["pattern"], value), value


def test_tags_schema_limits_and_non_blank() -> None:
    tags = _item_schema("weekly", "vulnerabilities")["properties"]["tags"]
    assert tags["type"] == "array"
    assert tags["maxItems"] == schemas.MAX_TAGS == 10
    assert tags["items"]["type"] == "string"
    assert tags["items"]["minLength"] == 1
    assert tags["items"]["maxLength"] == schemas.TEXT_LIMITS["tag"] == 40
    assert tags["items"]["pattern"] == schemas.NONBLANK_PATTERN


def test_sources_schema_shape_and_limits() -> None:
    assert schemas.SOURCES_SCHEMA["type"] == "array"
    assert schemas.SOURCES_SCHEMA["minItems"] == 1
    assert schemas.SOURCES_SCHEMA["maxItems"] == schemas.MAX_SOURCES == 5
    item = schemas.SOURCES_SCHEMA["items"]
    assert item["type"] == "object"
    assert item["additionalProperties"] is False
    assert item["required"] == ["url"]
    assert set(item["properties"]) == {"url", "title"}
    assert item["properties"]["url"]["minLength"] == 1
    assert item["properties"]["url"]["maxLength"] == schemas.MAX_URL_LENGTH
    assert item["properties"]["title"]["maxLength"] == 300
    vuln = _item_schema("weekly", "vulnerabilities")["properties"]
    paper = _item_schema("weekly", "papers")["properties"]
    incident = _item_schema("weekly", "incidents")["properties"]
    assert vuln["sources"] == schemas.SOURCES_SCHEMA
    assert paper["sources"] == schemas.SOURCES_SCHEMA
    assert incident["sources"] == schemas.SOURCES_SCHEMA


def test_text_limits_match_taskbook_and_every_text_field_is_bounded() -> None:
    expected = {
        "title": 200,
        "context": 900,
        "what": 1200,
        "why": 800,
        "action": 600,
        "status_note": 300,
        "preconditions": 600,
        "contribution": 800,
        "boundary": 800,
        "follow_up_reason": 300,
        "venue": 120,
        "first_published": 64,
        "empty_note": 300,
        "tag": 40,
        "source_title": 300,
        "summary": 600,
        "judgment": 2000,
    }
    for key, value in expected.items():
        assert schemas.TEXT_LIMITS[key] == value

    def assert_bounded(owner: str, prop: str, prop_schema: dict[str, Any]) -> None:
        if prop_schema.get("type") == "string":
            if "enum" in prop_schema:
                return
            assert "maxLength" in prop_schema, f"{owner}.{prop} has no maxLength"
            assert 0 < prop_schema["maxLength"] <= schemas.MAX_URL_LENGTH, f"{owner}.{prop}"
        if prop_schema.get("type") == "array":
            items = prop_schema.get("items", {})
            if items.get("type") == "string":
                assert "maxLength" in items, f"{owner}.{prop}[] has no maxLength"
            else:
                assert items.get("additionalProperties") is False
                for sub_prop, sub_schema in items.get("properties", {}).items():
                    assert_bounded(f"{owner}.{prop}[]", sub_prop, sub_schema)

    for label, schema in _all_object_schemas():
        for prop, prop_schema in schema.get("properties", {}).items():
            if prop == "items":
                assert_bounded(label, prop, prop_schema)
            else:
                assert_bounded(label, prop, prop_schema)

    vuln = _item_schema("weekly", "vulnerabilities")["properties"]
    assert vuln["title"]["maxLength"] == 200
    assert vuln["context"]["maxLength"] == 900
    assert vuln["what"]["maxLength"] == 1200
    assert vuln["why"]["maxLength"] == 800
    assert vuln["action"]["maxLength"] == 600
    assert vuln["status_note"]["maxLength"] == 300
    assert vuln["preconditions"]["maxLength"] == 600
    paper = _item_schema("weekly", "papers")["properties"]
    assert paper["contribution"]["maxLength"] == 800
    assert paper["boundary"]["maxLength"] == 800
    assert schemas.SUMMARY_SCHEMA["maxLength"] == 600
    assert schemas.JUDGMENT_SCHEMA["properties"]["text"]["maxLength"] == 2000


def test_required_text_fields_are_non_blank_while_optional_ones_may_be_empty() -> None:
    vuln = _item_schema("weekly", "vulnerabilities")["properties"]
    for field in (
        "title",
        "first_published",
        "context",
        "what",
        "why",
        "action",
        "preconditions",
    ):
        assert vuln[field]["minLength"] == 1
        assert vuln[field]["pattern"] == schemas.NONBLANK_PATTERN
    for field in ("status_note", "follow_up_reason"):
        assert "minLength" not in vuln[field]
        assert "pattern" not in vuln[field]
        assert vuln[field]["maxLength"] == schemas.TEXT_LIMITS[field]
    paper = _item_schema("weekly", "papers")["properties"]
    assert "minLength" not in paper["boundary"]
    assert schemas.SOURCE_SCHEMA["properties"]["title"].get("minLength") is None
    assert schemas.JUDGMENT_SCHEMA["properties"]["text"]["minLength"] == 1
    assert schemas.SUMMARY_SCHEMA["minLength"] == 1


def test_no_learning_point_field_or_string_in_schemas() -> None:
    dumped = json.dumps(
        {
            "sections": schemas.SECTION_SCHEMAS,
            "judgment": schemas.JUDGMENT_SCHEMA,
            "sources": schemas.SOURCES_SCHEMA,
            "envelope": schemas.ENVELOPE_SCHEMAS,
        },
        ensure_ascii=False,
    )
    assert "learning" not in dumped.lower()
    assert "学习" not in dumped
    for label, schema in _all_object_schemas():
        for prop in schema.get("properties", {}):
            assert "learn" not in prop.lower(), f"{label}.{prop}"
            assert "学习" not in prop, f"{label}.{prop}"


def test_judgment_and_envelope_schemas() -> None:
    assert schemas.JUDGMENT_SCHEMA["type"] == "object"
    assert schemas.JUDGMENT_SCHEMA["additionalProperties"] is False
    assert schemas.JUDGMENT_SCHEMA["required"] == ["text"]
    assert set(schemas.JUDGMENT_SCHEMA["properties"]) == {"text"}
    assert schemas.ENVELOPE_SCHEMAS["summary"] == schemas.SUMMARY_SCHEMA
    assert schemas.ENVELOPE_SCHEMAS["extended"] == schemas.EXTENDED_SCHEMA
    assert schemas.SUMMARY_SCHEMA["type"] == "string"
    assert schemas.EXTENDED_SCHEMA == {"type": "boolean"}


def test_section_schema_helper_returns_expected_schema_or_raises() -> None:
    assert schemas.section_schema("weekly", "judgment") is schemas.JUDGMENT_SCHEMA
    assert schemas.section_schema("weekly", "vulnerabilities") is (
        schemas.SECTION_SCHEMAS["weekly"]["vulnerabilities"]
    )
    assert schemas.section_schema("daily", "news_ctf") is (
        schemas.SECTION_SCHEMAS["daily"]["news_ctf"]
    )
    with pytest.raises(ValueError, match="report_type"):
        schemas.section_schema("monthly", "vulnerabilities")
    with pytest.raises(ValueError, match="没有栏目"):
        schemas.section_schema("weekly", "news_ctf")
    with pytest.raises(ValueError, match="没有栏目"):
        schemas.section_schema("daily", "judgment")
