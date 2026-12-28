"""Parsing and evidence helpers for Claude Code ``stream-json`` output.

The runtime feeds the raw JSONL emitted by
``claude ... --output-format stream-json --verbose`` into
:func:`parse_stream_json`.  Parsing is deliberately tolerant: malformed lines
are skipped and counted in ``parse_errors``; an error ``result`` never raises
here (the pipeline decides what to do with it).  Parsed events are kept on
:class:`AgentSession` for the raw audit log.

Helpers built on top of the session:

* :func:`extract_json_object` pulls the agent's raw report object out of the
  final answer (plain JSON, fenced JSON, or JSON surrounded by explanation).
* :func:`evidence_urls` collects every source URL that actually appeared in a
  successful tool run (raw spellings; ``briefing.validate`` normalizes them).
* :func:`summarize_tool_call` produces the small audit record for one tool call
  (no full result text, redacted command/query/url).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

WEBFETCH_TOOL = "WebFetch"
WEBSEARCH_TOOL = "WebSearch"
BASH_TOOL = "Bash"


@dataclass(frozen=True)
class ToolCall:
    """One paired tool invocation (``assistant tool_use`` + ``user tool_result``)."""

    name: str
    input: Mapping[str, Any]
    result_text: str | None = None
    is_error: bool = False
    permission_decision: str | None = None


@dataclass
class AgentSession:
    """Parsed view of one Claude Code stream-json run."""

    events: list[dict[str, Any]] = field(default_factory=list)
    session_id: str | None = None
    model: str | None = None
    cli_version: str | None = None
    init_tools: tuple[str, ...] = ()
    permission_mode: str | None = None
    result_text: str | None = None
    structured_output: Any = None
    is_error: bool = False
    has_result: bool = False
    result_subtype: str | None = None
    usage: dict[str, Any] | None = None
    num_turns: int | None = None
    duration_ms: int | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    parse_errors: int = 0


# ---------------------------------------------------------------------------
# stream-json parsing
# ---------------------------------------------------------------------------


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _tool_result_text(value: Any) -> str | None:
    """Recursively extract text from a ``tool_result.content`` value.

    ``content`` may be a string, a list of content blocks (``{"type": "text",
    "text": ...}``) or a nested wrapper with ``content``.  Multiple text
    pieces are joined with newlines; an explicit empty list means "result
    present but no text" (``""``), while a missing/unknown shape returns
    ``None``.
    """
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        text = value.get("text")
        if isinstance(text, str):
            return text
        if "content" in value:
            return _tool_result_text(value["content"])
        return None
    if isinstance(value, list | tuple):
        if not value:
            return ""
        pieces: list[str] = []
        found = False
        for item in value:
            piece = _tool_result_text(item)
            if piece is None:
                continue
            found = True
            if piece:
                pieces.append(piece)
        return "\n".join(pieces) if found else None
    return None


def _permission_decision_value(value: Any) -> str | None:
    """Normalize ``permission_decision`` (string or metadata mapping) to a string."""
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    if isinstance(value, Mapping):
        for key in ("decision", "permission_decision", "status"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
    return None


def _permission_decisions(event: Mapping[str, Any]) -> dict[str, str]:
    """Map ``tool_use_id -> permission decision`` from ``tool_result_meta``.

    Observed shape::

        "tool_result_meta": [
            {"id": "toolu_...",
             "permission_decision": {"decision": "accept", "source": "config", ...}}
        ]

    A string decision, a single meta object, or a ``{id: decision}`` mapping is
    also accepted for robustness.
    """
    meta = event.get("tool_result_meta")
    if isinstance(meta, Mapping):
        if any(key in meta for key in ("permission_decision", "id", "tool_use_id")):
            meta_items: list[Any] = [meta]
        else:
            meta_items = [
                {"id": key, "permission_decision": value} for key, value in meta.items()
            ]
    elif isinstance(meta, list):
        meta_items = meta
    else:
        meta_items = []

    decisions: dict[str, str] = {}
    for item in meta_items:
        if not isinstance(item, Mapping):
            continue
        tool_id = item.get("id") or item.get("tool_use_id")
        decision = _permission_decision_value(item.get("permission_decision"))
        if isinstance(tool_id, str) and tool_id and decision:
            decisions[tool_id] = decision
    return decisions


def _append_tool_use(
    block: Mapping[str, Any],
    tool_calls: list[ToolCall],
    calls_by_id: dict[str, int],
) -> None:
    name = block.get("name")
    if not isinstance(name, str) or not name:
        return
    raw_input = block.get("input")
    tool_input: dict[str, Any] = {}
    if isinstance(raw_input, Mapping):
        tool_input = dict(raw_input)
    elif isinstance(raw_input, str):
        # Tolerate providers that serialize tool input as a JSON string.
        try:
            decoded = json.loads(raw_input)
        except ValueError:
            decoded = None
        if isinstance(decoded, Mapping):
            tool_input = dict(decoded)
    tool_calls.append(ToolCall(name=name, input=tool_input))
    tool_id = block.get("id")
    if isinstance(tool_id, str) and tool_id:
        # Tool ids are unique in practice; if one repeats, the latest tool_use
        # owns the matching tool_result.
        calls_by_id[tool_id] = len(tool_calls) - 1


def _apply_tool_result(
    block: Mapping[str, Any],
    tool_calls: list[ToolCall],
    calls_by_id: dict[str, int],
    decisions: Mapping[str, str],
) -> None:
    tool_id = block.get("tool_use_id")
    if not isinstance(tool_id, str) or tool_id not in calls_by_id:
        return  # orphan result: no parsable tool_use to attach it to
    index = calls_by_id[tool_id]
    call = tool_calls[index]
    decision = decisions.get(tool_id)
    if decision is None:
        decision = _permission_decision_value(block.get("permission_decision"))
    tool_calls[index] = ToolCall(
        name=call.name,
        input=call.input,
        result_text=_tool_result_text(block.get("content")),
        is_error=block.get("is_error") is True,
        permission_decision=decision,
    )


def parse_stream_json(text: str) -> AgentSession:
    """Parse Claude Code ``stream-json`` JSONL into an :class:`AgentSession`.

    Tolerant by design:

    * blank lines are ignored; non-JSON lines, non-object JSON lines and
      truncated lines are skipped and counted in ``parse_errors``;
    * the first ``system``/``init`` event supplies session id, model, CLI
      version, exposed tools and permission mode (metadata missing from it
      falls back to other events where possible);
    * ``assistant`` ``tool_use`` blocks are paired by id with ``user``
      ``tool_result`` blocks; the result content may be a string or a block
      list; ``tool_result_meta`` supplies ``permission_decision``;
    * when several ``result`` events appear the last one wins, including its
      ``is_error``/``subtype``/``usage``/``num_turns``/``duration_ms``;
    * an error result is returned as data (``is_error=True``,
      ``structured_output=None``); this function never raises for it.  The raw
      ``result`` text stays in ``result_text`` for diagnostics and audit.

    ``structured_output`` is the result event's own ``structured_output``
    field when present, otherwise the JSON object extracted from
    ``result_text`` via :func:`extract_json_object`; it is always ``None``
    when the last result is an error or no result event was emitted.

    Raises:
        TypeError: ``text`` is not a string.
    """
    if not isinstance(text, str):
        raise TypeError("stream-json 文本必须是字符串")

    events: list[dict[str, Any]] = []
    parse_errors = 0
    # JSONL lines are separated by "\n" only.  ``str.splitlines()`` also breaks
    # on U+2028/U+2029 and other Unicode line boundaries, which are legal
    # unescaped characters inside JSON strings (Node's JSON.stringify emits
    # them raw); splitting on those would corrupt otherwise valid events.
    for raw_line in text.split("\n"):
        line = raw_line.rstrip("\r").strip().lstrip("\ufeff").strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            parse_errors += 1
            continue
        if not isinstance(event, dict):
            parse_errors += 1
            continue
        events.append(event)

    init: dict[str, Any] | None = None
    fallback_session_id: str | None = None
    fallback_model: str | None = None
    tool_calls: list[ToolCall] = []
    calls_by_id: dict[str, int] = {}
    last_result: dict[str, Any] | None = None

    for event in events:
        session_id = event.get("session_id")
        if fallback_session_id is None and isinstance(session_id, str) and session_id:
            fallback_session_id = session_id
        event_type = event.get("type")

        if event_type == "system":
            is_init = event.get("subtype") == "init" or (
                "tools" in event and "session_id" in event
            )
            if init is None and is_init:
                init = event
        elif event_type == "assistant":
            message = event.get("message")
            if not isinstance(message, Mapping):
                continue
            model = message.get("model")
            if fallback_model is None and isinstance(model, str) and model:
                fallback_model = model
            content = message.get("content")
            if isinstance(content, Mapping):
                blocks: list[Any] = [content]
            elif isinstance(content, list):
                blocks = content
            else:
                blocks = []
            for block in blocks:
                if isinstance(block, Mapping) and block.get("type") == "tool_use":
                    _append_tool_use(block, tool_calls, calls_by_id)
        elif event_type == "user":
            message = event.get("message")
            content = message.get("content") if isinstance(message, Mapping) else None
            if isinstance(content, Mapping):
                blocks = [content]
            elif isinstance(content, list):
                blocks = content
            else:
                blocks = []
            decisions = _permission_decisions(event)
            for block in blocks:
                if not isinstance(block, Mapping):
                    continue
                is_tool_result = block.get("type") == "tool_result" or (
                    "tool_use_id" in block and "content" in block
                )
                if is_tool_result:
                    _apply_tool_result(block, tool_calls, calls_by_id, decisions)
        elif event_type == "result":
            last_result = event

    session_id_value = fallback_session_id
    model_value = fallback_model
    cli_version: str | None = None
    init_tools: tuple[str, ...] = ()
    permission_mode: str | None = None
    if init is not None:
        init_session_id = init.get("session_id")
        if isinstance(init_session_id, str) and init_session_id:
            session_id_value = init_session_id
        init_model = init.get("model")
        if isinstance(init_model, str) and init_model:
            model_value = init_model
        raw_version = init.get("claude_code_version")
        if isinstance(raw_version, str) and raw_version:
            cli_version = raw_version
        raw_tools = init.get("tools")
        if isinstance(raw_tools, list | tuple):
            init_tools = tuple(tool for tool in raw_tools if isinstance(tool, str))
        raw_mode = init.get("permissionMode")
        if not isinstance(raw_mode, str) or not raw_mode:
            raw_mode = init.get("permission_mode")
        if isinstance(raw_mode, str) and raw_mode:
            permission_mode = raw_mode

    result_text: str | None = None
    structured_output: Any = None
    is_error = False
    has_result = False
    result_subtype: str | None = None
    usage: dict[str, Any] | None = None
    num_turns: int | None = None
    duration_ms: int | None = None
    if last_result is not None:
        has_result = True
        raw_result = last_result.get("result")
        if isinstance(raw_result, str):
            result_text = raw_result
        elif raw_result is not None:
            try:
                result_text = json.dumps(raw_result, ensure_ascii=False)
            except (TypeError, ValueError):
                result_text = None
        is_error = last_result.get("is_error") is True
        raw_subtype = last_result.get("subtype")
        result_subtype = raw_subtype if isinstance(raw_subtype, str) else None
        raw_usage = last_result.get("usage")
        usage = dict(raw_usage) if isinstance(raw_usage, Mapping) else None
        num_turns = _as_int(last_result.get("num_turns"))
        duration_ms = _as_int(last_result.get("duration_ms"))
        if not is_error:
            raw_structured = last_result.get("structured_output")
            if raw_structured is not None:
                structured_output = (
                    dict(raw_structured)
                    if isinstance(raw_structured, Mapping)
                    else raw_structured
                )
            elif result_text is not None:
                structured_output = extract_json_object(result_text)

    return AgentSession(
        events=events,
        session_id=session_id_value,
        model=model_value,
        cli_version=cli_version,
        init_tools=init_tools,
        permission_mode=permission_mode,
        result_text=result_text,
        structured_output=structured_output,
        is_error=is_error,
        has_result=has_result,
        result_subtype=result_subtype,
        usage=usage,
        num_turns=num_turns,
        duration_ms=duration_ms,
        tool_calls=tool_calls,
        parse_errors=parse_errors,
    )


# ---------------------------------------------------------------------------
# JSON extraction from model output
# ---------------------------------------------------------------------------

_JSON_DECODER = json.JSONDecoder()


def _json_object_size(obj: Mapping[str, Any]) -> int:
    try:
        return len(
            json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        )
    except (TypeError, ValueError, RecursionError):
        return -1


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Extract the report JSON object from model output.

    Handles a bare JSON object, Markdown-fenced JSON, JSON surrounded by
    explanation text, braces inside JSON strings, and invalid brace noise in
    the surrounding prose (a valid inner object is still found when an outer
    ``{...}`` is malformed).  Top-level JSON arrays are not answers: a valid
    array is skipped as a whole so objects nested in a list are never returned
    as if they were the report.

    When several valid candidate objects exist, the one with the largest
    canonical JSON size wins (the report is normally the biggest object);
    ties are broken in favour of the later candidate (closest to the end of
    the answer).  This handles a leading example/draft followed by the final
    report as well as a small trailing JSON snippet.

    Returns:
        The chosen JSON object as a ``dict``, or ``None`` when no valid object
        exists.  Never returns a list or another JSON type and never raises on
        malformed text.
    """
    if not isinstance(text, str) or not text:
        return None
    source = text.lstrip("\ufeff")
    decoder = json.JSONDecoder()
    candidates: list[tuple[dict[str, Any], int, int]] = []
    position = 0
    length = len(source)
    while position < length:
        brace = source.find("{", position)
        bracket = source.find("[", position)
        if brace == -1 and bracket == -1:
            break
        if bracket != -1 and (brace == -1 or bracket < brace):
            start = bracket
            opener = "["
        else:
            start = brace
            opener = "{"
        try:
            value, end = decoder.raw_decode(source, start)
        except (ValueError, RecursionError):
            position = start + 1
            continue
        if opener == "{" and isinstance(value, dict):
            candidates.append((value, _json_object_size(value), start))
        # A valid object/array is consumed as a unit, so nested objects are
        # never mistaken for top-level candidates.  A top-level array is not a
        # report object and its elements are deliberately not considered.
        position = end

    if not candidates:
        return None
    return max(candidates, key=lambda candidate: (candidate[1], candidate[2]))[0]


# ---------------------------------------------------------------------------
# Evidence URLs
# ---------------------------------------------------------------------------

# Mirrors ``briefing.validate._URL_RE``: stops at whitespace, quotes/backticks,
# angle brackets and CJK/fullwidth punctuation.  Trailing sentence punctuation
# and unbalanced closing brackets are trimmed below; full normalization (host
# case, default ports, fragments, ...) is left to ``briefing.validate``.
_URL_RE = re.compile(
    r"https?://[^\s<>\"'`\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]+",
    re.IGNORECASE,
)
_HTTP_PREFIX_RE = re.compile(r"^https?://", re.IGNORECASE)
_SEARCH_ECHO_RE = re.compile(
    r"(?im)^[ \t]*web search results for query:[^\r\n]*(?:\r?\n|$)"
)
_TRAILING_URL_PUNCTUATION = ".,;:!?'\"`*。，；：！？、…”“’"
_TRAILING_URL_CLOSERS: dict[str, str] = {")": "(", "]": "[", "}": "{", ">": "<"}


def _trim_url_edges(raw: str) -> str:
    """Drop sentence punctuation and unbalanced closing brackets glued to a URL."""
    value = raw.strip()
    while value:
        last = value[-1]
        if last in _TRAILING_URL_PUNCTUATION:
            value = value[:-1]
            continue
        opener = _TRAILING_URL_CLOSERS.get(last)
        if opener is not None and value.count(last) > value.count(opener):
            value = value[:-1]
            continue
        break
    return value


def _extract_urls(text: str) -> list[str]:
    urls: list[str] = []
    for match in _URL_RE.finditer(text):
        url = _trim_url_edges(match.group(0))
        if url:
            urls.append(url)
    return urls


def evidence_urls(session: AgentSession) -> set[str]:
    """Collect source-URL evidence from successful tool calls.

    Only calls that produced a non-error result count (a missing result or an
    ``is_error`` call contributes nothing):

    * ``WebFetch``: the input ``url`` (the page that was opened); links inside
      the returned page body are not evidence of a source being opened.
    * ``WebSearch``: every http(s) URL in the result text.  The query itself is
      never scanned, and the CLI's ``Web search results for query: "..."`` echo
      line is removed before scanning so a URL typed into the query does not
      masquerade as a search result.
    * ``Bash``: every http(s) URL in the command and in the result text.

    URLs are returned in their original spelling (only surrounding prose
    punctuation is trimmed); ``briefing.validate`` normalizes them before
    comparing against ``sources[].url``.
    """
    found: set[str] = set()
    for call in session.tool_calls:
        if call.is_error or call.result_text is None:
            continue
        if call.name == WEBFETCH_TOOL:
            raw_url = call.input.get("url")
            if isinstance(raw_url, str):
                url = raw_url.strip()
                if _HTTP_PREFIX_RE.match(url):
                    found.add(url)
        elif call.name == WEBSEARCH_TOOL:
            result_text = _SEARCH_ECHO_RE.sub("", call.result_text)
            found.update(_extract_urls(result_text))
        elif call.name == BASH_TOOL:
            command = call.input.get("command")
            if isinstance(command, str):
                found.update(_extract_urls(command))
            found.update(_extract_urls(call.result_text))
    return found


# ---------------------------------------------------------------------------
# Audit summary
# ---------------------------------------------------------------------------

REDACTED = "[REDACTED]"

#: Patterns redacted from ``input_summary`` before truncation.  The audit
#: summary must never copy credentials out of a command/query/url; full result
#: bodies are never included at all (only length + sha256).
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Private key blocks (or at least their header) must not be copied.
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
            r"[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED PRIVATE KEY]",
    ),
    (
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
        "[REDACTED PRIVATE KEY]",
    ),
    # Feishu / Lark custom bot webhooks.
    (
        re.compile(
            r"https://open\.(?:feishu\.cn|larksuite\.com)/open-apis/bot/v2/hook/"
            r"[A-Za-z0-9_-]+"
        ),
        "https://open.feishu.cn/open-apis/bot/v2/hook/[REDACTED]",
    ),
    # GitHub tokens, AWS access key ids, generic sk-... API keys.
    (
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
        REDACTED,
    ),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), REDACTED),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"), REDACTED),
    # Authorization headers: keep the header name, hide the credential.
    (
        re.compile(
            r"(?i)\b(authorization\s*[:=]\s*)(?:(?:bearer|basic|token)\s+)?[^\s\"'&;]+"
        ),
        r"\1[REDACTED]",
    ),
    # Standalone Bearer credentials.
    (
        re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"),
        r"\1[REDACTED]",
    ),
    # CLI flags: --token VALUE / --token=VALUE / --api-key VALUE.
    (
        re.compile(
            r"(?i)(--?(?:api[_-]?key|access[_-]?token|auth[_-]?token|token|secret|"
            r"password|passwd|pwd)(?:=|\s+))(\"[^\"]*\"|'[^']*'|[^\s\"'&;]+)"
        ),
        r"\1[REDACTED]",
    ),
    # KEY=value / key: value forms (covers x-api-key headers and env vars).
    (
        re.compile(
            r"(?i)(?<![A-Za-z0-9])((?:x-)?api[_-]?key|access[_-]?token|"
            r"auth[_-]?token|token|secret|password|passwd|pwd)"
            r"(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s\"'&;]+)"
        ),
        r"\1\2[REDACTED]",
    ),
)

_INPUT_FIELDS: dict[str, str] = {
    WEBSEARCH_TOOL: "query",
    WEBFETCH_TOOL: "url",
    BASH_TOOL: "command",
}


def _redact_secrets(text: str) -> str:
    redacted = text
    for pattern, replacement in _SECRET_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def _json_text(value: Any) -> str:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
    except (TypeError, ValueError):
        return str(value)


def _input_summary(call: ToolCall, limit: int) -> str:
    field_name = _INPUT_FIELDS.get(call.name)
    raw: Any = None
    if field_name is not None:
        raw = call.input.get(field_name)
    if isinstance(raw, str):
        text = raw
    elif raw is not None:
        text = _json_text(raw)
    else:
        text = _json_text(dict(call.input) if isinstance(call.input, Mapping) else call.input)
    # Redact before truncating so a secret cut in half cannot slip through.
    return _redact_secrets(text)[:limit]


def summarize_tool_call(call: ToolCall, *, max_input_chars: int = 500) -> dict[str, Any]:
    """Return the compact audit summary for one tool call.

    Keys (exactly these; the caller adds ``phase`` etc.):

    * ``tool``: tool name;
    * ``input_summary``: WebSearch ``query`` / WebFetch ``url`` / Bash
      ``command`` (or JSON of the whole input for other tools), secrets
      redacted, truncated to ``max_input_chars`` characters;
    * ``result_status``: ``error`` if ``is_error``, else ``missing`` when no
      result text was paired, else ``ok``;
    * ``result_chars``: length of the result text (0 when missing);
    * ``result_sha256``: hex SHA-256 of the UTF-8 result text, or ``None`` when
      missing;
    * ``permission_decision``: normalized decision string or ``None``.

    The full result text is never included; only its length and hash are.
    """
    if isinstance(max_input_chars, bool) or not isinstance(max_input_chars, int):
        raise TypeError("max_input_chars 必须是整数")
    if max_input_chars < 0:
        raise ValueError("max_input_chars 不能为负数")

    result_text = call.result_text
    if call.is_error:
        result_status = "error"
    elif result_text is None:
        result_status = "missing"
    else:
        result_status = "ok"

    result_sha256: str | None = None
    if result_text is not None:
        result_sha256 = hashlib.sha256(result_text.encode("utf-8")).hexdigest()

    return {
        "tool": call.name,
        "input_summary": _input_summary(call, max_input_chars),
        "result_status": result_status,
        "result_chars": len(result_text) if result_text is not None else 0,
        "result_sha256": result_sha256,
        "permission_decision": call.permission_decision,
    }
