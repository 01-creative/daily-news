"""Tests for ``briefing.claude``.

The stream fixtures use the real Claude Code stream-json event shapes
(``system``/init, ``assistant`` message content with ``tool_use``, ``user``
message content with ``tool_result`` + ``tool_result_meta``, and ``result``)
but are constructed inline so the tests never depend on local capture files.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest

from briefing.claude import (
    AgentSession,
    ToolCall,
    evidence_urls,
    extract_json_object,
    parse_stream_json,
    summarize_tool_call,
)

# ---------------------------------------------------------------------------
# Event builders (shapes copied from real `--output-format stream-json` runs)
# ---------------------------------------------------------------------------


def _jsonl(*lines: Any) -> str:
    """Join dict events / raw lines into JSONL text."""
    return "\n".join(
        line if isinstance(line, str) else json.dumps(line, ensure_ascii=False)
        for line in lines
    ) + "\n"


def _init(**overrides: Any) -> dict[str, Any]:
    event: dict[str, Any] = {
        "type": "system",
        "subtype": "init",
        "cwd": "/work",
        "session_id": "sess-1",
        "tools": ["Bash", "WebFetch", "WebSearch"],
        "mcp_servers": [],
        "model": "deepseek-v4-flash",
        "permissionMode": "bypassPermissions",
        "claude_code_version": "2.1.358",
        "output_style": "stream",
    }
    event.update(overrides)
    return event


def _assistant(
    content: Any,
    *,
    model: str = "deepseek-v4-flash",
    session_id: str = "sess-1",
) -> dict[str, Any]:
    return {
        "type": "assistant",
        "message": {
            "id": "msg_x",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": content,
        },
        "parent_tool_use_id": None,
        "session_id": session_id,
        "uuid": "assistant-uuid",
    }


def _user(
    content: Any,
    *,
    meta: list[dict[str, Any]] | None = None,
    tool_use_result: Any = None,
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "type": "user",
        "message": {"role": "user", "content": content},
        "parent_tool_use_id": None,
        "session_id": "sess-1",
        "uuid": "user-uuid",
    }
    if meta is not None:
        event["tool_result_meta"] = meta
    if tool_use_result is not None:
        event["tool_use_result"] = tool_use_result
    return event


def _meta(tool_id: str, decision: str = "accept") -> list[dict[str, Any]]:
    return [
        {
            "id": tool_id,
            "permission_decision": {
                "decision": decision,
                "source": "config",
                "reason_type": "mode",
            },
        }
    ]


def _result(
    result_text: Any,
    *,
    is_error: bool = False,
    subtype: str = "success",
    usage: dict[str, Any] | None = None,
    num_turns: int | None = 2,
    duration_ms: int | None = 475,
    **overrides: Any,
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "type": "result",
        "subtype": subtype,
        "is_error": is_error,
        "result": result_text,
        "session_id": "sess-1",
        "usage": (
            usage
            if usage is not None
            else {
                "input_tokens": 250,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
                "output_tokens": 25,
            }
        ),
        "num_turns": num_turns,
        "duration_ms": duration_ms,
    }
    event.update(overrides)
    return event


def _tool_use(tool_id: str, name: str, tool_input: dict[str, Any]) -> dict[str, Any]:
    return {"type": "tool_use", "id": tool_id, "name": name, "input": tool_input}


def _tool_result(
    tool_id: str,
    content: Any,
    *,
    is_error: bool = False,
) -> dict[str, Any]:
    block: dict[str, Any] = {"type": "tool_result", "tool_use_id": tool_id}
    block["content"] = content
    if is_error:
        block["is_error"] = True
    return block


# ---------------------------------------------------------------------------
# parse_stream_json
# ---------------------------------------------------------------------------


def test_parse_stream_json_pairs_tools_and_reads_result_metadata() -> None:
    report = {
        "vulnerabilities": {"items": [], "empty_note": "无达到门槛的漏洞"},
        "papers": {"items": [], "empty_note": "无论文"},
        "incidents": {"items": [], "empty_note": "无事件"},
    }
    result_text = json.dumps(report, ensure_ascii=False)
    events = [
        _init(),
        _assistant(
            [
                {"type": "text", "text": "先抓取官方公告"},
                _tool_use(
                    "toolu_bash_1",
                    "Bash",
                    {"command": "curl -sL https://example.com/advisory", "description": "fetch"},
                ),
            ]
        ),
        _user(
            [
                _tool_result(
                    "toolu_bash_1",
                    "HTTP 200\nhttps://example.com/advisory",
                )
            ],
            meta=_meta("toolu_bash_1"),
        ),
        _assistant(
            [
                _tool_use(
                    "toolu_web_1",
                    "WebSearch",
                    {"query": "CVE-2026-1234 advisory"},
                )
            ]
        ),
        _user(
            [
                _tool_result(
                    "toolu_web_1",
                    [
                        {"type": "text", "text": "Links:"},
                        {"type": "text", "text": "https://nvd.nist.gov/vuln/detail/CVE-2026-1234"},
                    ],
                )
            ],
            meta=_meta("toolu_web_1"),
        ),
        _assistant([{"type": "text", "text": "完成"}]),
        _result(
            result_text,
            usage={
                "input_tokens": 250,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
                "output_tokens": 25,
            },
            num_turns=3,
            duration_ms=1234,
        ),
    ]

    session = parse_stream_json(_jsonl(*events))

    assert isinstance(session, AgentSession)
    assert session.events == events
    assert session.parse_errors == 0
    assert session.session_id == "sess-1"
    assert session.model == "deepseek-v4-flash"
    assert session.cli_version == "2.1.358"
    assert session.init_tools == ("Bash", "WebFetch", "WebSearch")
    assert session.permission_mode == "bypassPermissions"

    assert session.has_result is True
    assert session.is_error is False
    assert session.result_subtype == "success"
    assert session.result_text == result_text
    assert session.structured_output == report
    assert session.usage == {
        "input_tokens": 250,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
        "output_tokens": 25,
    }
    assert session.num_turns == 3
    assert session.duration_ms == 1234

    assert [call.name for call in session.tool_calls] == ["Bash", "WebSearch"]
    bash_call, search_call = session.tool_calls
    assert bash_call.input == {
        "command": "curl -sL https://example.com/advisory",
        "description": "fetch",
    }
    assert bash_call.result_text == "HTTP 200\nhttps://example.com/advisory"
    assert bash_call.is_error is False
    assert bash_call.permission_decision == "accept"
    assert search_call.input == {"query": "CVE-2026-1234 advisory"}
    assert search_call.result_text == (
        "Links:\nhttps://nvd.nist.gov/vuln/detail/CVE-2026-1234"
    )
    assert search_call.is_error is False
    assert search_call.permission_decision == "accept"


def test_parse_stream_json_takes_the_last_result_event() -> None:
    first = _result(
        "API Error: temporary",
        is_error=True,
        subtype="error_during_execution",
        usage={"input_tokens": 1},
        num_turns=1,
        duration_ms=10,
    )
    final = _result(
        json.dumps({"version": 2}),
        usage={"input_tokens": 9, "output_tokens": 3},
        num_turns=4,
        duration_ms=99,
    )
    session = parse_stream_json(_jsonl(first, final))

    assert session.has_result is True
    assert session.is_error is False
    assert session.result_text == '{"version": 2}'
    assert session.structured_output == {"version": 2}
    assert session.usage == {"input_tokens": 9, "output_tokens": 3}
    assert session.num_turns == 4
    assert session.duration_ms == 99
    assert session.result_subtype == "success"


def test_parse_stream_json_error_result_is_returned_without_raising() -> None:
    error_payload = json.dumps({"error": {"type": "rate_limit_error"}})
    events = [
        _init(),
        _assistant([_tool_use("toolu_1", "Bash", {"command": "echo hi"})]),
        _user([_tool_result("toolu_1", "hi")], meta=_meta("toolu_1")),
        _result(
            error_payload,
            is_error=True,
            subtype="error_during_execution",
            usage={"input_tokens": 100, "output_tokens": 0},
            num_turns=1,
            duration_ms=50,
        ),
    ]

    session = parse_stream_json(_jsonl(*events))

    assert session.has_result is True
    assert session.is_error is True
    assert session.result_text == error_payload  # kept for diagnostics/audit
    assert session.structured_output is None  # error result is never "usable"
    assert session.result_subtype == "error_during_execution"
    assert session.usage == {"input_tokens": 100, "output_tokens": 0}
    assert session.num_turns == 1
    assert session.duration_ms == 50
    # Tool parsing still works when the run ended with an error.
    assert len(session.tool_calls) == 1
    assert session.tool_calls[0].result_text == "hi"


def test_parse_stream_json_without_result_event_is_not_an_error_result() -> None:
    events = [
        _init(),
        _assistant([_tool_use("toolu_1", "Bash", {"command": "echo hi"})]),
        _assistant([{"type": "text", "text": "还没输出最终结果"}]),
    ]
    session = parse_stream_json(_jsonl(*events))

    assert session.has_result is False
    assert session.is_error is False
    assert session.result_text is None
    assert session.structured_output is None
    assert session.result_subtype is None
    assert session.usage is None
    assert session.num_turns is None
    assert session.duration_ms is None
    assert len(session.tool_calls) == 1
    assert session.tool_calls[0].result_text is None
    assert session.parse_errors == 0


def test_parse_stream_json_tolerates_bad_lines_and_falls_back_metadata() -> None:
    good_assistant = _assistant(
        [{"type": "text", "text": "ok"}], model="fallback-model", session_id="sess-fallback"
    )
    good_result = _result("done")
    text = _jsonl(
        "\ufeff" + json.dumps(good_assistant, ensure_ascii=False),  # BOM on first line
        "",
        "   ",
        "Claude Code v2.1.358 starting...",  # non-JSON log line
        "[1, 2, 3]",  # JSON but not an event object
        '{"type": "assistant", "message": {"content": [',  # truncated line
        good_result,
    )

    session = parse_stream_json(text)

    assert session.parse_errors == 3
    assert session.events == [good_assistant, good_result]
    # No init event: metadata falls back to session_id/model seen on events.
    assert session.session_id == "sess-fallback"
    assert session.model == "fallback-model"
    assert session.cli_version is None
    assert session.init_tools == ()
    assert session.permission_mode is None
    assert session.result_text == "done"
    assert session.structured_output is None  # "done" is not JSON


def test_parse_stream_json_empty_and_whitespace_input() -> None:
    for text in ("", "   \n\n  "):
        session = parse_stream_json(text)
        assert session.events == []
        assert session.parse_errors == 0
        assert session.has_result is False
        assert session.result_text is None
        assert session.tool_calls == []
        assert session.session_id is None
        assert session.model is None


def test_parse_stream_json_result_only_falls_back_to_result_session_id() -> None:
    session = parse_stream_json(_jsonl(_result("done")))

    assert session.session_id == "sess-1"
    assert session.model is None
    assert session.init_tools == ()
    assert session.has_result is True
    assert session.result_text == "done"


def test_parse_stream_json_result_content_shapes_and_pairing() -> None:
    events = [
        _init(),
        _assistant(
            [
                _tool_use("t1", "Bash", {"command": "one"}),
                _tool_use("t2", "WebFetch", {"url": "https://example.com/a"}),
                _tool_use("t3", "Bash", {"command": "three"}),
                _tool_use("t4", "WebSearch", {"query": "four"}),
                _tool_use("t5", "Bash", {"command": "five"}),
            ]
        ),
        _user(
            "普通用户文本消息（不是工具结果）",
        ),
        _user(
            [
                _tool_result(
                    "t1",
                    [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}],
                ),
                _tool_result(
                    "t2",
                    {
                        "type": "tool_result",
                        "content": [
                            {"type": "text", "text": "nested"},
                            {"type": "image", "source": {"data": "..."}},
                        ],
                    },
                ),
                _tool_result("t3", []),
                _tool_result("t5", "permission denied", is_error=True),
            ],
            meta=[
                {"id": "t1", "permission_decision": {"decision": "accept", "source": "config"}},
                {"id": "t2", "permission_decision": "reject"},
                {"id": "t5", "permission_decision": {"decision": "reject"}},
            ],
        ),
    ]

    session = parse_stream_json(_jsonl(*events))
    calls: dict[Any, ToolCall] = {}
    for call in session.tool_calls:
        key = call.input.get("command") or call.input.get("url") or call.input.get("query")
        calls[key] = call

    assert [call.name for call in session.tool_calls] == [
        "Bash",
        "WebFetch",
        "Bash",
        "WebSearch",
        "Bash",
    ]
    assert calls["one"].result_text == "a\nb"
    assert calls["one"].permission_decision == "accept"
    assert calls["one"].is_error is False
    assert calls["https://example.com/a"].result_text == "nested"
    assert calls["https://example.com/a"].permission_decision == "reject"
    assert calls["three"].result_text == ""  # empty block list = present, no text
    assert calls["three"].permission_decision is None
    assert calls["four"].result_text is None  # no tool_result arrived
    assert calls["four"].is_error is False
    assert calls["five"].result_text == "permission denied"
    assert calls["five"].is_error is True
    assert calls["five"].permission_decision == "reject"


def test_parse_stream_json_ignores_orphan_results_and_duplicate_ids() -> None:
    events = [
        _init(),
        _assistant([_tool_use("t1", "Bash", {"command": "echo one"})]),
        _user(
            [
                _tool_result("t1", "first"),
                _tool_result("t1", "second"),  # later result for the same id wins
                _tool_result("t_orphan", "orphan body"),
            ],
            meta=_meta("t_orphan", "accept"),
        ),
    ]

    session = parse_stream_json(_jsonl(*events))

    assert len(session.tool_calls) == 1
    call = session.tool_calls[0]
    assert call.name == "Bash"
    assert call.result_text == "second"
    # The orphan's permission decision must not attach to t1.
    assert call.permission_decision is None


def test_parse_stream_json_structured_output_handles_fences_prose_and_raw_field() -> None:
    payload = {"vulnerabilities": {"items": [], "empty_note": "无"}}

    fenced = _jsonl(
        _init(),
        _result(f"最终结果：\n```json\n{json.dumps(payload, ensure_ascii=False)}\n```\n完成。"),
    )
    assert parse_stream_json(fenced).structured_output == payload

    prose = _jsonl(_init(), _result(f"说明文字 {json.dumps(payload, ensure_ascii=False)} 完"))
    assert parse_stream_json(prose).structured_output == payload

    invalid = _jsonl(_init(), _result("这不是 JSON，只是普通文本"))
    assert parse_stream_json(invalid).structured_output is None

    raw_field = _jsonl(
        _init(),
        _result(
            '{"from_result_text": true}',
            structured_output={"from_result_field": True, "nested": {"x": 1}},
        ),
    )
    assert parse_stream_json(raw_field).structured_output == {
        "from_result_field": True,
        "nested": {"x": 1},
    }


def test_parse_stream_json_rejects_non_string_input() -> None:
    with pytest.raises(TypeError, match="字符串"):
        parse_stream_json(b'{"type": "result"}')  # type: ignore[arg-type]


def test_parse_stream_json_preserves_unicode_line_separators_in_result_json() -> None:
    report = {
        "summary": "第一行\u2028第二行\u2029第三行",
        "vulnerabilities": {"items": [], "empty_note": "今日无新增"},
        "papers": {"items": [], "empty_note": "无论文"},
        "news_ctf": {"items": [], "empty_note": "无资讯"},
    }
    result_text = json.dumps(report, ensure_ascii=False)
    # Node's JSON.stringify emits U+2028/U+2029 raw inside JSON strings; they
    # must not be treated as JSONL line boundaries.
    assert "\u2028" in result_text and "\u2029" in result_text

    events = [_init(), _result(result_text)]
    for text in (_jsonl(*events), _jsonl(*events).replace("\n", "\r\n")):
        session = parse_stream_json(text)

        assert session.parse_errors == 0
        assert len(session.events) == 2
        assert session.has_result is True
        assert session.is_error is False
        assert session.result_text == result_text
        assert session.structured_output == report


def test_parse_stream_json_preserves_unicode_line_separators_in_tool_results() -> None:
    tool_output = "heading\u2028row-1\u2029row-2"
    events = [
        _init(),
        _assistant(
            [
                {"type": "text", "text": "分析\u2028继续"},
                _tool_use("t1", "Bash", {"command": "cat /tmp/out"}),
            ]
        ),
        _user([_tool_result("t1", tool_output)], meta=_meta("t1")),
        _result("done"),
    ]

    session = parse_stream_json(_jsonl(*events))

    assert session.parse_errors == 0
    assert session.events == events
    assert len(session.tool_calls) == 1
    call = session.tool_calls[0]
    assert call.name == "Bash"
    assert call.result_text == tool_output
    assert call.is_error is False
    assert call.permission_decision == "accept"
    assert session.result_text == "done"


# ---------------------------------------------------------------------------
# extract_json_object
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"a": 1, "b": {"c": [1, 2]}}', {"a": 1, "b": {"c": [1, 2]}}),
        ('```json\n{"a": 1, "b": [true, null]}\n```', {"a": 1, "b": [True, None]}),
        ('```\n{"a": "plain fence"}\n```', {"a": "plain fence"}),
        (
            '说明文字：{这里不是 JSON}。\n结果如下：\n{"report": "ok", "n": 2}\n以上。',
            {"report": "ok", "n": 2},
        ),
        (
            '前言 [注] {"a": 1} 后缀 {x}',  # stray/invalid braces around a valid object
            {"a": 1},
        ),
        (
            '{oops: {"a": 1, "b": [2, 3]}}',  # invalid outer object, valid inner object
            {"a": 1, "b": [2, 3]},
        ),
        (
            '{"text": "含 } 与 { 的字符串", "quote": "say \\"hi\\""}',
            {"text": "含 } 与 { 的字符串", "quote": 'say "hi"'},
        ),
        ('{"a": 1} {"b": 2}', {"b": 2}),  # equal size -> later candidate
        ('{"small": 1}\n{"large": "' + "x" * 80 + '"}', {"large": "x" * 80}),
        ('{"large": "' + "x" * 80 + '"}\n{"small": 1}', {"large": "x" * 80}),
        ('[1, 2] {"report": true}', {"report": True}),
        ('{"a": 1} }', {"a": 1}),
    ],
)
def test_extract_json_object_accepts_common_shapes(text: str, expected: dict[str, Any]) -> None:
    assert extract_json_object(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   \n  ",
        "没有任何 JSON 的正文 {不是 JSON}",
        "[1, 2, 3]",
        '[{"a": 1}, {"b": 2}]',
        '```json\n[{"a": 1}]\n```',
        "42",
        '"just a string"',
        "null",
        "true",
        '{"a": 1,}',
        '{"a": 1',
        "{a: 1}",
        '{"a": [1, 2}',
        '```json\n{"a": 1,}\n```',
    ],
)
def test_extract_json_object_rejects_non_objects_and_invalid_json(text: str) -> None:
    assert extract_json_object(text) is None


def test_extract_json_object_prefers_final_large_report_over_small_example() -> None:
    final = {"vulnerabilities": {"items": [], "empty_note": "本期无"}, "summary": "今日无大事"}
    text = (
        '示例：{"note": "tiny"}\n'
        "```json\n"
        + json.dumps(final, ensure_ascii=False)
        + "\n```\n"
        '结尾提醒 {"thanks": true}'
    )
    assert extract_json_object(text) == final


def test_extract_json_object_handles_nested_braces_in_arrays_and_strings() -> None:
    text = '前缀 {"items": [{"title": "a } b"}, {"title": "c {"}], "s": "{"} 后缀'
    assert extract_json_object(text) == {
        "items": [{"title": "a } b"}, {"title": "c {"}],
        "s": "{",
    }


# ---------------------------------------------------------------------------
# evidence_urls
# ---------------------------------------------------------------------------


def test_evidence_urls_collects_only_from_successful_tool_runs() -> None:
    events = [
        _init(),
        _assistant(
            [
                _tool_use(
                    "f1",
                    "WebFetch",
                    {"url": "https://fetch.example/page", "prompt": "summarize"},
                )
            ]
        ),
        _user(
            [
                _tool_result(
                    "f1",
                    "page body with a link https://inside-body.example/x",
                )
            ],
            meta=_meta("f1"),
        ),
        _assistant(
            [
                _tool_use(
                    "s1",
                    "WebSearch",
                    {"query": "site:https://query.example/q test"},
                )
            ]
        ),
        _user(
            [
                _tool_result(
                    "s1",
                    'Web search results for query: "site:https://query.example/q test"\n\n'
                    "Links:\n"
                    "- https://result1.example/a\n"
                    "- [Title](https://result2.example/b).\n"
                    "- http://result3.example/c?x=1&y=2, done",
                )
            ],
            meta=_meta("s1"),
            tool_use_result={
                "query": "site:https://query.example/q test",
                "results": ["https://result1.example/a"],
            },
        ),
        _assistant(
            [
                _tool_use(
                    "b1",
                    "Bash",
                    {"command": 'curl -sL "https://cmd.example/data" -o /tmp/d'},
                )
            ]
        ),
        _user(
            [_tool_result("b1", 'downloaded {"url": "https://out.example/item"}')],
            meta=_meta("b1"),
        ),
        _result("done"),
    ]

    found = evidence_urls(parse_stream_json(_jsonl(*events)))

    assert found == {
        "https://fetch.example/page",
        "https://result1.example/a",
        "https://result2.example/b",
        "http://result3.example/c?x=1&y=2",
        "https://cmd.example/data",
        "https://out.example/item",
    }
    # The query URL, the echoed query line and links inside a fetched page are
    # not evidence of a source being opened/returned.
    assert "https://query.example/q" not in found
    assert "site:https://query.example/q" not in found
    assert "https://inside-body.example/x" not in found


def test_evidence_urls_ignores_failed_missing_and_unrelated_tools() -> None:
    session = AgentSession(
        tool_calls=[
            # Failed WebFetch: neither its input URL nor result text counts.
            ToolCall(
                "WebFetch",
                {"url": "https://failed-fetch.example/"},
                result_text="error https://failed-body.example/",
                is_error=True,
            ),
            # Missing result is not a successful tool run.
            ToolCall("WebFetch", {"url": "https://missing-fetch.example/"}),
            # Only http(s) sources are evidence.
            ToolCall("WebFetch", {"url": "ftp://not-http.example/x"}, result_text="ok"),
            # WebSearch query URLs are never scanned; failed/missing runs ignored.
            ToolCall(
                "WebSearch",
                {"query": "https://query-only.example/x"},
                result_text="no links here",
            ),
            ToolCall(
                "WebSearch",
                {"query": "q"},
                result_text="https://failed-search.example/x",
                is_error=True,
            ),
            ToolCall("WebSearch", {"query": "q"}),
            # Failed Bash: command and result URLs are both ignored.
            ToolCall(
                "Bash",
                {"command": "curl https://failed-cmd.example/x"},
                result_text="https://failed-bash-result.example/y",
                is_error=True,
            ),
            ToolCall("Bash", {"command": "echo https://missing-cmd.example/x"}),
            # Other tools are not evidence sources.
            ToolCall("Read", {"file_path": "/tmp/x"}, result_text="https://other-tool.example/x"),
            # Successful WebFetch with an empty body still opened the input URL.
            ToolCall("WebFetch", {"url": "https://ok.example/"}, result_text=""),
        ]
    )

    assert evidence_urls(session) == {"https://ok.example/"}


def test_evidence_urls_trims_prose_punctuation_and_preserves_raw_spelling() -> None:
    session = AgentSession(
        tool_calls=[
            ToolCall(
                "WebSearch",
                {"query": "q"},
                result_text=(
                    "Links: (https://en.wikipedia.org/wiki/Foo_(bar)), "
                    "https://Example.com/Path/#frag; also https://example.com/a. "
                    "Dup: https://example.com/a and https://example.com/a."
                ),
            ),
            ToolCall(
                "WebFetch",
                {"url": "https://Case.Example/path/?q=1#frag"},
                result_text="<html>body link https://body-link.example/x</html>",
            ),
            ToolCall(
                "Bash",
                {
                    "command": (
                        'curl "https://api.example/x?a=1&b=2" '
                        "&& echo https://second.example/y"
                    )
                },
                result_text="output: https://third.example/z.",
            ),
        ]
    )

    assert evidence_urls(session) == {
        "https://en.wikipedia.org/wiki/Foo_(bar)",
        "https://Example.com/Path/#frag",
        "https://example.com/a",
        "https://Case.Example/path/?q=1#frag",
        "https://api.example/x?a=1&b=2",
        "https://second.example/y",
        "https://third.example/z",
    }


def test_evidence_urls_tolerates_missing_or_non_string_tool_inputs() -> None:
    session = AgentSession(
        tool_calls=[
            ToolCall("Bash", {}, result_text="https://res.example/only"),
            ToolCall("Bash", {"command": 123}, result_text=""),
            ToolCall("WebSearch", {"query": None}, result_text="see https://search.example/x"),
            ToolCall("WebFetch", {"url": "  https://spaced.example/x  "}, result_text="ok"),
            ToolCall("WebFetch", {"url": 42}, result_text="https://body-bad.example/x"),
        ]
    )

    assert evidence_urls(session) == {
        "https://res.example/only",
        "https://search.example/x",
        "https://spaced.example/x",
    }


# ---------------------------------------------------------------------------
# summarize_tool_call
# ---------------------------------------------------------------------------


def test_summarize_tool_call_ok_includes_hash_but_not_full_result() -> None:
    result_text = "完整工具输出全文-FULL-RESULT-SENTINEL-0123456789"
    call = ToolCall(
        "Bash",
        {"command": "curl -s https://example.com/a"},
        result_text=result_text,
        permission_decision="accept",
    )

    summary = summarize_tool_call(call)

    assert set(summary) == {
        "tool",
        "input_summary",
        "result_status",
        "result_chars",
        "result_sha256",
        "permission_decision",
    }
    assert summary["tool"] == "Bash"
    assert summary["input_summary"] == "curl -s https://example.com/a"
    assert summary["result_status"] == "ok"
    assert summary["result_chars"] == len(result_text)
    assert summary["result_sha256"] == hashlib.sha256(result_text.encode("utf-8")).hexdigest()
    assert summary["permission_decision"] == "accept"
    assert "FULL-RESULT-SENTINEL" not in json.dumps(summary, ensure_ascii=False)


def test_summarize_tool_call_input_summary_per_tool_and_truncation() -> None:
    long_query = "query-" + "q" * 800
    search_summary = summarize_tool_call(
        ToolCall("WebSearch", {"query": long_query}, result_text="ok")
    )
    assert len(search_summary["input_summary"]) == 500
    assert search_summary["input_summary"] == long_query[:500]

    long_url = "https://example.com/" + "u" * 800
    fetch_summary = summarize_tool_call(
        ToolCall("WebFetch", {"url": long_url, "prompt": "ignored"}, result_text="ok")
    )
    assert fetch_summary["input_summary"] == long_url[:500]

    long_command = "curl " + "c" * 800
    bash_summary = summarize_tool_call(
        ToolCall("Bash", {"command": long_command, "timeout": 30}, result_text="ok"),
        max_input_chars=16,
    )
    assert bash_summary["input_summary"] == long_command[:16]

    other_input = {"path": "/etc/hosts", "limit": 3}
    other_summary = summarize_tool_call(
        ToolCall("Read", other_input, result_text="ok"),
        max_input_chars=500,
    )
    assert json.loads(other_summary["input_summary"]) == other_input

    # A known tool without its expected input field falls back to JSON input.
    fallback_summary = summarize_tool_call(
        ToolCall("WebSearch", {"something": "else"}, result_text="ok")
    )
    assert json.loads(fallback_summary["input_summary"]) == {"something": "else"}

    assert summarize_tool_call(
        ToolCall("Bash", {"command": "x"}, result_text="ok"), max_input_chars=0
    )["input_summary"] == ""
    with pytest.raises(ValueError, match="负数"):
        summarize_tool_call(ToolCall("Bash", {"command": "x"}), max_input_chars=-1)
    with pytest.raises(TypeError, match="整数"):
        summarize_tool_call(
            ToolCall("Bash", {"command": "x"}), max_input_chars=True  # type: ignore[arg-type]
        )


def test_summarize_tool_call_error_and_missing_statuses() -> None:
    error_call = ToolCall(
        "Bash",
        {"command": "curl https://example.com"},
        result_text="Exit code 7: connection refused",
        is_error=True,
        permission_decision="accept",
    )
    error_summary = summarize_tool_call(error_call)
    assert error_summary["result_status"] == "error"
    assert error_summary["result_chars"] == len("Exit code 7: connection refused")
    assert error_summary["result_sha256"] == hashlib.sha256(
        b"Exit code 7: connection refused"
    ).hexdigest()
    assert error_summary["permission_decision"] == "accept"
    assert "connection refused" not in json.dumps(error_summary, ensure_ascii=False)

    error_without_text = summarize_tool_call(
        ToolCall("WebFetch", {"url": "https://example.com"}, is_error=True)
    )
    assert error_without_text["result_status"] == "error"
    assert error_without_text["result_chars"] == 0
    assert error_without_text["result_sha256"] is None

    missing = summarize_tool_call(ToolCall("WebSearch", {"query": "q"}))
    assert missing["result_status"] == "missing"
    assert missing["result_chars"] == 0
    assert missing["result_sha256"] is None

    empty = summarize_tool_call(ToolCall("Bash", {"command": "true"}, result_text=""))
    assert empty["result_status"] == "ok"
    assert empty["result_chars"] == 0
    assert empty["result_sha256"] == hashlib.sha256(b"").hexdigest()


def test_summarize_tool_call_redacts_secrets_from_input_summary() -> None:
    github_token = "ghp_" + "A" * 24
    sk_token = "sk-" + "b" * 24
    bearer_secret = "bearer-secret-value-123"
    api_key_value = "api-key-secret-value"
    feishu_webhook = "https://open.feishu.cn/open-apis/bot/v2/hook/00000000-1111-2222-3333-444444444444"

    calls = [
        ToolCall(
            "Bash",
            {
                "command": (
                    f"curl -H 'Authorization: Bearer {bearer_secret}' "
                    f"'{feishu_webhook}' --token {sk_token} "
                    f"https://api.example/v1?api_key={api_key_value}"
                )
            },
            result_text=f"result leaks {github_token} but is hashed only",
        ),
        ToolCall(
            "WebSearch",
            {"query": f"leak {github_token} and {sk_token}"},
            result_text="ok",
        ),
        ToolCall(
            "WebFetch",
            {"url": "https://fetch.example/page?access_token=url-secret-value"},
            result_text="ok",
        ),
    ]

    for call in calls:
        summary = summarize_tool_call(call)
        rendered = json.dumps(summary, ensure_ascii=False)
        for secret in (
            github_token,
            sk_token,
            bearer_secret,
            api_key_value,
            feishu_webhook,
            "url-secret-value",
            "result leaks",
        ):
            assert secret not in rendered
        assert ("[REDACTED]" in rendered) or ("[REDACTED PRIVATE KEY]" in rendered)

    bash_summary = summarize_tool_call(calls[0])
    assert "Authorization: [REDACTED]" in bash_summary["input_summary"]
    assert "https://api.example/v1" in bash_summary["input_summary"]
    assert "hook/[REDACTED]" in bash_summary["input_summary"]

    private_key_command = (
        "cat <<'EOF' > /tmp/key\n"
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIEowIBAAKCAQEAfakefakefake\n"
        "-----END RSA PRIVATE KEY-----\n"
        "EOF"
    )
    key_summary = summarize_tool_call(
        ToolCall("Bash", {"command": private_key_command}, result_text="ok")
    )
    assert "BEGIN RSA PRIVATE KEY" not in key_summary["input_summary"]
    assert "MIIEowIBAAKCAQEAfakefakefake" not in key_summary["input_summary"]
    assert "[REDACTED PRIVATE KEY]" in key_summary["input_summary"]
