"""briefing.feishu 测试：字节级分片、webhook 重试与脱敏（fake session，不联网）。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

import pytest
import requests

import briefing.feishu as feishu
from briefing.feishu import FeishuError, send_feishu_text, split_feishu_text

# 运行时拼接，避免在仓库里留下形似真实 webhook 的连续字符串。
WEBHOOK_PATH = "https://open.feishu.cn/open-apis/bot/v2/hook/"
WEBHOOK_TOKEN = "fake-webhook-token-0123456789abcdef"
WEBHOOK_URL = WEBHOOK_PATH + WEBHOOK_TOKEN

_MARKER_RE = re.compile(r"^（接上条 (\d+)/(\d+)）\n")


def expected_body(text: str) -> bytes:
    """测试侧独立按协议序列化完整请求体，用来校验字节预算。"""
    payload = {"msg_type": "text", "content": {"text": text}}
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


@dataclass
class FakeResponse:
    status_code: int = 200
    payload: Any = None
    text: str = ""

    def json(self) -> Any:
        if self.payload is None:
            raise ValueError("response has no JSON body")
        return self.payload


@dataclass
class RecordedCall:
    url: str
    data: Any
    headers: dict[str, str]
    timeout: float | None


class FakeSession:
    def __init__(self, outcomes: list[Any] | None = None, *, default: Any = None) -> None:
        self.outcomes = list(outcomes or [])
        self.default = default
        self.calls: list[RecordedCall] = []

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append(
            RecordedCall(
                url=url,
                data=kwargs.get("data"),
                headers=dict(kwargs.get("headers", {})),
                timeout=kwargs.get("timeout"),
            )
        )
        if self.outcomes:
            outcome = self.outcomes.pop(0)
        elif self.default is not None:
            outcome = self.default
        else:
            raise AssertionError("测试未预设更多响应，但发送方又发了一次请求")
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def ok() -> FakeResponse:
    return FakeResponse(200, {"code": 0, "msg": "success"})


def no_sleep(delay: float) -> None:
    raise AssertionError(f"不应发生 sleep({delay})")


def sent_texts(session: FakeSession) -> list[str]:
    texts: list[str] = []
    for call in session.calls:
        assert isinstance(call.data, bytes), "请求体必须是预先序列化好的 UTF-8 字节"
        payload = json.loads(call.data.decode("utf-8"))
        assert payload == {"msg_type": "text", "content": {"text": payload["content"]["text"]}}
        texts.append(payload["content"]["text"])
    return texts


def assert_chunks(text: str, chunks: list[str], limit: int) -> None:
    """校验分片不变量：完整请求体 ≤ limit、顺序/内容还原、标记编号正确。"""
    assert chunks, "至少应有一个分片"
    total = len(chunks)
    pieces: list[str] = []
    for index, chunk in enumerate(chunks, start=1):
        assert chunk != "", "不应产生空分片"
        body = expected_body(chunk)
        assert len(body) <= limit, f"第 {index} 条请求体 {len(body)} 字节，超过 {limit}"
        match = _MARKER_RE.match(chunk)
        if index == 1:
            assert match is None, "第一条不应带续接标记"
            content = chunk
        else:
            assert match is not None, f"第 {index} 条缺少续接标记: {chunk[:20]!r}"
            assert (int(match.group(1)), int(match.group(2))) == (index, total)
            content = chunk[match.end() :]
        assert content != "", "去掉标记后内容不应为空"
        pieces.append(content)
    assert "".join(pieces) == text
    if total == 1:
        assert chunks == [text]


# ---------------------------------------------------------------------------
# split_feishu_text：预算、断点、标记
# ---------------------------------------------------------------------------


def test_short_text_stays_single_chunk_without_marker() -> None:
    text = "第一段\n\n第二段：https://example.com/a?b=1&c=2"
    chunks = split_feishu_text(text, max_body_bytes=1000)
    assert chunks == [text]
    assert "（接上条" not in chunks[0]


def test_empty_text_splits_to_no_chunks() -> None:
    assert split_feishu_text("") == []
    assert split_feishu_text("", max_body_bytes=5) == []


def test_budget_counts_full_json_request_body_not_just_text() -> None:
    text = "a" * 60
    full = len(expected_body(text))
    # 完整请求体刚好等于上限：单条送达，不加标记。
    assert split_feishu_text(text, max_body_bytes=full) == [text]
    # 少 1 字节就必须拆分；若把上限只当正文字节数会误判为单条。
    chunks = split_feishu_text(text, max_body_bytes=full - 1)
    assert len(chunks) >= 2
    assert_chunks(text, chunks, full - 1)


def test_json_escaped_quotes_count_toward_budget() -> None:
    # 每个双引号在 JSON 里占 2 字节；只看原文长度会超限约一倍。
    text = '"' * 70
    limit = 100
    chunks = split_feishu_text(text, max_body_bytes=limit)
    assert len(chunks) >= 2
    assert_chunks(text, chunks, limit)
    assert all(len(expected_body(chunk)) <= limit for chunk in chunks)


def test_multibyte_and_control_characters_count_toward_budget() -> None:
    # 汉字 3B、emoji 4B、\x01 转义 6B、引号/反斜杠/换行转义 2B。
    text = ("汉🙂\x01\"\\\n" * 30) + "尾"
    limit = 120
    chunks = split_feishu_text(text, max_body_bytes=limit)
    assert len(chunks) >= 2
    assert_chunks(text, chunks, limit)


def test_paragraph_break_is_preferred_when_it_fits() -> None:
    first = "A" * 200
    second = "B" * 100
    text = first + "\n\n" + second
    # 第一块预算 = 200 + 2 + 10 字节：足以容纳第一段和 10 个 B，但不应切进第一段。
    limit = len(expected_body(first + "\n\n" + "B" * 10))
    chunks = split_feishu_text(text, max_body_bytes=limit)
    assert chunks[0] == first + "\n\n"
    assert chunks[1] == "（接上条 2/2）\n" + second
    assert_chunks(text, chunks, limit)


def test_crlf_paragraph_break_is_preferred_and_content_preserved() -> None:
    first = "A" * 200
    second = "B" * 100
    text = first + "\r\n\r\n" + second
    limit = len(expected_body(first + "\r\n\r\n" + "B" * 10))
    chunks = split_feishu_text(text, max_body_bytes=limit)
    assert chunks[0] == first + "\r\n\r\n"
    assert chunks[1] == "（接上条 2/2）\n" + second
    assert_chunks(text, chunks, limit)


def test_newline_break_is_second_choice() -> None:
    first = "A" * 100
    second = "B" * 100
    text = first + "\n" + second
    limit = len(expected_body(first + "\n" + "B" * 20))
    chunks = split_feishu_text(text, max_body_bytes=limit)
    assert chunks[0] == first + "\n"
    assert chunks[1] == "（接上条 2/2）\n" + second
    assert_chunks(text, chunks, limit)


def test_hard_cut_when_no_break_available_and_marker_counts_in_budget() -> None:
    text = "x" * 300
    limit = len(expected_body("")) + 100
    chunks = split_feishu_text(text, max_body_bytes=limit)
    # 第一条无标记，正好填满 100 字节正文预算；后续条必须把 21 字节标记算进去，
    # 否则请求体会超过 limit。
    assert chunks[0] == "x" * 100
    assert len(chunks) == 4
    assert chunks[1] == "（接上条 2/4）\n" + "x" * 79
    assert_chunks(text, chunks, limit)


@pytest.mark.parametrize("limit", [120, 160, 200, 300])
def test_mixed_text_split_invariants_across_limits(limit: int) -> None:
    text = (
        "## 本周要点\n\n"
        + "第一段：" + "内容与 English words 混排。\n\n" * 12
        + "第二段：\"quoted\" and \\backslash\\ and emoji 🙂。\n"
        + "长行" * 80
    )
    chunks = split_feishu_text(text, max_body_bytes=limit)
    assert len(chunks) >= 2
    assert_chunks(text, chunks, limit)


def test_many_chunks_two_digit_markers_and_convergence() -> None:
    text = "x" * 2000
    limit = 160
    chunks = split_feishu_text(text, max_body_bytes=limit)
    assert len(chunks) >= 10, "构造的文本应产生两位数条数，以覆盖分母位数变化"
    assert_chunks(text, chunks, limit)
    assert chunks[0] == "x" * (limit - len(expected_body("")))
    # 续接标记的 N 必须等于最终条数（而非迭代过程中的临时假设）。
    for chunk in chunks[1:]:
        match = _MARKER_RE.match(chunk)
        assert match is not None
        assert int(match.group(2)) == len(chunks)


def test_default_limit_stays_under_feishu_20kb() -> None:
    text = "测试段落，中文与 emoji 🙂。\n\n" * 2000  # 约 38KB
    chunks = split_feishu_text(text)
    assert len(chunks) >= 2
    assert_chunks(text, chunks, 18_000)
    # 默认 18000 字节，低于 20KB 的官方上限。
    assert all(len(expected_body(chunk)) <= 18_000 < 20 * 1024 for chunk in chunks)


def test_too_small_budget_raises_value_error() -> None:
    with pytest.raises(ValueError, match="max_body_bytes"):
        split_feishu_text("abc", max_body_bytes=10)
    # 第一条能放下 5 字节正文，但第二条放不下续接标记 + 1 个字符。
    tiny = len(expected_body("")) + 5
    with pytest.raises(ValueError, match="max_body_bytes"):
        split_feishu_text("abcdefghij", max_body_bytes=tiny)


@pytest.mark.parametrize("bad_limit", ["100", True, 0, -1])
def test_invalid_max_body_bytes_rejected(bad_limit: Any) -> None:
    expected = TypeError if bad_limit in ("100", True) else ValueError
    with pytest.raises(expected):
        split_feishu_text("hello", max_body_bytes=bad_limit)


def test_non_string_text_rejected() -> None:
    with pytest.raises(TypeError):
        split_feishu_text(123)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# send_feishu_text：协议、顺序、重试、失败脱敏
# ---------------------------------------------------------------------------


def test_send_single_chunk_posts_exact_body_and_returns_one() -> None:
    session = FakeSession(default=ok())
    text = "hello 世界 \"quoted\""

    count = send_feishu_text(
        WEBHOOK_URL, text, session=session, sleep=no_sleep, timeout=9.5
    )

    assert count == 1
    assert len(session.calls) == 1
    call = session.calls[0]
    assert call.url == WEBHOOK_URL
    assert call.data == expected_body(text)
    assert call.timeout == 9.5
    assert call.headers.get("Content-Type") == "application/json; charset=utf-8"
    assert sent_texts(session) == [text]


def test_send_uses_and_closes_own_session_when_not_injected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[Any] = []

    class ContextSession(FakeSession):
        def __init__(self) -> None:
            super().__init__(default=ok())
            self.closed = False

        def __enter__(self) -> ContextSession:
            return self

        def __exit__(self, *args: object) -> bool:
            self.closed = True
            return False

    def factory() -> ContextSession:
        instance = ContextSession()
        created.append(instance)
        return instance

    monkeypatch.setattr(feishu.requests, "Session", factory)

    assert send_feishu_text(WEBHOOK_URL, "hi", sleep=no_sleep) == 1
    assert len(created) == 1
    assert created[0].closed is True
    assert sent_texts(created[0]) == ["hi"]


def test_send_splits_long_text_in_order_and_returns_count() -> None:
    limit = 300
    text = "第一段内容。" * 40 + "\n\n" + "第二段内容。" * 60
    expected = split_feishu_text(text, max_body_bytes=limit)
    assert len(expected) >= 2
    session = FakeSession(default=ok())

    count = send_feishu_text(
        WEBHOOK_URL, text, max_body_bytes=limit, session=session, sleep=no_sleep
    )

    assert count == len(expected)
    assert sent_texts(session) == expected
    assert [call.data for call in session.calls] == [expected_body(c) for c in expected]
    assert all(len(call.data) <= limit for call in session.calls)


def test_send_accepts_legacy_status_code_zero() -> None:
    session = FakeSession(
        [FakeResponse(200, {"StatusCode": 0, "StatusMessage": "success"})],
        default=FakeResponse(200, {"code": 0}),
    )
    assert send_feishu_text(WEBHOOK_URL, "hi", session=session, sleep=no_sleep) == 1
    assert len(session.calls) == 1


def test_send_retries_network_and_5xx_with_exponential_backoff() -> None:
    session = FakeSession(
        [
            requests.ConnectionError(f"dial failed {WEBHOOK_URL}"),
            FakeResponse(500, {"message": "server error"}),
            ok(),
        ]
    )
    sleeps: list[float] = []

    count = send_feishu_text(
        WEBHOOK_URL, "retry me", attempts=3, session=session, sleep=sleeps.append
    )

    assert count == 1
    assert len(session.calls) == 3
    assert sleeps == [1.0, 2.0]


def test_send_retries_generic_transport_exception_as_network_error() -> None:
    session = FakeSession([RuntimeError(f"transport broke {WEBHOOK_URL}"), ok()])
    sleeps: list[float] = []

    count = send_feishu_text(
        WEBHOOK_URL, "hi", attempts=2, session=session, sleep=sleeps.append
    )

    assert count == 1
    assert len(session.calls) == 2
    assert sleeps == [1.0]


def test_send_retries_business_error_and_invalid_json() -> None:
    session = FakeSession(
        [
            FakeResponse(200, {"code": 19001, "msg": "busy"}),
            FakeResponse(200, None),  # 响应不是合法 JSON
            FakeResponse(200, ["not", "object"]),  # 响应 JSON 不是对象
            FakeResponse(200, {"unexpected": True}),  # 缺少 code/StatusCode
            ok(),
        ]
    )
    sleeps: list[float] = []

    count = send_feishu_text(
        WEBHOOK_URL, "x", attempts=5, session=session, sleep=sleeps.append
    )

    assert count == 1
    assert len(session.calls) == 5
    assert sleeps == [1.0, 2.0, 4.0, 8.0]


def test_send_retries_429_but_not_other_4xx() -> None:
    retry_session = FakeSession([FakeResponse(429, {"code": 999}), ok()])
    sleeps: list[float] = []
    assert (
        send_feishu_text(WEBHOOK_URL, "hi", attempts=2, session=retry_session, sleep=sleeps.append)
        == 1
    )
    assert len(retry_session.calls) == 2
    assert sleeps == [1.0]

    bad_session = FakeSession(
        [FakeResponse(400, {"code": 999, "msg": f"bad {WEBHOOK_URL} {WEBHOOK_TOKEN}"})]
    )
    sleeps = []
    with pytest.raises(FeishuError) as excinfo:
        send_feishu_text(
            WEBHOOK_URL, "hi", attempts=3, session=bad_session, sleep=sleeps.append
        )
    assert len(bad_session.calls) == 1, "非 429 的 4xx 不应重试"
    assert sleeps == []
    message = str(excinfo.value)
    assert "HTTP 400" in message
    assert "第 1/1 条" in message
    assert WEBHOOK_URL not in message
    assert WEBHOOK_TOKEN not in message


def test_send_gives_up_after_attempts_and_never_leaks_webhook_url() -> None:
    session = FakeSession(
        [requests.ConnectionError(f"failed to POST {WEBHOOK_URL} ({WEBHOOK_TOKEN})")] * 3
    )
    sleeps: list[float] = []

    with pytest.raises(FeishuError) as excinfo:
        send_feishu_text(
            WEBHOOK_URL, "hi", attempts=3, session=session, sleep=sleeps.append
        )

    assert len(session.calls) == 3
    assert sleeps == [1.0, 2.0]
    message = str(excinfo.value)
    assert "第 3/3 次尝试" in message
    assert "ConnectionError" in message
    assert "网络错误" in message
    assert WEBHOOK_URL not in message
    assert WEBHOOK_TOKEN not in message
    assert "open.feishu.cn" not in message
    assert excinfo.value.__cause__ is None


def test_send_failure_does_not_include_response_body_secrets() -> None:
    # 响应 msg 里回显 webhook URL；其它字段藏一个秘密值。错误消息只能引用脱敏后的 msg。
    payload = {
        "code": 19001,
        "msg": f"hook invalid: {WEBHOOK_URL}",
        "data": {"access_token": "response-secret-value-123"},
        "trace": "full-response-secret-trace-456",
    }
    session = FakeSession([FakeResponse(200, payload)] * 2)
    sleeps: list[float] = []

    with pytest.raises(FeishuError) as excinfo:
        send_feishu_text(WEBHOOK_URL, "hi", attempts=2, session=session, sleep=sleeps.append)

    message = str(excinfo.value)
    assert "19001" in message
    assert "hook invalid" in message
    assert sleeps == [1.0]
    assert WEBHOOK_URL not in message
    assert WEBHOOK_TOKEN not in message
    assert "open.feishu.cn" not in message
    assert "response-secret-value-123" not in message
    assert "full-response-secret-trace-456" not in message
    assert excinfo.value.__cause__ is None


def test_send_multichunk_retries_each_chunk_and_preserves_order() -> None:
    limit = 300
    text = "A" * 500
    expected = split_feishu_text(text, max_body_bytes=limit)
    assert len(expected) == 3
    # 第 1 条成功；第 2 条先 500 再成功；第 3 条成功。
    session = FakeSession([ok(), FakeResponse(500, {"message": "oops"}), ok(), ok()])
    sleeps: list[float] = []

    count = send_feishu_text(
        WEBHOOK_URL,
        text,
        max_body_bytes=limit,
        attempts=2,
        session=session,
        sleep=sleeps.append,
    )

    assert count == 3
    assert sleeps == [1.0]
    # 第 2 条被重试了一次，所以线上顺序是 1、2、2、3。
    assert sent_texts(session) == [expected[0], expected[1], expected[1], expected[2]]
    assert [call.data for call in session.calls] == [
        expected_body(expected[0]),
        expected_body(expected[1]),
        expected_body(expected[1]),
        expected_body(expected[2]),
    ]


def test_send_multichunk_final_failure_stops_sending_remaining_chunks() -> None:
    limit = 300
    text = "A" * 500
    expected = split_feishu_text(text, max_body_bytes=limit)
    assert len(expected) == 3
    session = FakeSession([ok(), FakeResponse(500, {}), FakeResponse(500, {})])
    sleeps: list[float] = []

    with pytest.raises(FeishuError) as excinfo:
        send_feishu_text(
            WEBHOOK_URL,
            text,
            max_body_bytes=limit,
            attempts=2,
            session=session,
            sleep=sleeps.append,
        )

    # 第 1 条一次成功；第 2 条尝试 2 次都失败；第 3 条不应被发送。
    assert len(session.calls) == 3
    assert sleeps == [1.0]
    assert sent_texts(session) == [expected[0], expected[1], expected[1]]
    message = str(excinfo.value)
    assert "第 2/3 条" in message
    assert WEBHOOK_URL not in message
    assert WEBHOOK_TOKEN not in message


@pytest.mark.parametrize("text", ["", "   ", "\n\n\t"])
def test_send_rejects_empty_or_blank_text_without_post(text: str) -> None:
    session = FakeSession(default=ok())
    with pytest.raises(FeishuError) as excinfo:
        send_feishu_text(WEBHOOK_URL, text, session=session, sleep=no_sleep)
    assert "为空" in str(excinfo.value)
    assert WEBHOOK_URL not in str(excinfo.value)
    assert session.calls == []


def test_send_rejects_blank_webhook_without_post() -> None:
    session = FakeSession(default=ok())
    with pytest.raises(FeishuError):
        send_feishu_text("   ", "hi", session=session, sleep=no_sleep)
    assert session.calls == []


@pytest.mark.parametrize("attempts", [0, -1, True, "3"])
def test_send_rejects_invalid_attempts(attempts: Any) -> None:
    session = FakeSession(default=ok())
    with pytest.raises(ValueError, match="attempts"):
        send_feishu_text(WEBHOOK_URL, "hi", attempts=attempts, session=session, sleep=no_sleep)
    assert session.calls == []


def test_send_attempts_one_fails_without_sleep_or_retry() -> None:
    session = FakeSession([FakeResponse(500, {"message": "oops"})])
    sleeps: list[float] = []

    with pytest.raises(FeishuError) as excinfo:
        send_feishu_text(WEBHOOK_URL, "hi", attempts=1, session=session, sleep=sleeps.append)

    assert len(session.calls) == 1
    assert sleeps == []
    assert "第 1/1 次尝试" in str(excinfo.value)


def test_send_too_small_budget_fails_before_network() -> None:
    session = FakeSession(default=ok())
    with pytest.raises(ValueError, match="max_body_bytes"):
        send_feishu_text(
            WEBHOOK_URL, "hello", max_body_bytes=10, session=session, sleep=no_sleep
        )
    assert session.calls == []
