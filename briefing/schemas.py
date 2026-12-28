"""JSON Schema definitions for agent-authored briefing reports (raw state).

The agent returns strict JSON.  ``briefing.validate.validate_report`` applies
these schemas one section at a time, so a bad field in one section only fails
that section and the other sections can still be published.

Archived state (the input of ``briefing.render.render_report``) is assembled by
the pipeline; it is not an agent payload.  The raw report layout is::

    weekly: vulnerabilities, papers, incidents, optional judgment
    daily:  vulnerabilities, papers, news_ctf, optional summary / extended

Every list section is ``{"items": [...], "empty_note": str | None}``.  Item
objects forbid unknown fields; all text fields are plain strings.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

SCHEMA_DIALECT = "https://json-schema.org/draft/2020-12/schema"

REPORT_TYPES: tuple[str, ...] = ("weekly", "daily")

MAIN_SECTIONS: dict[str, tuple[str, ...]] = {
    "weekly": ("vulnerabilities", "papers", "incidents"),
    "daily": ("vulnerabilities", "papers", "news_ctf"),
}

JUDGMENT_SECTION = "judgment"
DAILY_OPTIONAL_FIELDS: tuple[str, ...] = ("summary", "extended")

#: Section keys in the order the pipeline and renderer expect them.
SECTION_ORDER: dict[str, tuple[str, ...]] = {
    "weekly": (*MAIN_SECTIONS["weekly"], JUDGMENT_SECTION),
    "daily": MAIN_SECTIONS["daily"],
}

ALLOWED_TOP_LEVEL_KEYS: dict[str, frozenset[str]] = {
    "weekly": frozenset(SECTION_ORDER["weekly"]),
    "daily": frozenset((*MAIN_SECTIONS["daily"], *DAILY_OPTIONAL_FIELDS)),
}

ITEM_LIMITS: dict[str, dict[str, int]] = {
    "weekly": {"vulnerabilities": 4, "papers": 4, "incidents": 2},
    "daily": {"vulnerabilities": 8, "papers": 4, "news_ctf": 4},
}

MAX_SOURCES = 5
MAX_TAGS = 10
MAX_CVE_IDS = 10
MAX_VULN_ID_LENGTH = 64
MAX_URL_LENGTH = 2048

#: ``maxLength`` for every text field (``empty_note``/optional strings may be empty).
TEXT_LIMITS: dict[str, int] = {
    "title": 200,
    "venue": 120,
    "first_published": 64,
    "context": 900,
    "what": 1200,
    "why": 800,
    "action": 600,
    "status_note": 300,
    "preconditions": 600,
    "contribution": 800,
    "boundary": 800,
    "follow_up_reason": 300,
    "empty_note": 300,
    "source_title": 300,
    "tag": 40,
    "summary": 600,
    "judgment": 2000,
}

SEVERITIES: tuple[str, ...] = ("critical", "high", "medium", "low", "unknown")
VULN_STATUSES: tuple[str, ...] = ("in_wild", "poc", "disclosed", "disputed", "unknown")
INCIDENT_KINDS: tuple[str, ...] = ("news", "ctf")

#: ``cve_ids`` holds vulnerability identifiers, not only CVE numbers: the
#: historical daily reports also reference CNVD / CNNVD / GHSA identifiers.
VULN_ID_PATTERN = r"^(?:CVE|CNVD|CNNVD|GHSA)-[A-Za-z0-9-]+$"
#: Required text fields must contain at least one non-whitespace character.
NONBLANK_PATTERN = r"\S"


def _text(field: str, *, non_empty: bool = True) -> dict[str, Any]:
    """Build the schema for a plain-text field."""
    schema: dict[str, Any] = {"type": "string", "maxLength": TEXT_LIMITS[field]}
    if non_empty:
        schema["minLength"] = 1
        schema["pattern"] = NONBLANK_PATTERN
    return schema


SOURCE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["url"],
    "properties": {
        "url": {
            "type": "string",
            "minLength": 1,
            "maxLength": MAX_URL_LENGTH,
            "pattern": NONBLANK_PATTERN,
        },
        "title": _text("source_title", non_empty=False),
    },
}

SOURCES_SCHEMA: dict[str, Any] = {
    "type": "array",
    "minItems": 1,
    "maxItems": MAX_SOURCES,
    "items": SOURCE_SCHEMA,
}

TAGS_SCHEMA: dict[str, Any] = {
    "type": "array",
    "maxItems": MAX_TAGS,
    "items": {
        "type": "string",
        "minLength": 1,
        "maxLength": TEXT_LIMITS["tag"],
        "pattern": NONBLANK_PATTERN,
    },
}

CVE_IDS_SCHEMA: dict[str, Any] = {
    "type": "array",
    "maxItems": MAX_CVE_IDS,
    "items": {
        "type": "string",
        "maxLength": MAX_VULN_ID_LENGTH,
        "pattern": VULN_ID_PATTERN,
    },
}

VULNERABILITY_ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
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
    ],
    "properties": {
        "title": _text("title"),
        "severity": {"type": "string", "enum": list(SEVERITIES)},
        "first_published": _text("first_published"),
        "context": _text("context"),
        "what": _text("what"),
        "why": _text("why"),
        "action": _text("action"),
        "status": {"type": "string", "enum": list(VULN_STATUSES)},
        "status_note": _text("status_note", non_empty=False),
        "preconditions": _text("preconditions"),
        "cve_ids": CVE_IDS_SCHEMA,
        "tags": TAGS_SCHEMA,
        "follow_up": {"type": "boolean"},
        "follow_up_reason": _text("follow_up_reason", non_empty=False),
        "sources": SOURCES_SCHEMA,
    },
}

PAPER_ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["title", "venue", "first_published", "contribution", "why", "sources"],
    "properties": {
        "title": _text("title"),
        "venue": _text("venue"),
        "first_published": _text("first_published"),
        "contribution": _text("contribution"),
        "why": _text("why"),
        "boundary": _text("boundary", non_empty=False),
        "follow_up": {"type": "boolean"},
        "follow_up_reason": _text("follow_up_reason", non_empty=False),
        "sources": SOURCES_SCHEMA,
    },
}

#: Used for weekly ``incidents`` and daily ``news_ctf``.
INCIDENT_ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["title", "first_published", "what", "why", "sources"],
    "properties": {
        "title": _text("title"),
        "first_published": _text("first_published"),
        "what": _text("what"),
        "why": _text("why"),
        "kind": {"type": "string", "enum": list(INCIDENT_KINDS)},
        "follow_up": {"type": "boolean"},
        "follow_up_reason": _text("follow_up_reason", non_empty=False),
        "sources": SOURCES_SCHEMA,
    },
}

JUDGMENT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["text"],
    "properties": {"text": _text("judgment")},
}

SUMMARY_SCHEMA: dict[str, Any] = _text("summary")
EXTENDED_SCHEMA: dict[str, Any] = {"type": "boolean"}

ENVELOPE_SCHEMAS: dict[str, dict[str, Any]] = {
    "summary": SUMMARY_SCHEMA,
    "extended": EXTENDED_SCHEMA,
}


def _list_section_schema(item_schema: dict[str, Any], max_items: int) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["items", "empty_note"],
        "properties": {
            "items": {"type": "array", "maxItems": max_items, "items": item_schema},
            "empty_note": {
                "type": ["string", "null"],
                "maxLength": TEXT_LIMITS["empty_note"],
            },
        },
    }


_ITEM_SCHEMAS: dict[str, dict[str, Any]] = {
    "vulnerabilities": VULNERABILITY_ITEM_SCHEMA,
    "papers": PAPER_ITEM_SCHEMA,
    "incidents": INCIDENT_ITEM_SCHEMA,
    "news_ctf": INCIDENT_ITEM_SCHEMA,
}

#: Schema for every section in ``SECTION_ORDER`` (including weekly ``judgment``).
SECTION_SCHEMAS: dict[str, dict[str, dict[str, Any]]] = {
    "weekly": {
        **{
            name: _list_section_schema(
                _ITEM_SCHEMAS[name], ITEM_LIMITS["weekly"][name]
            )
            for name in MAIN_SECTIONS["weekly"]
        },
        JUDGMENT_SECTION: JUDGMENT_SCHEMA,
    },
    "daily": {
        name: _list_section_schema(_ITEM_SCHEMAS[name], ITEM_LIMITS["daily"][name])
        for name in MAIN_SECTIONS["daily"]
    },
}


def section_schema(report_type: str, section: str) -> dict[str, Any]:
    """Return the JSON Schema for one raw-report section.

    Raises ``ValueError`` for an unknown report type or section.
    """
    if report_type not in REPORT_TYPES:
        raise ValueError(f"不支持的 report_type: {report_type!r}")
    try:
        return SECTION_SCHEMAS[report_type][section]
    except KeyError:
        raise ValueError(
            f"report_type {report_type!r} 没有栏目 {section!r}"
        ) from None


def report_schema(report_type: str) -> dict[str, Any]:
    """Return the complete top-level JSON Schema for one raw report type.

    The returned schema is a standalone ``object`` schema that embeds (copies
    of) ``SECTION_SCHEMAS`` rather than referencing them, so the prompt can
    show a single self-contained document to the model.  It stays in sync with
    the constants above:

    * top-level properties are exactly ``ALLOWED_TOP_LEVEL_KEYS[report_type]``
      and unknown top-level fields are rejected (``additionalProperties: false``);
    * top-level ``required`` lists ``MAIN_SECTIONS[report_type]``;
    * weekly ``judgment`` is optional and may also be ``null``;
    * daily ``summary`` / ``extended`` are optional.

    Every call returns a fresh deep copy, so callers and tests cannot mutate
    the module-level schema constants through the returned object.

    Raises:
        ValueError: unknown ``report_type``.
    """
    if report_type not in REPORT_TYPES:
        raise ValueError(f"不支持的 report_type: {report_type!r}")

    properties: dict[str, Any] = {
        name: deepcopy(SECTION_SCHEMAS[report_type][name])
        for name in SECTION_ORDER[report_type]
    }
    if report_type == "weekly":
        # ``judgment`` is optional; ``null`` is allowed as "no judgment".
        properties[JUDGMENT_SECTION] = {
            "anyOf": [
                {"type": "null"},
                deepcopy(SECTION_SCHEMAS["weekly"][JUDGMENT_SECTION]),
            ]
        }
    else:
        for field in DAILY_OPTIONAL_FIELDS:
            properties[field] = deepcopy(ENVELOPE_SCHEMAS[field])

    return {
        "$schema": SCHEMA_DIALECT,
        "title": f"{report_type} briefing report",
        "type": "object",
        "additionalProperties": False,
        "required": list(MAIN_SECTIONS[report_type]),
        "properties": properties,
    }
