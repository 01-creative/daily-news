"""飞书自定义机器人推送：按完整请求体字节数分片、带重试的发送。

要点：
- 飞书自定义机器人请求体上限 20KB；这里默认按 18000 字节（含 JSON 转义与 UTF-8
  字节）切分，每个 chunk 的**完整 JSON 请求体**都不超过 ``max_body_bytes``。
- 分片优先在 ``\\n\\n``（段落）处断开，其次 ``\\n``，最后才按字符硬切；除第一条外，
  每条前面加续接标记 ``（接上条 i/N）``，标记也计入字节预算。单条时不加标记。
- 发送时先检查 HTTP 2xx，再要求响应 ``code == 0``（旧版 ``StatusCode == 0`` 兼容）。
  网络错误、HTTP 429/5xx、响应失败会按 ``attempts`` 次总尝试数重试（指数退避，可注入
  sleep）；其它 4xx 直接失败。错误信息不含 webhook URL。
"""

from __future__ import annotations

import json
import re
import time
from bisect import bisect_right
from collections.abc import Callable, Mapping

import requests

_DEFAULT_MAX_BODY_BYTES = 18_000
_BACKOFF_BASE_SECONDS = 1.0
_CONTENT_TYPE = "application/json; charset=utf-8"
_SANITIZE_LIMIT = 200

# 仅用于错误信息脱敏：任何 http(s) URL 都不进错误消息。
_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)


class FeishuError(RuntimeError):
    """飞书推送失败；错误消息不含 webhook URL 或响应全文。"""


def _build_body(chunk: str) -> bytes:
    """构造并序列化 ``{"msg_type":"text","content":{"text":chunk}}``。"""
    payload = {"msg_type": "text", "content": {"text": chunk}}
    try:
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("文本包含无法编码为 UTF-8 的字符（如孤立代理项）") from exc


def _encoded_char_bytes(ch: str) -> int:
    """单个字符在紧凑 JSON 字符串字面量中占用的 UTF-8 字节数。

    与 ``_build_body`` 的序列化结果严格一致（``ensure_ascii=False``）：引号、反斜杠、
    常见控制字符转义为 2 字节，其它 C0 控制字符转义为 ``\\uXXXX``（6 字节），
    其余字符按 UTF-8 原样输出。
    """
    if ch in ('"', "\\", "\b", "\f", "\n", "\r", "\t"):
        return 2
    if ord(ch) < 0x20:
        return 6
    try:
        return len(ch.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise ValueError("文本包含无法编码为 UTF-8 的字符（如孤立代理项）") from exc


_EMPTY_BODY_BYTES = len(_build_body(""))


def _text_encoded_bytes(text: str) -> int:
    return sum(_encoded_char_bytes(ch) for ch in text)


def _body_bytes(text: str) -> int:
    """等价于 ``len(_build_body(text))``，但无需重复序列化。"""
    return _EMPTY_BODY_BYTES + _text_encoded_bytes(text)


def _marker(index: int, total: int) -> str:
    """续接标记；第一条（index == 1）不加标记。"""
    if index <= 1:
        return ""
    return f"（接上条 {index}/{total}）\n"


def _choose_break(text: str, start: int, limit: int) -> int:
    """在 ``text[start:limit]`` 内选择断点：优先段落，其次换行，最后硬切。

    段落/换行同时识别 LF 与 CRLF 写法，且不改变原文内容。
    """
    paragraphs = [
        position + len(separator)
        for separator in ("\n\n", "\r\n\r\n")
        if (position := text.rfind(separator, start, limit)) != -1
    ]
    if paragraphs:
        return max(paragraphs)
    newline = text.rfind("\n", start, limit)
    if newline != -1:
        return newline + 1
    return limit


def _split_once(
    text: str,
    total: int,
    max_body_bytes: int,
    prefix_sums: list[int],
) -> list[str]:
    """按假定的总条数 ``total`` 贪心切分（标记宽度可能随 total 变化）。"""
    chunks: list[str] = []
    position = 0
    length = len(text)
    while position < length:
        index = len(chunks) + 1
        prefix = _marker(index, total)
        budget = max_body_bytes - _EMPTY_BODY_BYTES - _text_encoded_bytes(prefix)
        if budget <= 0:
            raise ValueError(
                f"max_body_bytes={max_body_bytes} 太小，无法容纳续接标记与正文"
            )
        base = prefix_sums[position]
        end = bisect_right(prefix_sums, base + budget, lo=position + 1) - 1
        if end <= position:
            raise ValueError(
                f"max_body_bytes={max_body_bytes} 太小，无法容纳至少 1 个字符"
            )
        if end < length:
            end = _choose_break(text, position, end)
        chunks.append(prefix + text[position:end])
        position = end
    return chunks


def split_feishu_text(
    text: str,
    *,
    max_body_bytes: int = _DEFAULT_MAX_BODY_BYTES,
) -> list[str]:
    """把文本切成若干条消息，保证每条完整 JSON 请求体 ≤ ``max_body_bytes``。

    返回的 chunk 按顺序拼接（去掉续接标记后）等于原文；不产生空 chunk。
    空字符串返回 ``[]``。若 ``max_body_bytes`` 小到连一个字符都放不下则抛
    ``ValueError``。非首条消息带 ``（接上条 i/N）`` 标记，N 为最终条数。
    """
    if not isinstance(text, str):
        raise TypeError("text 必须是字符串")
    if isinstance(max_body_bytes, bool) or not isinstance(max_body_bytes, int):
        raise TypeError("max_body_bytes 必须是整数")
    if max_body_bytes <= 0:
        raise ValueError("max_body_bytes 必须大于 0")
    if text == "":
        return []
    if _body_bytes(text) <= max_body_bytes:
        return [text]

    prefix_sums = [0] * (len(text) + 1)
    for index, ch in enumerate(text):
        prefix_sums[index + 1] = prefix_sums[index] + _encoded_char_bytes(ch)

    # 续接标记的宽度取决于最终条数 N，而 N 又取决于切分结果；从 2 开始迭代到
    # 不动点（N 只增不减，且每条至少一个字符，必然收敛）。
    total = 2
    while True:
        chunks = _split_once(text, total, max_body_bytes, prefix_sums)
        if len(chunks) == total:
            return chunks
        total = len(chunks)


def _webhook_token(webhook_url: str) -> str:
    tail = webhook_url.rstrip("/").rsplit("/", 1)[-1]
    return tail if len(tail) >= 8 else ""


def _sanitize(text: str, webhook_url: str, *, limit: int = _SANITIZE_LIMIT) -> str:
    """脱敏错误片段：去掉 webhook URL、其 token 与任意 URL，并压缩空白。"""
    cleaned = str(text)
    if webhook_url:
        cleaned = cleaned.replace(webhook_url, "<webhook>")
        token = _webhook_token(webhook_url)
        if token:
            cleaned = cleaned.replace(token, "***")
    cleaned = _URL_RE.sub("<url>", cleaned)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > limit:
        cleaned = cleaned[:limit] + "…"
    return cleaned


def _response_status(response: object) -> int:
    try:
        return int(getattr(response, "status_code", 0))
    except (TypeError, ValueError):
        return 0


def _short_repr(value: object, *, limit: int = 60) -> str:
    text = repr(value)
    if len(text) > limit:
        return text[:limit] + "…"
    return text


def _response_failure(
    response: object,
    webhook_url: str,
) -> tuple[str, bool] | None:
    """返回 ``(失败原因, 是否可重试)``；成功返回 None。"""
    status = _response_status(response)
    if not 200 <= status < 300:
        retryable = status == 0 or status >= 500 or status == 429
        return f"HTTP {status}", retryable
    try:
        payload = response.json()  # type: ignore[attr-defined]
    except Exception:
        return "响应不是合法 JSON", True
    if not isinstance(payload, Mapping):
        return "响应 JSON 不是对象", True
    if "code" in payload:
        label = "code"
        code = payload["code"]
    elif "StatusCode" in payload:
        label = "StatusCode"
        code = payload["StatusCode"]
    else:
        return "响应缺少 code/StatusCode", True
    if not isinstance(code, bool) and code == 0:
        return None
    reason = f"响应 {label}={_short_repr(code)}"
    message = payload.get("msg")
    if not isinstance(message, str) or not message.strip():
        message = payload.get("StatusMessage")
    if isinstance(message, str) and message.strip():
        reason += f" msg={_sanitize(message, webhook_url)}"
    return reason, True


def _send_chunk(
    session: requests.Session,
    webhook_url: str,
    body: bytes,
    *,
    index: int,
    total: int,
    timeout: float,
    attempts: int,
    sleep: Callable[[float], None],
) -> None:
    headers = {"Content-Type": _CONTENT_TYPE}
    for attempt in range(1, attempts + 1):
        retryable = True
        try:
            response = session.post(webhook_url, data=body, headers=headers, timeout=timeout)
        except Exception as exc:
            # requests 传输异常，或注入的 fake session 抛出的模拟网络错误。
            reason = (
                f"网络错误（{type(exc).__name__}: {_sanitize(str(exc), webhook_url)}）"
            )
        else:
            failure = _response_failure(response, webhook_url)
            if failure is None:
                return
            reason, retryable = failure
        if not retryable or attempt >= attempts:
            raise FeishuError(
                f"飞书推送失败（第 {index}/{total} 条，第 {attempt}/{attempts} 次尝试）："
                f"{reason}"
            )
        sleep(_BACKOFF_BASE_SECONDS * (2 ** (attempt - 1)))
    raise FeishuError(  # pragma: no cover - attempts >= 1 保证循环内返回或抛错
        f"飞书推送失败（第 {index}/{total} 条）"
    )


def _send_all(
    session: requests.Session,
    webhook_url: str,
    bodies: list[bytes],
    *,
    timeout: float,
    attempts: int,
    sleep: Callable[[float], None],
) -> None:
    total = len(bodies)
    for index, body in enumerate(bodies, start=1):
        _send_chunk(
            session,
            webhook_url,
            body,
            index=index,
            total=total,
            timeout=timeout,
            attempts=attempts,
            sleep=sleep,
        )


def send_feishu_text(
    webhook_url: str,
    text: str,
    *,
    max_body_bytes: int = _DEFAULT_MAX_BODY_BYTES,
    timeout: float = 20,
    attempts: int = 3,
    session: requests.Session | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """把文本分片后依次发到飞书 webhook，返回成功发送的条数。

    - 空/仅空白文本抛 ``FeishuError``，不发请求。
    - ``attempts`` 是单条消息的最大总尝试次数（默认 3）；重试间隔为 1s、2s、4s…。
    - 某条最终失败时抛 ``FeishuError``，后续分片不再发送。
    - 错误消息不含 webhook URL；响应仅取 ``msg``/``StatusMessage`` 并脱敏后片段引用。
    - ``session`` 可注入（测试用 fake）；为空时临时创建并关闭 ``requests.Session``。
    """
    if not isinstance(webhook_url, str) or not webhook_url.strip():
        raise FeishuError("飞书 webhook URL 为空")
    target = webhook_url.strip()
    if not isinstance(text, str):
        raise TypeError("text 必须是字符串")
    if not text.strip():
        raise FeishuError("飞书推送内容为空，未发送")
    if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 1:
        raise ValueError("attempts 必须是 >= 1 的整数")

    chunks = split_feishu_text(text, max_body_bytes=max_body_bytes)
    bodies: list[bytes] = []
    for chunk in chunks:
        body = _build_body(chunk)
        if len(body) > max_body_bytes:  # pragma: no cover - 分片预算不变量
            raise FeishuError("飞书推送内部错误：分片超过大小上限，未发送")
        bodies.append(body)

    if session is not None:
        _send_all(session, target, bodies, timeout=timeout, attempts=attempts, sleep=sleep)
    else:
        with requests.Session() as client:
            _send_all(client, target, bodies, timeout=timeout, attempts=attempts, sleep=sleep)
    return len(chunks)
