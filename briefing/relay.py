"""本地 API 中继（relay）：把 agent 的 dummy token 换成真实 key，并统计/限制 token 预算。

作为独立进程运行::

    RELAY_API_KEY=... RELAY_DUMMY_TOKEN=... python3 -m briefing.relay

环境变量
--------
``RELAY_UPSTREAM_BASE_URL``
    上游 Anthropic 兼容端点，默认 ``https://api.deepseek.com/anthropic``；允许带路径前缀
    （如 ``/anthropic``），入站请求的 path 与 query 会拼在其后。
``RELAY_API_KEY``
    真实上游 key；只保存在本进程内，不写日志、不进响应、不出现在异常文本里。
``RELAY_DUMMY_TOKEN``
    agent 持有的假 token；``Authorization: Bearer`` 或 ``x-api-key`` 携带它才放行。
``RELAY_MAX_TOKENS``
    单期 token 预算，默认 3000000；累计 ``total_tokens >= max_tokens`` 后拒绝后续请求。
``RELAY_HOST`` / ``RELAY_PORT``
    监听地址，默认 ``0.0.0.0:8787``；``RELAY_PORT=0`` 让系统分配端口（测试用）。
``RELAY_UPSTREAM_TIMEOUT``
    可选；连接/读取上游的空闲超时秒数，默认 300。
``RELAY_MAX_REQUEST_BYTES``
    可选；入站请求体上限，默认 32 MiB；超过时返回 413 并丢弃请求体。

路由与行为
----------
- ``GET /healthz`` → 200 ``{"ok": true}``；``GET /usage`` → 当前预算/用量快照；
  ``HEAD`` 同路由返回同样的状态与头（无 body）；这些路由不鉴权。
  ``/usage`` 字段：``max_tokens``、``total_tokens``、``requests``（已获准转发的
  ``/v1/...`` 请求数）、``exhausted``、``last_request_tokens``、``by_kind``。
- ``POST /v1/...`` → 先严格校验请求目标（仅允许规范化的 ``/v1/...`` 路径，拒绝
  ``.``/``..`` 段、``//``、``%``、反斜杠、控制字符、fragment 与绝对形式），再校验
  dummy，然后转发到上游（path + query 原样拼接）。流式 SSE 逐块转发并 flush；客户端
  中途断开时继续读完上游以完整计数，但不再向客户端收尾。响应状态与 Content-Type
  透传；其他路径/方法（含 ``HEAD /api/hello``）→ 404。
- token 计数优先取响应 usage 的输入/输出/缓存字段，并兼容 OpenAI 风格
  ``prompt_tokens`` / ``completion_tokens`` / ``total_tokens``。一次请求只提交一次：
  ``message_start`` 与 ``message_delta`` 的累计值按字段取最大后合并；解析失败按 0 计并继续。
  ``/usage`` 的 ``by_kind`` 各项之和恒等于 ``total_tokens``（无法归类的直接 total 记入
  ``unattributed_tokens``）。
- 上游请求按中继串行化（一个 upstream slot）；获得 slot 后复查预算，再读请求体/转发，
  结束后提交 usage 并释放。并发请求不会各自同时放行导致成倍超限；只有单个响应自身
  可能超过剩余额度，之后请求会被 429 拒绝。
"""

from __future__ import annotations

import codecs
import hmac
import http.client
import json
import logging
import os
import signal
import ssl
import sys
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast
from urllib.parse import urlsplit

DEFAULT_UPSTREAM_BASE_URL = "https://api.deepseek.com/anthropic"
DEFAULT_MAX_TOKENS = 3_000_000
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8787
DEFAULT_UPSTREAM_TIMEOUT = 300.0
DEFAULT_MAX_REQUEST_BYTES = 32 * 1024 * 1024

_CLIENT_IDLE_TIMEOUT = 600.0
_COPY_CHUNK_SIZE = 65_536
_MAX_CHUNK_LINE = 65_536
_MAX_TRAILER_BYTES = 65_536

# RFC 3986 path 字符（不含 ``%``，编码分隔符一律拒绝）；只用于 ``/v1/...`` 路径部分。
_SAFE_PATH_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    "-._~!$&'()*+,;=:@/"
)

_HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)

# 这些头由本进程按转发语义重新生成，不透传。
_REQUEST_SKIP_HEADERS = _HOP_BY_HOP_HEADERS | {
    "host",
    "content-length",
    "accept-encoding",
    "expect",
    "authorization",
    "x-api-key",
}
_RESPONSE_SKIP_HEADERS = _HOP_BY_HOP_HEADERS | {"content-length", "server", "date"}

_BY_KIND_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "unattributed_tokens",
)

logger = logging.getLogger("briefing.relay")


class RelayConfigError(ValueError):
    """中继配置无效；错误消息不包含任何 key/token 的值。"""


@dataclass(frozen=True)
class _UpstreamTarget:
    scheme: str
    host: str
    port: int
    path_prefix: str


def _parse_upstream_base_url(url: str) -> _UpstreamTarget:
    """解析上游 base URL；拒绝凭据、query、fragment 等有歧义或会泄密的形态。"""
    raw = url.strip()
    if not raw:
        raise RelayConfigError("RELAY_UPSTREAM_BASE_URL must not be empty")
    try:
        parts = urlsplit(raw)
    except ValueError:
        raise RelayConfigError("RELAY_UPSTREAM_BASE_URL is not a valid URL") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise RelayConfigError("RELAY_UPSTREAM_BASE_URL must be an http(s) URL with a host")
    if parts.username is not None or parts.password is not None:
        raise RelayConfigError("RELAY_UPSTREAM_BASE_URL must not contain credentials")
    if parts.query or parts.fragment:
        raise RelayConfigError("RELAY_UPSTREAM_BASE_URL must not contain a query or fragment")
    try:
        port = parts.port
    except ValueError:
        raise RelayConfigError("RELAY_UPSTREAM_BASE_URL has an invalid port") from None
    if port is None:
        port = 443 if parts.scheme == "https" else 80
    return _UpstreamTarget(
        scheme=parts.scheme,
        host=parts.hostname,
        port=port,
        path_prefix=parts.path.rstrip("/"),
    )


def _env_value(environ: Mapping[str, str], name: str) -> str | None:
    value = environ.get(name)
    if value is None:
        return None
    return value.strip()


def _env_int(environ: Mapping[str, str], name: str, default: int) -> int:
    raw = _env_value(environ, name)
    if not raw:
        return default
    try:
        return int(raw, 10)
    except ValueError:
        raise RelayConfigError(f"{name} must be an integer") from None


def _env_float(environ: Mapping[str, str], name: str, default: float) -> float:
    raw = _env_value(environ, name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        raise RelayConfigError(f"{name} must be a number") from None


@dataclass(frozen=True)
class RelayConfig:
    """中继配置；``api_key`` / ``dummy_token`` 不参与 repr，避免误打日志。"""

    upstream_base_url: str
    api_key: str = field(repr=False)
    dummy_token: str = field(repr=False)
    max_tokens: int = DEFAULT_MAX_TOKENS
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    upstream_timeout: float = DEFAULT_UPSTREAM_TIMEOUT
    max_request_bytes: int = DEFAULT_MAX_REQUEST_BYTES

    def __post_init__(self) -> None:
        object.__setattr__(self, "upstream_base_url", self.upstream_base_url.strip())
        object.__setattr__(self, "api_key", self.api_key.strip())
        object.__setattr__(self, "dummy_token", self.dummy_token.strip())
        object.__setattr__(self, "host", self.host.strip())
        _parse_upstream_base_url(self.upstream_base_url)
        if not self.api_key:
            raise RelayConfigError("RELAY_API_KEY is required")
        if not self.dummy_token:
            raise RelayConfigError("RELAY_DUMMY_TOKEN is required")
        if self.api_key == self.dummy_token:
            raise RelayConfigError("RELAY_DUMMY_TOKEN must differ from RELAY_API_KEY")
        if (
            isinstance(self.max_tokens, bool)
            or not isinstance(self.max_tokens, int)
            or self.max_tokens < 0
        ):
            raise RelayConfigError("RELAY_MAX_TOKENS must be a non-negative integer")
        if not self.host:
            raise RelayConfigError("RELAY_HOST must not be empty")
        if (
            isinstance(self.port, bool)
            or not isinstance(self.port, int)
            or not 0 <= self.port <= 65_535
        ):
            raise RelayConfigError("RELAY_PORT must be an integer between 0 and 65535")
        if (
            isinstance(self.upstream_timeout, bool)
            or not isinstance(self.upstream_timeout, (int, float))
            or not self.upstream_timeout > 0
        ):
            raise RelayConfigError("RELAY_UPSTREAM_TIMEOUT must be a positive number")
        if (
            isinstance(self.max_request_bytes, bool)
            or not isinstance(self.max_request_bytes, int)
            or self.max_request_bytes <= 0
        ):
            raise RelayConfigError("RELAY_MAX_REQUEST_BYTES must be a positive integer")

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> RelayConfig:
        """从环境变量（或传入的 mapping）构造配置；缺省值见模块 docstring。"""
        env = os.environ if environ is None else environ
        upstream = _env_value(env, "RELAY_UPSTREAM_BASE_URL") or DEFAULT_UPSTREAM_BASE_URL
        api_key = env.get("RELAY_API_KEY", "")
        dummy_token = env.get("RELAY_DUMMY_TOKEN", "")
        max_tokens = _env_int(env, "RELAY_MAX_TOKENS", DEFAULT_MAX_TOKENS)
        host = _env_value(env, "RELAY_HOST") or DEFAULT_HOST
        port = _env_int(env, "RELAY_PORT", DEFAULT_PORT)
        upstream_timeout = _env_float(env, "RELAY_UPSTREAM_TIMEOUT", DEFAULT_UPSTREAM_TIMEOUT)
        max_request_bytes = _env_int(
            env, "RELAY_MAX_REQUEST_BYTES", DEFAULT_MAX_REQUEST_BYTES
        )
        return cls(
            upstream_base_url=upstream,
            api_key=api_key,
            dummy_token=dummy_token,
            max_tokens=max_tokens,
            host=host,
            port=port,
            upstream_timeout=upstream_timeout,
            max_request_bytes=max_request_bytes,
        )


def _as_token_count(value: object) -> int | None:
    """把 usage 字段转成非负整数；无法识别或非法值返回 None（不编造 token）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and value.is_integer() and value >= 0:
        return int(value)
    return None


class _UsageAccumulator:
    """合并一次请求内出现的所有 usage 片段。

    Anthropic 的 ``message_start`` / ``message_delta`` 以及 OpenAI 风格的流式终块都把用量
    报成累计值，因此每个字段取最大值（而不是相加），最终只在请求结束时提交一次。
    """

    def __init__(self) -> None:
        self.input_tokens = 0
        self.output_tokens = 0
        self.cache_creation_tokens = 0
        self.cache_read_tokens = 0
        self._reported_total = 0

    def _merge_max(self, usage: Mapping[str, Any], keys: Sequence[str], attr: str) -> None:
        best: int = getattr(self, attr)
        for key in keys:
            value = _as_token_count(usage.get(key))
            if value is not None and value > best:
                best = value
        setattr(self, attr, best)

    def add_usage(self, usage: Mapping[str, Any]) -> None:
        self._merge_max(usage, ("input_tokens", "prompt_tokens"), "input_tokens")
        self._merge_max(usage, ("output_tokens", "completion_tokens"), "output_tokens")
        self._merge_max(usage, ("cache_creation_input_tokens",), "cache_creation_tokens")
        self._merge_max(usage, ("cache_read_input_tokens",), "cache_read_tokens")
        reported = _as_token_count(usage.get("total_tokens"))
        if reported is not None and reported > self._reported_total:
            self._reported_total = reported

    def add_payload(self, payload: object) -> None:
        """从一条 JSON 响应/事件中提取 usage；兼容顶层 ``usage`` 与 ``message.usage``。"""
        if not isinstance(payload, dict):
            return
        usage = payload.get("usage")
        if isinstance(usage, dict):
            self.add_usage(usage)
        message = payload.get("message")
        if isinstance(message, dict):
            nested = message.get("usage")
            if isinstance(nested, dict):
                self.add_usage(nested)

    def components_total(self) -> int:
        return (
            self.input_tokens
            + self.output_tokens
            + self.cache_creation_tokens
            + self.cache_read_tokens
        )

    def total(self) -> int:
        # 输入 + 输出 + 缓存；若服务端还给了更大的 total_tokens（如只报 total），取较大者。
        return max(self.components_total(), self._reported_total)

    def unattributed(self) -> int:
        return self.total() - self.components_total()

    def by_kind(self) -> dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_creation_input_tokens": self.cache_creation_tokens,
            "cache_read_input_tokens": self.cache_read_tokens,
            "unattributed_tokens": self.unattributed(),
        }


class _SSEUsageParser:
    """增量 SSE 解析器：只关心 ``data:`` 行里的 JSON usage，容忍任意分块与坏 JSON。"""

    def __init__(self, usage: _UsageAccumulator) -> None:
        self._usage = usage
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._pending = ""
        self._data_lines: list[str] = []

    def feed(self, chunk: bytes) -> None:
        self._pending += self._decoder.decode(chunk)
        while True:
            newline = self._pending.find("\n")
            if newline < 0:
                return
            line = self._pending[:newline]
            self._pending = self._pending[newline + 1 :]
            if line.endswith("\r"):
                line = line[:-1]
            self._handle_line(line)

    def close(self) -> None:
        self._pending += self._decoder.decode(b"", final=True)
        if self._pending:
            line = self._pending[:-1] if self._pending.endswith("\r") else self._pending
            self._pending = ""
            self._handle_line(line)
        self._dispatch()

    def _handle_line(self, line: str) -> None:
        if line == "":
            self._dispatch()
            return
        if line.startswith(":"):
            return
        name, sep, value = line.partition(":")
        if not sep or name != "data":
            return
        if value.startswith(" "):
            value = value[1:]
        self._data_lines.append(value)

    def _dispatch(self) -> None:
        if not self._data_lines:
            return
        payload = "\n".join(self._data_lines).strip()
        self._data_lines.clear()
        if not payload or payload == "[DONE]":
            return
        try:
            parsed = json.loads(payload)
        except (TypeError, ValueError):
            return
        self._usage.add_payload(parsed)


def _parse_usage_from_body(body: bytes, usage: _UsageAccumulator) -> None:
    """解析非 SSE 响应体；JSON 解析失败时按 SSE 再试一次（防上游 Content-Type 标错）。"""
    if not body:
        return
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        parser = _SSEUsageParser(usage)
        parser.feed(body)
        parser.close()
        return
    usage.add_payload(payload)


class RelayState:
    """线程安全的预算与用量状态；所有读写都在锁内。"""

    def __init__(self, max_tokens: int) -> None:
        self._lock = threading.Lock()
        self._upstream_slot = threading.Lock()
        self._max_tokens = max_tokens
        self._total_tokens = 0
        self._requests = 0
        self._last_request_tokens = 0
        self._by_kind = dict.fromkeys(_BY_KIND_KEYS, 0)

    @contextmanager
    def upstream_slot(self) -> Iterator[None]:
        """串行化上游转发：同一时刻只允许一个请求读请求体/转发/提交 usage。"""
        with self._upstream_slot:
            yield

    def exhausted(self) -> bool:
        with self._lock:
            return self._total_tokens >= self._max_tokens

    def try_begin_request(self) -> bool:
        """原子地检查预算并登记一次转发；预算耗尽时返回 False 且不增加 requests。"""
        with self._lock:
            if self._total_tokens >= self._max_tokens:
                return False
            self._requests += 1
            return True

    def commit_usage(self, usage: _UsageAccumulator) -> None:
        tokens = usage.total()
        by_kind = usage.by_kind()
        with self._lock:
            self._total_tokens += tokens
            self._last_request_tokens = tokens
            for key, value in by_kind.items():
                self._by_kind[key] += value

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "max_tokens": self._max_tokens,
                "total_tokens": self._total_tokens,
                "requests": self._requests,
                "exhausted": self._total_tokens >= self._max_tokens,
                "last_request_tokens": self._last_request_tokens,
                "by_kind": dict(self._by_kind),
            }


class _UsageRecorder:
    """保证一次请求的 usage 只提交一次（即使客户端断开/异常）。"""

    def __init__(self, state: RelayState) -> None:
        self._state = state
        self.usage = _UsageAccumulator()
        self._committed = False

    def commit(self) -> int:
        if not self._committed:
            self._committed = True
            self._state.commit_usage(self.usage)
        return self.usage.total()


def _connection_header_tokens(pairs: Sequence[tuple[str, str]]) -> set[str]:
    """取 ``Connection`` 头里点名的逐跳头（大小写归一化）。"""
    tokens: set[str] = set()
    for name, value in pairs:
        if name.lower() == "connection":
            for token in value.split(","):
                token = token.strip().lower()
                if token:
                    tokens.add(token)
    return tokens


def _authorized(headers: Message, dummy_token: str) -> bool:
    expected = dummy_token.encode("utf-8")
    for value in headers.get_all("Authorization") or []:
        parts = value.strip().split(None, 1)
        if (
            len(parts) == 2
            and parts[0].lower() == "bearer"
            and hmac.compare_digest(parts[1].strip().encode("utf-8"), expected)
        ):
            return True
    for value in headers.get_all("x-api-key") or []:
        if hmac.compare_digest(value.strip().encode("utf-8"), expected):
            return True
    return False


def _is_safe_v1_target(request_target: str) -> bool:
    """严格校验 POST 请求目标：只放行规范化、位于 ``/v1/`` 下的安全路径。

    拒绝：绝对形式/不以 ``/v1/`` 开头、``.`` 段、``..`` 段及以 ``..`` 开头的段
    （含 ``..;`` 这类 matrix-param 变体）、空段（``//`` 或尾斜杠）、反斜杠（整个
    target）、路径中的 ``%`` 编码、路径非法字符（含控制字符/非 ASCII）、fragment
    （``#``）以及 query 中的控制字符。query 本身原样保留。
    """
    if (
        not request_target.startswith("/v1/")
        or "#" in request_target
        or "\\" in request_target
    ):
        return False
    if any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in request_target):
        return False
    path, _, _query = request_target.partition("?")
    if any(ch not in _SAFE_PATH_CHARS for ch in path):
        return False
    segments = path.split("/")
    for segment in segments[2:]:
        if not segment or segment == "." or segment.startswith(".."):
            return False
    return True


class _RequestBodyError(Exception):
    """读取入站请求体失败的基类。"""


class _BodyTooLargeError(_RequestBodyError):
    """请求体超过 RELAY_MAX_REQUEST_BYTES；返回 413。"""


class _InvalidRequestBodyError(_RequestBodyError):
    """Content-Length / chunked 编码无效；返回 400。"""


def _upstream_request_target(upstream: _UpstreamTarget, request_path: str) -> str:
    path, sep, query = request_path.partition("?")
    target = f"{upstream.path_prefix}{path}" or "/"
    if sep:
        target = f"{target}?{query}"
    return target


def _open_upstream_connection(
    upstream: _UpstreamTarget, timeout: float
) -> http.client.HTTPConnection:
    if upstream.scheme == "https":
        context = ssl.create_default_context()
        return http.client.HTTPSConnection(
            upstream.host, upstream.port, timeout=timeout, context=context
        )
    return http.client.HTTPConnection(upstream.host, upstream.port, timeout=timeout)


def _send_upstream_request(
    conn: http.client.HTTPConnection,
    target: str,
    headers: Sequence[tuple[str, str]],
    body: bytes,
) -> None:
    """用底层接口发送请求以保留重复头（如多个 anthropic-beta），并显式补 Host/长度。"""
    conn.putrequest("POST", target, skip_accept_encoding=True)
    for name, value in headers:
        conn.putheader(name, value)
    conn.putheader("Content-Length", str(len(body)))
    conn.endheaders(message_body=body)


def _response_content_length(response: http.client.HTTPResponse) -> int | None:
    if getattr(response, "chunked", False):
        return None
    raw = response.getheader("Content-Length")
    if raw is None:
        return None
    try:
        value = int(raw.strip())
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def _response_headers(
    response: http.client.HTTPResponse,
    *,
    content_length: int | None,
    chunked: bool,
) -> list[tuple[str, str]]:
    """过滤上游响应头并重新生成 framing 头；状态/Content-Type/自定义头原样透传。"""
    upstream_pairs = response.getheaders()
    skip = _RESPONSE_SKIP_HEADERS | _connection_header_tokens(upstream_pairs)
    headers = [(name, value) for name, value in upstream_pairs if name.lower() not in skip]
    if chunked:
        headers.append(("Transfer-Encoding", "chunked"))
    elif content_length is not None:
        headers.append(("Content-Length", str(content_length)))
    return headers


class RelayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "briefing-relay"
    sys_version = ""
    timeout = _CLIENT_IDLE_TIMEOUT

    def version_string(self) -> str:
        return self.server_version

    # ------------------------------------------------------------------ routing
    def do_GET(self) -> None:
        path, _ = self._split_path()
        if path == "/healthz":
            self._send_json(200, {"ok": True})
            return
        if path == "/usage":
            self._send_json(200, self._relay_server().state.snapshot())
            return
        self._send_not_found()

    def do_HEAD(self) -> None:
        path, _ = self._split_path()
        if path == "/healthz":
            self._send_json(200, {"ok": True}, head_only=True)
            return
        if path == "/usage":
            self._send_json(200, self._relay_server().state.snapshot(), head_only=True)
            return
        self._send_not_found(head_only=True)

    def do_POST(self) -> None:
        server = self._relay_server()
        # 校验原始 requestline 中的 target：http.server 会把以 ``//`` 开头的 target
        # 折叠成单个 ``/``（gh-87389），只看 self.path 会漏掉 ``//v1/...``。
        if not _is_safe_v1_target(self._request_target()) or not _is_safe_v1_target(self.path):
            self._discard_request_body(server.config.max_request_bytes)
            logger.warning("rejected unsafe request target")
            self._send_not_found()
            return
        self._handle_messages()

    def _reject_unknown_method(self) -> None:
        self._discard_request_body(self._relay_server().config.max_request_bytes)
        self._send_not_found()

    do_PUT = _reject_unknown_method
    do_PATCH = _reject_unknown_method
    do_DELETE = _reject_unknown_method
    do_OPTIONS = _reject_unknown_method
    do_TRACE = _reject_unknown_method

    def log_message(self, fmt: str, *args: object) -> None:
        """静默默认访问日志；请求行/query 不进日志，relay 只写自己的脱敏摘要。"""
        return

    # ------------------------------------------------------------------ helpers
    def _split_path(self) -> tuple[str, str]:
        path, _, query = self.path.partition("?")
        return path, query

    def _request_target(self) -> str:
        parts = self.requestline.split()
        if len(parts) >= 2:
            return parts[1]
        return self.path

    def _relay_server(self) -> RelayServer:
        return cast("RelayServer", self.server)

    def _send_json(
        self,
        status: int,
        payload: Mapping[str, Any],
        *,
        head_only: bool = False,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        if not head_only:
            self._write_client(body)

    def _send_error_json(
        self,
        status: int,
        error_type: str,
        message: str,
        *,
        head_only: bool = False,
    ) -> None:
        self._send_json(
            status,
            {"type": "error", "error": {"type": error_type, "message": message}},
            head_only=head_only,
        )

    def _send_not_found(self, *, head_only: bool = False) -> None:
        self._send_error_json(404, "not_found_error", "not found", head_only=head_only)

    def _write_client(self, data: bytes) -> None:
        try:
            self.wfile.write(data)
            self.wfile.flush()
        except OSError:
            logger.info("client disconnected while writing response")

    # ------------------------------------------------------------------ request body
    def _read_request_body(self, max_bytes: int) -> bytes:
        """读取入站请求体（上限 max_bytes）；chunked 解码后用 Content-Length 重发上游。"""
        transfer_encoding = self.headers.get("Transfer-Encoding", "")
        encodings = [part.strip().lower() for part in transfer_encoding.split(",") if part.strip()]
        if encodings:
            if encodings[-1] != "chunked":
                raise _InvalidRequestBodyError("unsupported transfer encoding")
            try:
                return self._read_chunked_body(max_bytes)
            except OSError as exc:
                raise _InvalidRequestBodyError("failed to read chunked body") from exc
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return b""
        try:
            length = int(raw_length.strip())
        except ValueError:
            raise _InvalidRequestBodyError("invalid content length") from None
        if length < 0:
            raise _InvalidRequestBodyError("negative content length")
        if length > max_bytes:
            raise _BodyTooLargeError("content length exceeds cap")
        try:
            body = self.rfile.read(length)
        except OSError as exc:
            raise _InvalidRequestBodyError("failed to read body") from exc
        if len(body) != length:
            raise _InvalidRequestBodyError("truncated body")
        return body

    def _read_chunked_body(self, max_bytes: int) -> bytes:
        chunks = bytearray()
        trailer_bytes = 0
        while True:
            size_line = self.rfile.readline(_MAX_CHUNK_LINE + 1)
            if not size_line or len(size_line) > _MAX_CHUNK_LINE:
                raise _InvalidRequestBodyError("invalid chunk size line")
            try:
                size = int(size_line.split(b";", 1)[0].strip(), 16)
            except ValueError:
                raise _InvalidRequestBodyError("invalid chunk size") from None
            if size < 0:
                raise _InvalidRequestBodyError("negative chunk size")
            if size == 0:
                while True:
                    trailer = self.rfile.readline(_MAX_CHUNK_LINE + 1)
                    if not trailer or trailer in (b"\r\n", b"\n"):
                        break
                    if len(trailer) > _MAX_CHUNK_LINE:
                        raise _InvalidRequestBodyError("chunk trailer too long")
                    trailer_bytes += len(trailer)
                    if trailer_bytes > _MAX_TRAILER_BYTES:
                        raise _InvalidRequestBodyError("chunk trailers too large")
                break
            if size > max_bytes - len(chunks):
                raise _BodyTooLargeError("chunked body exceeds cap")
            data = self.rfile.read(size)
            if len(data) != size:
                raise _InvalidRequestBodyError("truncated chunk")
            if self.rfile.read(2) != b"\r\n":
                raise _InvalidRequestBodyError("invalid chunk terminator")
            chunks.extend(data)
        return bytes(chunks)

    def _discard_request_body(self, max_bytes: int) -> None:
        """有界丢弃请求体：小请求读完以便干净关闭；超限/非法不继续读，避免 OOM/挂起。"""
        try:
            self._read_request_body(max_bytes)
        except _RequestBodyError:
            pass

    # ------------------------------------------------------------------ messages
    def _handle_messages(self) -> None:
        server = self._relay_server()
        config = server.config
        self.close_connection = True
        if not _authorized(self.headers, config.dummy_token):
            self._discard_request_body(config.max_request_bytes)
            logger.warning("rejected unauthorized request to %s", self._split_path()[0])
            self._send_error_json(401, "authentication_error", "invalid api key")
            return
        # 串行化上游请求：拿到 slot 后再复查预算并读请求体，避免并发请求同时按旧余额放行。
        with server.state.upstream_slot():
            if server.state.exhausted():
                self._discard_request_body(config.max_request_bytes)
                logger.warning("rejected request: token budget exhausted")
                self._send_error_json(429, "rate_limit_error", "token budget exhausted")
                return
            try:
                body = self._read_request_body(config.max_request_bytes)
            except _BodyTooLargeError:
                logger.warning("rejected oversized request body for %s", self._split_path()[0])
                self._send_error_json(413, "request_too_large", "request body too large")
                return
            except _InvalidRequestBodyError:
                logger.warning("rejected invalid request body for %s", self._split_path()[0])
                self._send_error_json(400, "invalid_request_error", "invalid request body")
                return
            if not server.state.try_begin_request():
                logger.warning("rejected request: token budget exhausted")
                self._send_error_json(429, "rate_limit_error", "token budget exhausted")
                return
            recorder = _UsageRecorder(server.state)
            try:
                self._proxy_messages(body, recorder)
            finally:
                recorder.commit()

    def _upstream_request_headers(self, api_key: str) -> list[tuple[str, str]]:
        inbound = list(self.headers.items())
        skip = _REQUEST_SKIP_HEADERS | _connection_header_tokens(inbound)
        headers = [(name, value) for name, value in inbound if name.lower() not in skip]
        headers.append(("Accept-Encoding", "identity"))
        # 入站用哪种鉴权头，就替换并只发送哪种；两者都出现则都替换；绝不把 dummy 带出去。
        if self.headers.get("Authorization") is not None:
            headers.append(("Authorization", f"Bearer {api_key}"))
        if self.headers.get("x-api-key") is not None:
            headers.append(("x-api-key", api_key))
        return headers

    def _proxy_messages(self, body: bytes, recorder: _UsageRecorder) -> None:
        server = self._relay_server()
        config = server.config
        target = _upstream_request_target(server.upstream, self.path)
        request_headers = self._upstream_request_headers(config.api_key)
        conn = _open_upstream_connection(server.upstream, config.upstream_timeout)
        try:
            try:
                _send_upstream_request(conn, target, request_headers, body)
                response = conn.getresponse()
            except (OSError, http.client.HTTPException) as exc:
                timed_out = isinstance(exc, TimeoutError)
                logger.warning(
                    "upstream request failed (%s): %s",
                    self._split_path()[0],
                    type(exc).__name__,
                )
                recorder.commit()
                self._send_error_json(
                    504 if timed_out else 502,
                    "api_error",
                    "upstream timed out" if timed_out else "upstream request failed",
                )
                return
            try:
                content_type = (
                    (response.getheader("Content-Type") or "").split(";", 1)[0].strip().lower()
                )
                if content_type == "text/event-stream" and response.status not in (204, 304):
                    self._relay_sse_response(response, recorder)
                else:
                    self._relay_buffered_response(response, recorder)
            finally:
                response.close()
        finally:
            conn.close()

    def _relay_buffered_response(
        self, response: http.client.HTTPResponse, recorder: _UsageRecorder
    ) -> None:
        try:
            body = response.read()
        except (OSError, http.client.HTTPException) as exc:
            logger.warning(
                "upstream response read failed (%s): %s",
                self._split_path()[0],
                type(exc).__name__,
            )
            recorder.commit()
            self._send_error_json(502, "api_error", "upstream response failed")
            return
        _parse_usage_from_body(body, recorder.usage)
        tokens = recorder.commit()
        status = response.status
        no_body = status in (204, 304)
        headers = _response_headers(
            response,
            content_length=None if no_body else len(body),
            chunked=False,
        )
        self._send_proxied_response(
            status,
            headers,
            b"" if no_body else body,
            send_body=not no_body,
        )
        logger.info("forwarded %s -> %s tokens=%s", self._split_path()[0], status, tokens)

    def _send_proxied_response(
        self,
        status: int,
        headers: Sequence[tuple[str, str]],
        body: bytes,
        *,
        send_body: bool,
    ) -> None:
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        if send_body and body:
            self._write_client(body)

    def _write_stream_chunk(self, data: bytes, *, chunked: bool) -> None:
        if chunked:
            self.wfile.write(f"{len(data):X}\r\n".encode("ascii") + data + b"\r\n")
        else:
            self.wfile.write(data)
        self.wfile.flush()

    def _finish_stream(self, *, chunked: bool) -> None:
        if chunked:
            self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def _relay_sse_response(
        self, response: http.client.HTTPResponse, recorder: _UsageRecorder
    ) -> None:
        upstream_length = _response_content_length(response)
        chunked = upstream_length is None
        status = response.status
        headers = _response_headers(
            response,
            content_length=upstream_length,
            chunked=chunked,
        )
        parser = _SSEUsageParser(recorder.usage)
        client_connected = True
        try:
            # 先发响应头，再逐块转发；客户端中途断开时继续读完上游，保证 usage 完整。
            self.send_response(status)
            for name, value in headers:
                self.send_header(name, value)
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
        except OSError:
            client_connected = False
            logger.info("client disconnected before SSE headers; draining upstream for usage")
        try:
            while True:
                chunk = response.read1(_COPY_CHUNK_SIZE)
                if not chunk:
                    break
                parser.feed(chunk)
                if client_connected:
                    try:
                        self._write_stream_chunk(chunk, chunked=chunked)
                    except OSError:
                        # 客户端已经收不到后续数据；继续读完上游并喂解析器，避免少计 token。
                        client_connected = False
                        logger.info(
                            "client disconnected during SSE (%s); draining upstream for usage",
                            self._split_path()[0],
                        )
            parser.close()
        except (OSError, http.client.HTTPException) as exc:
            logger.warning(
                "sse stream aborted (%s): %s",
                self._split_path()[0],
                type(exc).__name__,
            )
            return
        # 先记 usage、再收尾响应：客户端读完整流时 /usage 已是最新；客户端已断开则不再收尾。
        tokens = recorder.commit()
        if client_connected:
            try:
                self._finish_stream(chunked=chunked)
            except OSError:
                logger.info("client disconnected while finishing stream")
        logger.info("forwarded %s -> %s tokens=%s (stream)", self._split_path()[0], status, tokens)


class RelayServer(ThreadingHTTPServer):
    """可编程入口：``server = RelayServer(config)``，绑定后从 ``server.server_address`` 取端口。"""

    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128

    def __init__(self, config: RelayConfig, state: RelayState | None = None) -> None:
        self.config = config
        self.upstream = _parse_upstream_base_url(config.upstream_base_url)
        self.state = RelayState(config.max_tokens) if state is None else state
        super().__init__((config.host, config.port), RelayHandler)

    def handle_error(self, request: object, client_address: object) -> None:
        # 默认实现会打印完整 traceback；这里只记录异常类型，避免意外带出敏感内容。
        exc = sys.exc_info()[1]
        name = type(exc).__name__ if exc is not None else "unknown"
        logger.warning("unhandled request error: %s", name)


def _serve_until_stopped(server: RelayServer) -> None:
    """在后台线程 serve_forever，主线程等 SIGINT/SIGTERM 后优雅关闭。"""
    stop = threading.Event()
    previous_handlers: dict[int, Any] = {}

    def request_stop(signum: int, frame: object) -> None:
        logger.info("received signal %s, shutting down", signum)
        stop.set()

    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                previous_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, request_stop)
            except (OSError, ValueError):
                previous_handlers.pop(sig, None)

    thread = threading.Thread(target=server.serve_forever, name="relay-serve", daemon=True)
    thread.start()
    try:
        while not stop.wait(0.5):
            if not thread.is_alive():
                break
    except KeyboardInterrupt:
        stop.set()
    finally:
        if thread.is_alive():
            server.shutdown()
        server.server_close()
        thread.join(timeout=10)
        for sig, handler in previous_handlers.items():
            try:
                signal.signal(sig, handler)
            except (OSError, ValueError):
                pass


def main() -> int:
    """``python -m briefing.relay`` 入口；配置/绑定失败返回非零，不打印 key/正文。"""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stderr,
    )
    try:
        config = RelayConfig.from_env()
    except RelayConfigError as exc:
        logger.error("configuration error: %s", exc)
        return 2
    try:
        server = RelayServer(config)
    except (OSError, RelayConfigError) as exc:
        logger.error(
            "failed to listen on %s:%s (%s)",
            config.host,
            config.port,
            type(exc).__name__,
        )
        return 1
    try:
        bound_host, bound_port = server.server_address[:2]
        logger.info(
            "relay listening on %s:%s (max_tokens=%s)",
            bound_host,
            bound_port,
            config.max_tokens,
        )
        _serve_until_stopped(server)
    finally:
        logger.info("relay stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
