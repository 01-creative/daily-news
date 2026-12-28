"""API 中继端到端测试：只连本机假 upstream / 假客户端，不发真实网络请求、不用真实密钥。"""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import pytest

from briefing.relay import RelayConfig, RelayConfigError, RelayServer

REAL_KEY = "test-real-key-not-a-real-secret-9f4b2c"
DUMMY_TOKEN = "test-dummy-token-6a1c8e"
BODY_SENTINEL = "BODY-SENTINEL-do-not-log-7d3f"

REPO_ROOT = Path(__file__).resolve().parents[1]

Responder = Callable[[BaseHTTPRequestHandler, "RecordedRequest"], None]
RelayStarter = Callable[..., "RelayInstance"]


# --------------------------------------------------------------------------- HTTP helpers


@dataclass
class HttpResponse:
    status: int
    headers: list[tuple[str, str]]
    body: bytes

    def header(self, name: str) -> str | None:
        values = self.header_values(name)
        return values[-1] if values else None

    def header_values(self, name: str) -> list[str]:
        needle = name.lower()
        return [value for key, value in self.headers if key.lower() == needle]

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))


@dataclass
class RecordedRequest:
    method: str
    path: str
    headers: list[tuple[str, str]]
    body: bytes

    def header(self, name: str) -> str | None:
        values = self.header_values(name)
        return values[-1] if values else None

    def header_values(self, name: str) -> list[str]:
        needle = name.lower()
        return [value for key, value in self.headers if key.lower() == needle]

    def header_names(self) -> set[str]:
        return {key.lower() for key, _ in self.headers}

    def raw_headers(self) -> str:
        return "\n".join(f"{key}: {value}" for key, value in self.headers)


def http_request(
    base_url: str,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = 10.0,
) -> HttpResponse:
    parts = urlsplit(base_url)
    assert parts.hostname is not None and parts.port is not None
    conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=timeout)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        payload = response.read()
        return HttpResponse(status=response.status, headers=response.getheaders(), body=payload)
    finally:
        conn.close()


def raw_post(
    base_url: str,
    request_target: str,
    *,
    headers: dict[str, str],
    body: bytes = b"",
    timeout: float = 10.0,
) -> tuple[int, bytes]:
    """用原始 socket 发送任意请求目标（用于路径校验对抗用例），返回 (status, body)。"""
    parts = urlsplit(base_url)
    assert parts.hostname is not None and parts.port is not None
    sock = socket.create_connection((parts.hostname, parts.port), timeout=timeout)
    lines = [f"POST {request_target} HTTP/1.1", f"Host: {parts.hostname}:{parts.port}"]
    for name, value in headers.items():
        lines.append(f"{name}: {value}")
    lines.append(f"Content-Length: {len(body)}")
    lines.append("Connection: close")
    request_bytes = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body
    received = bytearray()
    try:
        sock.sendall(request_bytes)
        while True:
            piece = sock.recv(65_536)
            if not piece:
                break
            received.extend(piece)
    finally:
        sock.close()
    head, sep, rest = bytes(received).partition(b"\r\n\r\n")
    assert sep, f"malformed HTTP response: {bytes(received)[:300]!r}"
    status_line = head.split(b"\r\n", 1)[0]
    return int(status_line.split(b" ", 2)[1]), rest


def bearer_headers(token: str = DUMMY_TOKEN, **extra: str) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    headers.update(extra)
    return headers


def message_body(*, stream: bool = False, **overrides: Any) -> bytes:
    payload: dict[str, Any] = {
        "model": "deepseek-v4-flash",
        "max_tokens": 64,
        "stream": stream,
        "messages": [{"role": "user", "content": BODY_SENTINEL}],
    }
    payload.update(overrides)
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def by_kind(
    *,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_creation_input_tokens: int = 0,
    cache_read_input_tokens: int = 0,
    unattributed_tokens: int = 0,
) -> dict[str, int]:
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_creation_input_tokens": cache_creation_input_tokens,
        "cache_read_input_tokens": cache_read_input_tokens,
        "unattributed_tokens": unattributed_tokens,
    }


# --------------------------------------------------------------------------- fake upstream


class _FakeUpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "fake-upstream"
    sys_version = ""

    def log_message(self, fmt: str, *args: object) -> None:
        return

    def _handle(self) -> None:
        raw_length = self.headers.get("Content-Length")
        length = int(raw_length) if raw_length else 0
        body = self.rfile.read(length) if length else b""
        request = RecordedRequest(self.command, self.path, list(self.headers.items()), body)
        server = cast("FakeUpstream", self.server)
        server.record(request)
        responder = server.responder
        if responder is None:
            raise AssertionError("fake upstream responder was not configured")
        responder(self, request)

    do_POST = _handle
    do_GET = _handle
    do_HEAD = _handle


class FakeUpstream(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self) -> None:
        self._record_lock = threading.Lock()
        self._requests: list[RecordedRequest] = []
        self.responder: Responder | None = None
        super().__init__(("127.0.0.1", 0), _FakeUpstreamHandler)

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}"

    @property
    def port(self) -> int:
        return int(self.server_address[1])

    def record(self, request: RecordedRequest) -> None:
        with self._record_lock:
            self._requests.append(request)

    def recorded(self) -> list[RecordedRequest]:
        with self._record_lock:
            return list(self._requests)

    def handle_error(self, request: object, client_address: object) -> None:
        # 超时/断开测试里上游可能在客户端离开后继续写；由测试断言负责暴露问题，不刷 traceback。
        return


def json_responder(
    status: int = 200,
    payload: Any = None,
    *,
    headers: dict[str, str] | None = None,
) -> Responder:
    if payload is None:
        payload = {"ok": True}

    def respond(handler: BaseHTTPRequestHandler, request: RecordedRequest) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        for name, value in (headers or {}).items():
            handler.send_header(name, value)
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(body)
        handler.wfile.flush()
        handler.close_connection = True

    return respond


def raw_responder(status: int, body: bytes, *, content_type: str = "application/json") -> Responder:
    def respond(handler: BaseHTTPRequestHandler, request: RecordedRequest) -> None:
        handler.send_response(status)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(body)
        handler.wfile.flush()
        handler.close_connection = True

    return respond


def delayed_json_responder(payload: Any, *, delay: float, status: int = 200) -> Responder:
    inner = json_responder(status, payload)

    def respond(handler: BaseHTTPRequestHandler, request: RecordedRequest) -> None:
        time.sleep(delay)
        try:
            inner(handler, request)
        except OSError:
            pass

    return respond


def sse_event(event: str, payload: dict[str, Any]) -> bytes:
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event}\ndata: {data}\n\n".encode()


def anthropic_stream_events(
    *,
    input_tokens: int,
    output_tokens: int,
    cache_creation: int = 0,
    cache_read: int = 0,
    text: str = "中文流式正文",
) -> list[bytes]:
    """真实形状的 Anthropic 流：message_start 报输入/缓存，message_delta 报累计输出。"""
    return [
        sse_event(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_test",
                    "type": "message",
                    "role": "assistant",
                    "model": "deepseek-v4-flash",
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {
                        "input_tokens": input_tokens,
                        "output_tokens": 1,
                        "cache_creation_input_tokens": cache_creation,
                        "cache_read_input_tokens": cache_read,
                    },
                },
            },
        ),
        sse_event(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
        ),
        sse_event(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": text},
            },
        ),
        sse_event("content_block_stop", {"type": "content_block_stop", "index": 0}),
        sse_event(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": output_tokens},
            },
        ),
        sse_event("message_stop", {"type": "message_stop"}),
    ]


def start_chunked_sse(handler: BaseHTTPRequestHandler, *, status: int = 200) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Transfer-Encoding", "chunked")
    handler.send_header("Connection", "close")
    handler.end_headers()
    handler.close_connection = True


def write_chunk(handler: BaseHTTPRequestHandler, data: bytes) -> None:
    handler.wfile.write(f"{len(data):X}\r\n".encode("ascii") + data + b"\r\n")
    handler.wfile.flush()


def end_chunked(handler: BaseHTTPRequestHandler) -> None:
    handler.wfile.write(b"0\r\n\r\n")
    handler.wfile.flush()


# --------------------------------------------------------------------------- relay fixture


@dataclass
class RelayInstance:
    server: RelayServer
    thread: threading.Thread

    @property
    def host(self) -> str:
        return str(self.server.server_address[0])

    @property
    def port(self) -> int:
        return int(self.server.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout: float = 10.0,
    ) -> HttpResponse:
        return http_request(
            self.base_url, method, path, headers=headers, body=body, timeout=timeout
        )

    def usage(self) -> dict[str, Any]:
        response = self.request("GET", "/usage")
        assert response.status == 200
        return cast(dict[str, Any], response.json())


def _start_server(server: ThreadingHTTPServer) -> threading.Thread:
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.02},
        daemon=True,
    )
    thread.start()
    return thread


def _stop_server(server: ThreadingHTTPServer, thread: threading.Thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)
    assert not thread.is_alive()


@pytest.fixture
def upstream() -> Iterator[FakeUpstream]:
    server = FakeUpstream()
    thread = _start_server(server)
    try:
        yield server
    finally:
        _stop_server(server, thread)


@pytest.fixture
def start_relay(upstream: FakeUpstream) -> Iterator[RelayStarter]:
    instances: list[RelayInstance] = []

    def start(
        *,
        max_tokens: int = 3_000_000,
        base_path: str = "",
        upstream_timeout: float = 5.0,
        max_request_bytes: int = 32 * 1024 * 1024,
    ) -> RelayInstance:
        config = RelayConfig(
            upstream_base_url=upstream.url + base_path,
            api_key=REAL_KEY,
            dummy_token=DUMMY_TOKEN,
            max_tokens=max_tokens,
            host="127.0.0.1",
            port=0,
            upstream_timeout=upstream_timeout,
            max_request_bytes=max_request_bytes,
        )
        server = RelayServer(config)
        thread = _start_server(server)
        instance = RelayInstance(server=server, thread=thread)
        instances.append(instance)
        return instance

    try:
        yield start
    finally:
        for instance in instances:
            _stop_server(instance.server, instance.thread)


# --------------------------------------------------------------------------- config


def test_config_defaults_and_env_overrides() -> None:
    defaults = RelayConfig.from_env(
        {"RELAY_API_KEY": f"  {REAL_KEY}  ", "RELAY_DUMMY_TOKEN": DUMMY_TOKEN}
    )
    assert defaults.upstream_base_url == "https://api.deepseek.com/anthropic"
    assert defaults.api_key == REAL_KEY
    assert defaults.dummy_token == DUMMY_TOKEN
    assert defaults.max_tokens == 3_000_000
    assert defaults.host == "0.0.0.0"
    assert defaults.port == 8787
    assert defaults.upstream_timeout == 300.0
    assert defaults.max_request_bytes == 32 * 1024 * 1024
    assert REAL_KEY not in repr(defaults)
    assert DUMMY_TOKEN not in repr(defaults)

    # 空的可选环境变量回退到默认值；显式值覆盖默认值。
    fallbacks = RelayConfig.from_env(
        {
            "RELAY_API_KEY": REAL_KEY,
            "RELAY_DUMMY_TOKEN": DUMMY_TOKEN,
            "RELAY_UPSTREAM_BASE_URL": "",
            "RELAY_MAX_TOKENS": "",
            "RELAY_HOST": "",
            "RELAY_PORT": "",
            "RELAY_UPSTREAM_TIMEOUT": "",
            "RELAY_MAX_REQUEST_BYTES": "",
        }
    )
    assert fallbacks == defaults

    overridden = RelayConfig.from_env(
        {
            "RELAY_API_KEY": REAL_KEY,
            "RELAY_DUMMY_TOKEN": DUMMY_TOKEN,
            "RELAY_UPSTREAM_BASE_URL": "http://127.0.0.1:9999/anthropic/",
            "RELAY_MAX_TOKENS": "1234",
            "RELAY_HOST": "127.0.0.1",
            "RELAY_PORT": "8788",
            "RELAY_UPSTREAM_TIMEOUT": "1.5",
            "RELAY_MAX_REQUEST_BYTES": "4096",
        }
    )
    assert overridden.upstream_base_url == "http://127.0.0.1:9999/anthropic/"
    assert overridden.max_tokens == 1234
    assert overridden.host == "127.0.0.1"
    assert overridden.port == 8788
    assert overridden.upstream_timeout == 1.5
    assert overridden.max_request_bytes == 4096


@pytest.mark.parametrize(
    ("overrides", "needle"),
    [
        ({"RELAY_API_KEY": ""}, "RELAY_API_KEY"),
        ({"RELAY_API_KEY": "   "}, "RELAY_API_KEY"),
        ({"RELAY_DUMMY_TOKEN": ""}, "RELAY_DUMMY_TOKEN"),
        ({"RELAY_DUMMY_TOKEN": REAL_KEY}, "RELAY_DUMMY_TOKEN"),
        ({"RELAY_MAX_TOKENS": "abc"}, "RELAY_MAX_TOKENS"),
        ({"RELAY_MAX_TOKENS": "-1"}, "RELAY_MAX_TOKENS"),
        ({"RELAY_MAX_TOKENS": REAL_KEY}, "RELAY_MAX_TOKENS"),
        ({"RELAY_PORT": "not-a-number"}, "RELAY_PORT"),
        ({"RELAY_PORT": "70000"}, "RELAY_PORT"),
        ({"RELAY_PORT": "-1"}, "RELAY_PORT"),
        ({"RELAY_UPSTREAM_TIMEOUT": "0"}, "RELAY_UPSTREAM_TIMEOUT"),
        ({"RELAY_UPSTREAM_TIMEOUT": "fast"}, "RELAY_UPSTREAM_TIMEOUT"),
        ({"RELAY_MAX_REQUEST_BYTES": "0"}, "RELAY_MAX_REQUEST_BYTES"),
        ({"RELAY_MAX_REQUEST_BYTES": "-1"}, "RELAY_MAX_REQUEST_BYTES"),
        ({"RELAY_MAX_REQUEST_BYTES": "big"}, "RELAY_MAX_REQUEST_BYTES"),
        ({"RELAY_UPSTREAM_BASE_URL": "not a url"}, "RELAY_UPSTREAM_BASE_URL"),
        ({"RELAY_UPSTREAM_BASE_URL": "ftp://example.test"}, "RELAY_UPSTREAM_BASE_URL"),
        (
            {"RELAY_UPSTREAM_BASE_URL": "https://user:pass@example.test/anthropic"},
            "RELAY_UPSTREAM_BASE_URL",
        ),
        (
            {"RELAY_UPSTREAM_BASE_URL": "https://example.test/anthropic?x=1"},
            "RELAY_UPSTREAM_BASE_URL",
        ),
    ],
)
def test_config_rejects_invalid_settings_without_echoing_secrets(
    overrides: dict[str, str], needle: str
) -> None:
    env = {"RELAY_API_KEY": REAL_KEY, "RELAY_DUMMY_TOKEN": DUMMY_TOKEN}
    env.update(overrides)
    with pytest.raises(RelayConfigError) as excinfo:
        RelayConfig.from_env(env)
    message = str(excinfo.value)
    assert needle in message
    assert REAL_KEY not in message
    assert DUMMY_TOKEN not in message


# --------------------------------------------------------------------------- public routes


def test_healthz_and_usage_are_public_and_never_forwarded(
    upstream: FakeUpstream, start_relay: RelayStarter
) -> None:
    relay = start_relay()
    for headers in ({}, {"Authorization": "Bearer totally-wrong"}, {"x-api-key": "wrong"}):
        health = relay.request("GET", "/healthz", headers=headers)
        assert health.status == 200
        assert health.header("Content-Type") == "application/json"
        assert health.json() == {"ok": True}

    initial = relay.request("GET", "/usage", headers={"Authorization": "Bearer totally-wrong"})
    assert initial.status == 200
    assert initial.json() == {
        "max_tokens": 3_000_000,
        "total_tokens": 0,
        "requests": 0,
        "exhausted": False,
        "last_request_tokens": 0,
        "by_kind": by_kind(),
    }

    head_health = relay.request("HEAD", "/healthz")
    assert head_health.status == 200
    assert head_health.body == b""

    head_usage = relay.request("HEAD", "/usage")
    assert head_usage.status == 200
    assert head_usage.body == b""

    assert upstream.recorded() == []


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/hello"),
        ("HEAD", "/api/hello"),
        ("POST", "/api/hello"),
        ("POST", "/healthz"),
        ("GET", "/v1/messages"),
        ("HEAD", "/v1/messages"),
        ("GET", "/missing?x=1"),
        ("PUT", "/api/hello"),
        ("OPTIONS", "/v1/messages"),
    ],
)
def test_unknown_routes_return_404_without_forwarding(
    upstream: FakeUpstream,
    start_relay: RelayStarter,
    method: str,
    path: str,
) -> None:
    relay = start_relay()
    headers = bearer_headers() if method == "POST" else {}
    body = message_body() if method == "POST" else None
    response = relay.request(method, path, headers=headers, body=body)
    assert response.status == 404
    if method == "HEAD":
        assert response.body == b""
    else:
        assert response.json() == {
            "type": "error",
            "error": {"type": "not_found_error", "message": "not found"},
        }
    assert upstream.recorded() == []
    assert relay.usage()["requests"] == 0


# --------------------------------------------------------------------------- auth


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": f"Bearer {DUMMY_TOKEN}x"},
        {"Authorization": f"Bearer {REAL_KEY}"},
        {"Authorization": f"Basic {DUMMY_TOKEN}"},
        {"x-api-key": "wrong"},
        {"x-api-key": f"{DUMMY_TOKEN}x"},
        {"Authorization": "Bearer ", "x-api-key": "wrong"},
    ],
)
def test_invalid_or_missing_auth_is_rejected_without_forwarding(
    upstream: FakeUpstream, start_relay: RelayStarter, headers: dict[str, str]
) -> None:
    relay = start_relay()
    # dummy 只在 query/body 里出现，不能当作鉴权通过。
    path = f"/v1/messages?access_token={DUMMY_TOKEN}"
    body = json.dumps(
        {"model": "deepseek-v4-flash", "messages": [{"role": "user", "content": DUMMY_TOKEN}]}
    ).encode("utf-8")
    response = relay.request(
        "POST",
        path,
        headers={"Content-Type": "application/json", **headers},
        body=body,
    )
    assert response.status == 401
    payload = response.json()
    assert payload["type"] == "error"
    assert payload["error"]["type"] == "authentication_error"
    assert response.header("Content-Type") == "application/json"
    assert DUMMY_TOKEN.encode() not in response.body
    assert REAL_KEY.encode() not in response.body
    assert upstream.recorded() == []
    state = relay.usage()
    assert state["requests"] == 0
    assert state["total_tokens"] == 0


# --------------------------------------------------------------------------- forwarding


def test_bearer_is_replaced_and_headers_query_body_forwarded(
    upstream: FakeUpstream, start_relay: RelayStarter
) -> None:
    payload = {"id": "msg_ok", "type": "message", "usage": {"input_tokens": 3, "output_tokens": 4}}
    upstream.responder = json_responder(
        200,
        payload,
        headers={"x-upstream-request-id": "req-123", "Cache-Control": "no-store"},
    )
    relay = start_relay(base_path="/anthropic")
    body = message_body()
    response = relay.request(
        "POST",
        "/v1/messages?beta=true&x=a%20b",
        headers={
            "Authorization": f"Bearer {DUMMY_TOKEN}",
            "Content-Type": "application/json",
            "anthropic-version": "2023-06-01",
            "anthropic-beta": "web-search-2025-03-05",
            "Accept": "application/json",
            "Accept-Encoding": "gzip, deflate",
            "User-Agent": "claude-cli/2.1.358",
            "X-Custom": "keep-me",
            "Connection": "keep-alive, x-hop",
            "X-Hop": "must-not-forward",
            "Keep-Alive": "timeout=5",
            "Proxy-Authorization": "Basic should-not-forward",
            "TE": "trailers",
            "Upgrade": "h2c",
        },
        body=body,
    )
    assert response.status == 200
    assert response.header("Content-Type") == "application/json"
    assert response.header("x-upstream-request-id") == "req-123"
    assert response.header("Cache-Control") == "no-store"
    assert response.body == json.dumps(payload, ensure_ascii=False).encode("utf-8")

    recorded = upstream.recorded()
    assert len(recorded) == 1
    seen = recorded[0]
    assert seen.method == "POST"
    assert seen.path == "/anthropic/v1/messages?beta=true&x=a%20b"
    assert seen.body == body
    assert seen.header("Authorization") == f"Bearer {REAL_KEY}"
    assert seen.header("x-api-key") is None
    assert seen.header("anthropic-version") == "2023-06-01"
    assert seen.header("anthropic-beta") == "web-search-2025-03-05"
    assert seen.header("content-type") == "application/json"
    assert seen.header("accept") == "application/json"
    assert seen.header("user-agent") == "claude-cli/2.1.358"
    assert seen.header("x-custom") == "keep-me"
    assert seen.header("accept-encoding") == "identity"
    assert seen.header("content-length") == str(len(body))
    assert seen.header("host") == f"127.0.0.1:{upstream.port}"

    raw = seen.raw_headers()
    assert DUMMY_TOKEN not in raw
    assert REAL_KEY in raw  # 只应出现在替换后的鉴权头里
    assert raw.count(REAL_KEY) == 1
    assert seen.header_values("Authorization") == [f"Bearer {REAL_KEY}"]
    for hop in ("x-hop", "keep-alive", "proxy-authorization", "te", "upgrade", "transfer-encoding"):
        assert hop not in seen.header_names(), hop

    state = relay.usage()
    assert state["requests"] == 1
    assert state["total_tokens"] == 7
    assert state["last_request_tokens"] == 7


def test_x_api_key_only_and_both_auth_headers_are_rewritten(
    upstream: FakeUpstream, start_relay: RelayStarter
) -> None:
    upstream.responder = json_responder(200, {"usage": {"input_tokens": 2, "output_tokens": 3}})
    relay = start_relay()

    x_api_only = relay.request(
        "POST",
        "/v1/messages",
        headers={"x-api-key": DUMMY_TOKEN, "Content-Type": "application/json"},
        body=message_body(),
    )
    assert x_api_only.status == 200
    seen = upstream.recorded()[-1]
    assert seen.header("x-api-key") == REAL_KEY
    assert seen.header("Authorization") is None
    assert DUMMY_TOKEN not in seen.raw_headers()

    # 两个鉴权头都出现时都替换；入站里另一个非 dummy 的值也不能被带出去。
    both = relay.request(
        "POST",
        "/v1/messages",
        headers={
            "Authorization": f"Bearer {DUMMY_TOKEN}",
            "x-api-key": "some-other-value",
            "Content-Type": "application/json",
        },
        body=message_body(),
    )
    assert both.status == 200
    seen_both = upstream.recorded()[-1]
    assert seen_both.header("Authorization") == f"Bearer {REAL_KEY}"
    assert seen_both.header("x-api-key") == REAL_KEY
    raw = seen_both.raw_headers()
    assert DUMMY_TOKEN not in raw
    assert "some-other-value" not in raw
    assert seen_both.header_values("Authorization") == [f"Bearer {REAL_KEY}"]
    assert seen_both.header_values("x-api-key") == [REAL_KEY]

    state = relay.usage()
    assert state["requests"] == 2
    assert state["total_tokens"] == 10


def test_other_v1_paths_are_forwarded_without_inventing_usage(
    upstream: FakeUpstream, start_relay: RelayStarter
) -> None:
    upstream.responder = json_responder(200, {"input_tokens": 12})
    relay = start_relay(base_path="/anthropic")
    response = relay.request(
        "POST",
        "/v1/messages/count_tokens?beta=true",
        headers=bearer_headers(),
        body=b'{"messages":[]}',
    )
    assert response.status == 200
    assert response.json() == {"input_tokens": 12}
    recorded = upstream.recorded()
    assert len(recorded) == 1
    assert recorded[0].path == "/anthropic/v1/messages/count_tokens?beta=true"
    state = relay.usage()
    assert state["requests"] == 1
    assert state["total_tokens"] == 0
    assert state["last_request_tokens"] == 0


@pytest.mark.parametrize(
    "target",
    [
        "/v1/messages?beta=true",
        "/v1/messages/count_tokens?beta=true",
        "/v1/models/v4.1?beta=true&x=a%20b",
        "/v1/other_safe-path?x=1",
    ],
)
def test_safe_v1_targets_still_forward_with_query_preserved(
    upstream: FakeUpstream, start_relay: RelayStarter, target: str
) -> None:
    upstream.responder = json_responder(200, {"ok": True})
    relay = start_relay(base_path="/anthropic")
    response = relay.request("POST", target, headers=bearer_headers(), body=message_body())
    assert response.status == 200
    recorded = upstream.recorded()
    assert len(recorded) == 1
    assert recorded[0].path == "/anthropic" + target


@pytest.mark.parametrize(
    "target",
    [
        "/v1/../../user/balance",
        "/v1/../user/balance",
        "/v1/./messages",
        "/v1/messages/../../user/balance",
        "/v1/messages/..",
        "/v1/messages/.",
        "/v1/messages/..;/user/balance",
        "/v1//messages",
        "/v1/messages/",
        "/v1/",
        "/v1",
        "/v2/messages",
        "/v1/messages/%2e%2e/user/balance",
        "/v1/%2e%2e/%2e%2e/user/balance",
        "/v1/messages/..%2f..%2fuser/balance",
        "/v1/messages/%2e%2e%2f%2e%2e%2fuser/balance",
        "/v1/%252e%252e/user/balance",
        "/v1/messages/%5c..%5cuser/balance",
        "/v1/messages%00",
        "/v1/messages\\..\\..\\user\\balance",
        "/v1/messages?x=a\\b",
        "/v1/messages\x01",
        "/v1/messages\x7f",
        "/v1/messages#fragment",
        "/v1/messages?beta=true#fragment",
        "/v1/messages?x=1\x7f",
        "http://127.0.0.1/v1/messages",
        "//evil.example/v1/messages",
        "//v1/messages",
        "*",
    ],
)
def test_unsafe_targets_are_rejected_with_404_before_auth_or_proxy(
    upstream: FakeUpstream, start_relay: RelayStarter, target: str
) -> None:
    relay = start_relay()
    status, body = raw_post(
        relay.base_url, target, headers=bearer_headers(), body=message_body()
    )
    assert status == 404
    payload = json.loads(body.decode("utf-8"))
    assert payload == {
        "type": "error",
        "error": {"type": "not_found_error", "message": "not found"},
    }
    assert upstream.recorded() == []
    assert relay.usage()["requests"] == 0
    assert DUMMY_TOKEN.encode() not in body
    assert REAL_KEY.encode() not in body


def test_unsafe_target_is_rejected_before_auth(
    upstream: FakeUpstream, start_relay: RelayStarter
) -> None:
    relay = start_relay()
    status, body = raw_post(
        relay.base_url,
        "/v1/../../user/balance",
        headers={"Content-Type": "application/json"},
        body=message_body(),
    )
    assert status == 404  # 不是 401：路径校验先于鉴权
    assert json.loads(body)["error"]["type"] == "not_found_error"
    assert upstream.recorded() == []
    assert relay.usage()["requests"] == 0


def test_chunked_request_body_is_decoded_and_sent_with_content_length(
    upstream: FakeUpstream, start_relay: RelayStarter
) -> None:
    upstream.responder = json_responder(200, {"usage": {"input_tokens": 1, "output_tokens": 1}})
    relay = start_relay()
    parts = [
        b'{"model": "deepseek-v4-flash", ',
        b'"messages": [{"role": "user", "content": "chunked-',
        b'body-sentinel"}]}',
    ]
    expected = b"".join(parts)
    conn = http.client.HTTPConnection(relay.host, relay.port, timeout=10)
    try:
        conn.putrequest("POST", "/v1/messages?beta=true")
        conn.putheader("Authorization", f"Bearer {DUMMY_TOKEN}")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Transfer-Encoding", "chunked")
        conn.endheaders()
        for part in parts:
            conn.send(f"{len(part):X}\r\n".encode("ascii") + part + b"\r\n")
        conn.send(b"0\r\n\r\n")
        response = conn.getresponse()
        payload = response.read()
        assert response.status == 200
        assert json.loads(payload) == {"usage": {"input_tokens": 1, "output_tokens": 1}}
    finally:
        conn.close()

    recorded = upstream.recorded()
    assert len(recorded) == 1
    assert recorded[0].body == expected
    assert recorded[0].header("content-length") == str(len(expected))
    assert recorded[0].header("transfer-encoding") is None
    assert recorded[0].path == "/v1/messages?beta=true"


def test_request_body_cap_allows_exact_limit_and_rejects_oversized_length(
    upstream: FakeUpstream, start_relay: RelayStarter
) -> None:
    upstream.responder = json_responder(200, {"usage": {"input_tokens": 1, "output_tokens": 1}})
    body = b'{"x":1}'  # 7 bytes
    relay = start_relay(max_request_bytes=len(body))

    exact = relay.request("POST", "/v1/messages", headers=bearer_headers(), body=body)
    assert exact.status == 200
    assert len(upstream.recorded()) == 1

    # 只发送超过上限的 Content-Length 头，不发送 body：relay 必须在读取前就 413，不能阻塞/等待。
    conn = http.client.HTTPConnection(relay.host, relay.port, timeout=10)
    try:
        conn.putrequest("POST", "/v1/messages")
        conn.putheader("Authorization", f"Bearer {DUMMY_TOKEN}")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(len(body) + 1))
        conn.endheaders()
        response = conn.getresponse()
        payload = response.read()
        assert response.status == 413
    finally:
        conn.close()

    assert json.loads(payload) == {
        "type": "error",
        "error": {"type": "request_too_large", "message": "request body too large"},
    }
    assert response.getheader("Content-Type") == "application/json"
    assert DUMMY_TOKEN.encode() not in payload
    assert REAL_KEY.encode() not in payload
    assert len(upstream.recorded()) == 1
    state = relay.usage()
    assert state["requests"] == 1
    assert state["total_tokens"] == 2
    assert state["last_request_tokens"] == 2


def test_request_body_cap_rejects_oversized_chunked_body_before_reading_it(
    upstream: FakeUpstream, start_relay: RelayStarter
) -> None:
    relay = start_relay(max_request_bytes=64)
    conn = http.client.HTTPConnection(relay.host, relay.port, timeout=10)
    try:
        conn.putrequest("POST", "/v1/messages")
        conn.putheader("Authorization", f"Bearer {DUMMY_TOKEN}")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Transfer-Encoding", "chunked")
        conn.endheaders()
        conn.send(b"20\r\n" + b"x" * 32 + b"\r\n")  # 32 bytes，未超限
        conn.send(b"30\r\n")  # 声明 48 字节；32 + 48 > 64；不发送该块数据
        response = conn.getresponse()
        payload = response.read()
    finally:
        conn.close()

    assert response.status == 413
    assert json.loads(payload) == {
        "type": "error",
        "error": {"type": "request_too_large", "message": "request body too large"},
    }
    assert upstream.recorded() == []
    state = relay.usage()
    assert state["requests"] == 0
    assert state["total_tokens"] == 0


def test_upstream_error_status_and_body_pass_through(
    upstream: FakeUpstream, start_relay: RelayStarter
) -> None:
    error_payload = {
        "type": "error",
        "error": {"type": "invalid_request_error", "message": "bad request from upstream"},
    }
    upstream.responder = json_responder(400, error_payload, headers={"x-request-id": "err-1"})
    relay = start_relay()
    response = relay.request(
        "POST", "/v1/messages", headers=bearer_headers(), body=message_body()
    )
    assert response.status == 400
    assert response.json() == error_payload
    assert response.header("Content-Type") == "application/json"
    assert response.header("x-request-id") == "err-1"
    state = relay.usage()
    assert state["requests"] == 1
    assert state["total_tokens"] == 0
    assert state["last_request_tokens"] == 0


# --------------------------------------------------------------------------- usage accounting


@pytest.mark.parametrize(
    ("usage", "expected_total", "expected_by_kind"),
    [
        (
            {
                "input_tokens": 10,
                "output_tokens": 20,
                "cache_creation_input_tokens": 5,
                "cache_read_input_tokens": 7,
            },
            42,
            by_kind(
                input_tokens=10,
                output_tokens=20,
                cache_creation_input_tokens=5,
                cache_read_input_tokens=7,
            ),
        ),
        (
            {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
            30,
            by_kind(input_tokens=10, output_tokens=20),
        ),
        (
            {"prompt_tokens": 7, "completion_tokens": 3},
            10,
            by_kind(input_tokens=7, output_tokens=3),
        ),
        (
            {"total_tokens": 42},
            42,
            by_kind(unattributed_tokens=42),
        ),
        (
            {"prompt_tokens": 4, "completion_tokens": 1, "total_tokens": 9},
            9,
            by_kind(input_tokens=4, output_tokens=1, unattributed_tokens=4),
        ),
        (
            {"input_tokens": "bad", "output_tokens": -5, "total_tokens": "nope"},
            0,
            by_kind(),
        ),
        (
            {"input_tokens": 6.0, "output_tokens": 4.5},
            6,
            by_kind(input_tokens=6),
        ),
    ],
)
def test_non_streaming_usage_parsing(
    upstream: FakeUpstream,
    start_relay: RelayStarter,
    usage: dict[str, Any],
    expected_total: int,
    expected_by_kind: dict[str, int],
) -> None:
    payload = {"id": "msg_test", "type": "message", "usage": usage}
    upstream.responder = json_responder(200, payload)
    relay = start_relay()
    response = relay.request(
        "POST", "/v1/messages", headers=bearer_headers(), body=message_body(stream=False)
    )
    assert response.status == 200
    assert response.body == json.dumps(payload, ensure_ascii=False).encode("utf-8")
    assert response.header("Content-Type") == "application/json"
    state = relay.usage()
    assert state["max_tokens"] == 3_000_000
    assert state["total_tokens"] == expected_total
    assert state["last_request_tokens"] == expected_total
    assert state["requests"] == 1
    assert state["exhausted"] is False
    assert state["by_kind"] == expected_by_kind
    assert sum(state["by_kind"].values()) == expected_total


def test_streaming_sse_passthrough_and_usage_counted_once(
    upstream: FakeUpstream, start_relay: RelayStarter
) -> None:
    events = anthropic_stream_events(
        input_tokens=100,
        output_tokens=50,
        cache_creation=10,
        cache_read=20,
        text="中文流式内容",
    )
    stream = b"".join(events)

    def respond(handler: BaseHTTPRequestHandler, request: RecordedRequest) -> None:
        start_chunked_sse(handler)
        step = 11  # 故意切在 UTF-8 多字节字符和 SSE 行中间
        for offset in range(0, len(stream), step):
            write_chunk(handler, stream[offset : offset + step])
        end_chunked(handler)

    upstream.responder = respond
    relay = start_relay()
    response = relay.request(
        "POST",
        "/v1/messages?beta=true",
        headers=bearer_headers(),
        body=message_body(stream=True),
    )
    assert response.status == 200
    assert response.header("Content-Type") == "text/event-stream; charset=utf-8"
    assert response.body == stream  # 原样透传
    state = relay.usage()
    assert state["requests"] == 1
    # 100 输入 + 50 累计输出 + 10 缓存创建 + 20 缓存读取；message_start 的 output_tokens=1
    # 与 message_delta 的累计值不能分别相加。
    assert state["total_tokens"] == 180
    assert state["last_request_tokens"] == 180
    assert state["by_kind"] == by_kind(
        input_tokens=100,
        output_tokens=50,
        cache_creation_input_tokens=10,
        cache_read_input_tokens=20,
    )
    assert sum(state["by_kind"].values()) == 180
    assert state["exhausted"] is False


def test_openai_style_sse_usage_and_done_marker(
    upstream: FakeUpstream, start_relay: RelayStarter
) -> None:
    chunks = [
        b'data: {"id":"chatcmpl-1","choices":[{"index":0,"delta":{"content":"hi"}}]}\n\n',
        (
            b'data: {"id":"chatcmpl-1","choices":[],'
            b'"usage":{"prompt_tokens":5,"completion_tokens":6,"total_tokens":11}}\n\n'
        ),
        b"data: [DONE]\n\n",
    ]
    stream = b"".join(chunks)

    def respond(handler: BaseHTTPRequestHandler, request: RecordedRequest) -> None:
        start_chunked_sse(handler)
        for chunk in chunks:
            write_chunk(handler, chunk)
        end_chunked(handler)

    upstream.responder = respond
    relay = start_relay()
    response = relay.request(
        "POST", "/v1/messages", headers=bearer_headers(), body=message_body(stream=True)
    )
    assert response.status == 200
    assert response.body == stream
    state = relay.usage()
    assert state["requests"] == 1
    assert state["total_tokens"] == 11
    assert state["last_request_tokens"] == 11
    assert state["by_kind"] == by_kind(input_tokens=5, output_tokens=6)


def test_sse_forwards_first_event_before_upstream_finishes(
    upstream: FakeUpstream, start_relay: RelayStarter
) -> None:
    events = anthropic_stream_events(input_tokens=10, output_tokens=5)
    first_event = events[0]
    rest = b"".join(events[1:])
    release = threading.Event()

    def respond(handler: BaseHTTPRequestHandler, request: RecordedRequest) -> None:
        start_chunked_sse(handler)
        write_chunk(handler, first_event)
        release.wait(timeout=20)
        write_chunk(handler, rest)
        end_chunked(handler)

    upstream.responder = respond
    relay = start_relay()
    result: dict[str, Any] = {}
    first_received = threading.Event()

    def consume() -> None:
        conn = http.client.HTTPConnection(relay.host, relay.port, timeout=10)
        try:
            conn.request(
                "POST",
                "/v1/messages?beta=true",
                body=message_body(stream=True),
                headers=bearer_headers(),
            )
            response = conn.getresponse()
            result["status"] = response.status
            result["content_type"] = response.getheader("Content-Type")
            buffer = b""
            while b"\n\n" not in buffer:
                piece = response.read1(4096)
                if not piece:
                    break
                buffer += piece
            result["first"] = buffer
            first_received.set()
            result["rest"] = response.read()
        except Exception as exc:
            result["error"] = exc
            first_received.set()
        finally:
            conn.close()

    client = threading.Thread(target=consume, daemon=True)
    client.start()
    try:
        assert first_received.wait(timeout=10), (
            "relay buffered the SSE response; first event was not forwarded "
            "before upstream finished"
        )
        assert "error" not in result, result.get("error")
        assert result.get("status") == 200
        assert result.get("content_type") == "text/event-stream; charset=utf-8"
        assert b"message_start" in result["first"]
        assert b"message_delta" not in result["first"]
        assert not release.is_set()
    finally:
        release.set()
        client.join(timeout=10)
    assert not client.is_alive()
    assert "error" not in result, result.get("error")
    assert result["first"] + result["rest"] == first_event + rest
    state = relay.usage()
    assert state["requests"] == 1
    assert state["total_tokens"] == 15
    assert state["last_request_tokens"] == 15


def test_aborted_sse_client_still_counts_full_output(
    upstream: FakeUpstream, start_relay: RelayStarter
) -> None:
    first_event = anthropic_stream_events(input_tokens=10, output_tokens=1)[0]
    # 足够大的正文使 relay 向已断开的客户端写入时必然失败；随后才是多段 usage 与结束事件。
    filler = b"".join(
        sse_event(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "x" * 40_000},
            },
        )
        for _ in range(40)
    )
    tail = b"".join(
        [
            sse_event(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": None},
                    "usage": {"output_tokens": 400},
                },
            ),
            sse_event(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn"},
                    "usage": {"output_tokens": 1000},
                },
            ),
            sse_event("message_stop", {"type": "message_stop"}),
        ]
    )
    release = threading.Event()

    def respond(handler: BaseHTTPRequestHandler, request: RecordedRequest) -> None:
        start_chunked_sse(handler)
        write_chunk(handler, first_event)
        release.wait(timeout=20)
        try:
            for offset in range(0, len(filler), 32_768):
                write_chunk(handler, filler[offset : offset + 32_768])
            write_chunk(handler, tail)
            end_chunked(handler)
        except OSError:
            # 旧实现可能在中途关掉上游；测试断言会暴露其少计。
            pass

    upstream.responder = respond
    relay = start_relay()
    payload = message_body(stream=True)
    request_bytes = (
        "POST /v1/messages?beta=true HTTP/1.1\r\n"
        f"Host: {relay.host}:{relay.port}\r\n"
        f"Authorization: Bearer {DUMMY_TOKEN}\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(payload)}\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode("ascii") + payload

    sock = socket.create_connection((relay.host, relay.port), timeout=10)
    received = bytearray()
    try:
        sock.sendall(request_bytes)
        while True:
            if b"event: message_start" in received:
                after_start = received.split(b"event: message_start", 1)[1]
                if b"\n\n" in after_start:
                    break
            piece = sock.recv(4096)
            if not piece:
                break
            received.extend(piece)
        # 用 RST 关闭客户端，确保 relay 后续向客户端写入会失败（而不是被内核缓冲吸收）。
        try:
            linger = struct.pack("hh", 1, 0) if os.name == "nt" else struct.pack("ii", 1, 0)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
        except OSError:
            pass
    finally:
        sock.close()
        release.set()

    assert b"event: message_start" in received, f"no first SSE event: {bytes(received)[:500]!r}"
    # 等 relay 排空上游并只提交一次 usage；旧实现会在写客户端失败时提前提交（约 11）。
    deadline = time.monotonic() + 10
    state = relay.usage()
    while time.monotonic() < deadline and state["last_request_tokens"] == 0:
        time.sleep(0.02)
        state = relay.usage()
    assert state["requests"] == 1
    assert state["total_tokens"] == 1010
    assert state["last_request_tokens"] == 1010
    assert state["by_kind"] == by_kind(input_tokens=10, output_tokens=1000)


def test_malformed_sse_usage_records_zero_and_later_requests_continue(
    upstream: FakeUpstream, start_relay: RelayStarter
) -> None:
    malformed = (
        b"event: message_start\n"
        b"data: {not valid json\n\n"
        b"event: message_delta\n"
        b'data: {"type":"message_delta","usage":{"input_tokens":"oops","output_tokens":-3}}\n\n'
        b"event: message_stop\n"
        b'data: {"type":"message_stop"}\n\n'
    )

    def respond(handler: BaseHTTPRequestHandler, request: RecordedRequest) -> None:
        start_chunked_sse(handler)
        write_chunk(handler, malformed)
        end_chunked(handler)

    upstream.responder = respond
    relay = start_relay()
    response = relay.request(
        "POST", "/v1/messages", headers=bearer_headers(), body=message_body(stream=True)
    )
    assert response.status == 200
    assert response.body == malformed
    state = relay.usage()
    assert state["requests"] == 1
    assert state["total_tokens"] == 0
    assert state["last_request_tokens"] == 0
    assert state["exhausted"] is False

    upstream.responder = json_responder(200, {"usage": {"input_tokens": 4, "output_tokens": 5}})
    follow_up = relay.request(
        "POST", "/v1/messages", headers=bearer_headers(), body=message_body()
    )
    assert follow_up.status == 200
    state = relay.usage()
    assert state["requests"] == 2
    assert state["total_tokens"] == 9
    assert state["last_request_tokens"] == 9


def test_malformed_non_streaming_json_is_forwarded_and_counts_zero(
    upstream: FakeUpstream, start_relay: RelayStarter
) -> None:
    broken = b'{"id":"msg_broken","usage":{'
    upstream.responder = raw_responder(200, broken)
    relay = start_relay()
    response = relay.request(
        "POST", "/v1/messages", headers=bearer_headers(), body=message_body()
    )
    assert response.status == 200
    assert response.header("Content-Type") == "application/json"
    assert response.body == broken
    state = relay.usage()
    assert state["requests"] == 1
    assert state["total_tokens"] == 0
    assert state["last_request_tokens"] == 0
    assert state["exhausted"] is False


# --------------------------------------------------------------------------- budget


def test_budget_rejects_after_exact_threshold_with_anthropic_error(
    upstream: FakeUpstream, start_relay: RelayStarter
) -> None:
    upstream.responder = json_responder(200, {"usage": {"input_tokens": 6, "output_tokens": 4}})
    relay = start_relay(max_tokens=20)

    first = relay.request("POST", "/v1/messages", headers=bearer_headers(), body=message_body())
    assert first.status == 200
    state = relay.usage()
    assert state == {
        "max_tokens": 20,
        "total_tokens": 10,
        "requests": 1,
        "exhausted": False,
        "last_request_tokens": 10,
        "by_kind": by_kind(input_tokens=6, output_tokens=4),
    }

    second = relay.request("POST", "/v1/messages", headers=bearer_headers(), body=message_body())
    assert second.status == 200
    state = relay.usage()
    assert state["total_tokens"] == 20
    assert state["requests"] == 2
    assert state["exhausted"] is True
    assert state["last_request_tokens"] == 10

    blocked = relay.request(
        "POST", "/v1/messages?beta=true", headers=bearer_headers(), body=message_body()
    )
    assert blocked.status == 429
    assert blocked.header("Content-Type") == "application/json"
    assert blocked.json() == {
        "type": "error",
        "error": {"type": "rate_limit_error", "message": "token budget exhausted"},
    }
    assert DUMMY_TOKEN.encode() not in blocked.body
    assert REAL_KEY.encode() not in blocked.body
    assert len(upstream.recorded()) == 2
    state = relay.usage()
    assert state["requests"] == 2
    assert state["last_request_tokens"] == 10

    # 鉴权优先于预算：无效鉴权仍然 401，不暴露预算状态。
    unauthorized = relay.request(
        "POST",
        "/v1/messages",
        headers={"Content-Type": "application/json", "Authorization": "Bearer wrong"},
        body=message_body(),
    )
    assert unauthorized.status == 401
    assert unauthorized.json()["error"]["type"] == "authentication_error"
    assert len(upstream.recorded()) == 2
    assert relay.usage()["requests"] == 2


def test_budget_overshoot_keeps_actual_usage_and_blocks_next(
    upstream: FakeUpstream, start_relay: RelayStarter
) -> None:
    upstream.responder = json_responder(200, {"usage": {"input_tokens": 8, "output_tokens": 7}})
    relay = start_relay(max_tokens=10)

    first = relay.request("POST", "/v1/messages", headers=bearer_headers(), body=message_body())
    assert first.status == 200
    state = relay.usage()
    assert state["total_tokens"] == 15  # 实际用量不截断到 max_tokens
    assert state["requests"] == 1
    assert state["exhausted"] is True
    assert state["last_request_tokens"] == 15

    blocked = relay.request("POST", "/v1/messages", headers=bearer_headers(), body=message_body())
    assert blocked.status == 429
    assert blocked.json()["error"]["message"] == "token budget exhausted"
    assert len(upstream.recorded()) == 1
    state = relay.usage()
    assert state["total_tokens"] == 15
    assert state["requests"] == 1
    assert state["last_request_tokens"] == 15


def test_concurrent_requests_are_all_accounted(
    upstream: FakeUpstream, start_relay: RelayStarter
) -> None:
    call_count = 12
    upstream.responder = delayed_json_responder(
        {"usage": {"input_tokens": 6, "output_tokens": 4}}, delay=0.05
    )
    relay = start_relay(max_tokens=1000)
    barrier = threading.Barrier(call_count)
    statuses: list[int | None] = [None] * call_count
    errors: list[Exception] = []

    def worker(index: int) -> None:
        try:
            barrier.wait(timeout=5)
            response = relay.request(
                "POST", "/v1/messages", headers=bearer_headers(), body=message_body()
            )
            statuses[index] = response.status
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(call_count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    assert errors == []
    assert all(not thread.is_alive() for thread in threads)
    assert statuses == [200] * call_count
    state = relay.usage()
    assert state["requests"] == call_count
    assert state["total_tokens"] == 120
    assert state["last_request_tokens"] == 10
    assert state["by_kind"] == by_kind(input_tokens=72, output_tokens=48)
    assert state["exhausted"] is False


def test_concurrent_requests_are_serialized_without_budget_overshoot(
    upstream: FakeUpstream, start_relay: RelayStarter
) -> None:
    call_count = 8
    upstream.responder = delayed_json_responder(
        {"usage": {"input_tokens": 30, "output_tokens": 20}}, delay=0.03
    )
    relay = start_relay(max_tokens=100)
    barrier = threading.Barrier(call_count)
    statuses: list[int | None] = [None] * call_count
    errors: list[Exception] = []
    observed_totals: list[int] = []
    stop_monitor = threading.Event()

    def worker(index: int) -> None:
        try:
            barrier.wait(timeout=5)
            response = relay.request(
                "POST", "/v1/messages", headers=bearer_headers(), body=message_body()
            )
            statuses[index] = response.status
            if response.status == 429:
                assert response.json() == {
                    "type": "error",
                    "error": {"type": "rate_limit_error", "message": "token budget exhausted"},
                }
        except Exception as exc:
            errors.append(exc)

    def monitor() -> None:
        while not stop_monitor.is_set():
            try:
                observed_totals.append(int(relay.usage()["total_tokens"]))
            except Exception:
                return
            time.sleep(0.005)

    watched = threading.Thread(target=monitor, daemon=True)
    watched.start()
    threads = [threading.Thread(target=worker, args=(index,)) for index in range(call_count)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
    finally:
        stop_monitor.set()
        watched.join(timeout=5)

    assert errors == []
    assert all(not thread.is_alive() for thread in threads)
    assert statuses.count(200) == 2
    assert statuses.count(429) == 6
    assert max(observed_totals, default=0) <= 100
    state = relay.usage()
    assert state["requests"] == 2
    assert state["total_tokens"] == 100
    assert state["last_request_tokens"] == 50
    assert state["exhausted"] is True
    assert state["by_kind"] == by_kind(input_tokens=60, output_tokens=40)
    assert len(upstream.recorded()) == 2


# --------------------------------------------------------------------------- upstream failures


def test_upstream_closed_connection_returns_502_without_leaking_key(
    upstream: FakeUpstream, start_relay: RelayStarter
) -> None:
    def close_without_response(handler: BaseHTTPRequestHandler, request: RecordedRequest) -> None:
        handler.close_connection = True

    upstream.responder = close_without_response
    relay = start_relay()
    response = relay.request(
        "POST", "/v1/messages", headers=bearer_headers(), body=message_body()
    )
    assert response.status == 502
    payload = response.json()
    assert payload["type"] == "error"
    assert payload["error"]["type"] == "api_error"
    assert REAL_KEY.encode() not in response.body
    assert DUMMY_TOKEN.encode() not in response.body
    state = relay.usage()
    assert state["requests"] == 1
    assert state["total_tokens"] == 0
    assert state["last_request_tokens"] == 0
    assert len(upstream.recorded()) == 1


def test_upstream_timeout_returns_504(
    upstream: FakeUpstream, start_relay: RelayStarter
) -> None:
    upstream.responder = delayed_json_responder({"usage": {"input_tokens": 1}}, delay=1.0)
    relay = start_relay(upstream_timeout=0.2)
    response = relay.request(
        "POST", "/v1/messages", headers=bearer_headers(), body=message_body()
    )
    assert response.status == 504
    payload = response.json()
    assert payload["type"] == "error"
    assert payload["error"]["type"] == "api_error"
    assert REAL_KEY.encode() not in response.body
    assert DUMMY_TOKEN.encode() not in response.body
    state = relay.usage()
    assert state["requests"] == 1
    assert state["total_tokens"] == 0
    assert len(upstream.recorded()) == 1


# ------------------------------------------------------------------- module entrypoint / logging


def test_module_entrypoint_serves_and_never_logs_secrets(
    upstream: FakeUpstream,
) -> None:
    upstream.responder = json_responder(
        200, {"id": "msg_subprocess", "usage": {"input_tokens": 7, "output_tokens": 3}}
    )
    env = os.environ.copy()
    env.update(
        {
            "RELAY_UPSTREAM_BASE_URL": upstream.url,
            "RELAY_API_KEY": REAL_KEY,
            "RELAY_DUMMY_TOKEN": DUMMY_TOKEN,
            "RELAY_MAX_TOKENS": "100",
            "RELAY_HOST": "127.0.0.1",
            "RELAY_PORT": "0",
            "RELAY_UPSTREAM_TIMEOUT": "10",
        }
    )
    proc = subprocess.Popen(
        [sys.executable, "-m", "briefing.relay"],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    stderr_lines: list[str] = []
    port_box: list[int] = []

    def read_stderr() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            stderr_lines.append(line)
            if not port_box:
                match = re.search(r"relay listening on (\S+):(\d+)", line)
                if match:
                    port_box.append(int(match.group(2)))

    reader = threading.Thread(target=read_stderr, daemon=True)
    reader.start()
    try:
        deadline = time.monotonic() + 15
        while not port_box and time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            time.sleep(0.02)
        if not port_box:
            reader.join(timeout=2)
            pytest.fail(f"relay module did not start; stderr={''.join(stderr_lines)!r}")
        assert proc.poll() is None

        base_url = f"http://127.0.0.1:{port_box[0]}"
        health = http_request(base_url, "GET", "/healthz")
        assert health.status == 200
        assert health.json() == {"ok": True}

        response = http_request(
            base_url,
            "POST",
            "/v1/messages?beta=true",
            headers=bearer_headers(),
            body=message_body(),
        )
        assert response.status == 200
        assert response.json() == {
            "id": "msg_subprocess",
            "usage": {"input_tokens": 7, "output_tokens": 3},
        }

        rejected = http_request(
            base_url,
            "POST",
            "/v1/messages",
            headers={"Authorization": "Bearer wrong", "Content-Type": "application/json"},
            body=message_body(),
        )
        assert rejected.status == 401

        usage = http_request(base_url, "GET", "/usage").json()
        assert usage["requests"] == 1
        assert usage["total_tokens"] == 10
        assert usage["last_request_tokens"] == 10
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)
        reader.join(timeout=5)

    stdout_text = proc.stdout.read() if proc.stdout is not None else ""
    stderr_text = "".join(stderr_lines)
    combined = stdout_text + stderr_text
    assert "relay listening on" in stderr_text
    assert REAL_KEY not in combined
    assert DUMMY_TOKEN not in combined
    assert BODY_SENTINEL not in combined
    assert "Traceback" not in combined
