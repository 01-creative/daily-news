"""状态存储：GitHub Contents API 读写 ``automation-state`` 分支上的 ``state.json``。

约定与边界：
- 状态只记录最近的失败报告（``failed_reports``，键为 ``report_id``），供 plan 判断
  某期是否应跳过；格式为 ``{"version": 1, "failed_reports": {...}}``。
- 读取时 404（分支或文件不存在）视为空状态；其它 HTTP 错误、网络错误、非法 JSON 或
  结构不符都抛 ``StateError``，避免 plan 误以为没有失败记录。
- 写入前总是重新读取并合并（不缓存旧内容）；``record_failure`` 以本次 ``failed_at``
  （默认当前 UTC 时间）为基准清理超过 30 天的旧记录，无法解析时间的记录保留。
- 分支不存在时先通过 Git refs API 从 ``main`` 创建分支，再 PUT 文件。
- 所有错误信息都不包含 token（响应体若回显 token 也会被抹掉）。
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import requests

_BASE_BRANCH = "main"
_STATE_VERSION = 1
_RETENTION = timedelta(days=30)
_WRITE_RETRY_STATUSES = frozenset({404, 409, 422})
_MAX_DETAIL_CHARS = 300
_USER_AGENT = "daily-news-briefing"


class StateError(RuntimeError):
    """状态读写失败；错误信息不含 token。"""


def _empty_state() -> dict[str, Any]:
    return {"version": _STATE_VERSION, "failed_reports": {}}


def _status(response: Any) -> int:
    try:
        return int(getattr(response, "status_code", 0))
    except (TypeError, ValueError):
        return 0


def _json_or_none(response: Any) -> Any:
    try:
        return response.json()
    except Exception:
        return None


def _require_text(name: str, value: object) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} 必须是非空字符串")


def _as_utc(value: datetime) -> datetime:
    """把 aware datetime 转为 UTC；naive datetime 视为 UTC。"""
    if not isinstance(value, datetime):
        raise TypeError("failed_at 必须是 datetime 或 None")
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _parse_failed_at(value: Any) -> datetime | None:
    """解析已存储的 failed_at；无法解析返回 None（该记录不会被清理）。"""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _prune_failures(entries: Mapping[str, Any], reference: datetime) -> dict[str, Any]:
    """保留不早于 ``reference - 30 天`` 的记录；时间不可解析的记录保留。"""
    cutoff = reference - _RETENTION
    kept: dict[str, Any] = {}
    for report_id, entry in entries.items():
        failed_at = (
            _parse_failed_at(entry.get("failed_at")) if isinstance(entry, Mapping) else None
        )
        if failed_at is not None and failed_at < cutoff:
            continue
        kept[report_id] = dict(entry) if isinstance(entry, Mapping) else entry
    return kept


@dataclass
class StateStore:
    """基于 GitHub Contents API 的状态存储。

    ``session`` 可注入（测试用 fake 或自定义 ``requests.Session``）；为空时每次调用
    临时创建并关闭一个 ``requests.Session``。``token`` 为空时不发送 Authorization
    头（只读场景可匿名读公开仓库）。
    """

    repo: str
    token: str
    branch: str = "automation-state"
    path: str = "state.json"
    api_base: str = "https://api.github.com"
    timeout: float = 30
    session: requests.Session | None = None

    # -- public API ---------------------------------------------------------

    def load(self) -> dict[str, Any]:
        """读取状态；分支或文件不存在返回空状态，其他失败抛 ``StateError``。"""
        with self._client() as session:
            state, _ = self._load_raw(session)
            return state

    def record_failure(
        self,
        report_id: str,
        *,
        report_type: str,
        publish_date: str,
        stage: str,
        reason: str,
        workflow_run_url: str | None = None,
        failed_at: datetime | None = None,
    ) -> dict[str, Any]:
        """写入/覆盖一条失败记录，返回写入后的完整状态。

        写入前重新读取并与现有记录合并；``failed_at`` 默认当前 UTC 时间（naive
        datetime 按 UTC 处理），同时作为清理 30 天前旧记录的基准。
        """
        _require_text("report_id", report_id)
        _require_text("report_type", report_type)
        _require_text("publish_date", publish_date)
        _require_text("stage", stage)
        _require_text("reason", reason)
        if workflow_run_url is not None:
            _require_text("workflow_run_url", workflow_run_url)

        reference = _as_utc(failed_at) if failed_at is not None else datetime.now(UTC)
        entry: dict[str, Any] = {
            "report_id": report_id,
            "report_type": report_type,
            "publish_date": publish_date,
            "stage": stage,
            "reason": reason,
            "failed_at": reference.isoformat(),
        }
        if workflow_run_url is not None:
            entry["workflow_run_url"] = workflow_run_url
        commit_message = f"chore(state): record failure {report_id} at stage {stage}"

        def apply(state: dict[str, Any]) -> dict[str, Any]:
            entries = _prune_failures(state["failed_reports"], reference)
            entries[report_id] = dict(entry)
            updated = dict(state)
            updated["failed_reports"] = entries
            return updated

        return self._write(apply, commit_message)

    def clear_failure(self, report_id: str) -> dict[str, Any]:
        """删除指定失败记录并返回新状态；记录或文件不存在时不写入、不报错。"""
        _require_text("report_id", report_id)
        commit_message = f"chore(state): clear failure {report_id}"
        with self._client() as session:
            for attempt in (0, 1):
                state, sha = self._load_raw(session)
                if report_id not in state["failed_reports"]:
                    return state
                entries = dict(state["failed_reports"])
                entries.pop(report_id)
                updated = dict(state)
                updated["failed_reports"] = entries
                response = self._put_state(session, updated, sha=sha, message=commit_message)
                status = _status(response)
                if status in (200, 201):
                    return updated
                if attempt == 0 and status in _WRITE_RETRY_STATUSES:
                    continue
                raise self._fail("PUT", self._contents_url(), response)
        raise StateError("清除失败记录失败：重试后仍未成功")  # pragma: no cover

    # -- writes -------------------------------------------------------------

    def _write(
        self,
        mutate: Callable[[dict[str, Any]], dict[str, Any]],
        message: str,
    ) -> dict[str, Any]:
        with self._client() as session:
            for attempt in (0, 1):
                state, sha = self._load_raw(session)
                updated = mutate(state)
                response = self._put_state(session, updated, sha=sha, message=message)
                status = _status(response)
                if status in (200, 201):
                    return updated
                # 并发写入（sha 冲突）或分支/文件在读写之间变化：重读合并后重试一次。
                if attempt == 0 and status in _WRITE_RETRY_STATUSES:
                    continue
                raise self._fail("PUT", self._contents_url(), response)
        raise StateError("写入 state.json 失败：重试后仍未成功")  # pragma: no cover

    def _put_state(
        self,
        session: requests.Session,
        state: Mapping[str, Any],
        *,
        sha: str | None,
        message: str,
    ) -> Any:
        if sha is None:
            # 文件不存在：可能是分支不存在，也可能只是缺少 state.json；先确保分支存在。
            self._ensure_branch(session)
        body: dict[str, Any] = {
            "message": message,
            "content": base64.b64encode(self._serialize_state(state)).decode("ascii"),
            "branch": self.branch,
        }
        if sha is not None:
            body["sha"] = sha
        return self._send(session, "PUT", self._contents_url(), json_body=body)

    def _serialize_state(self, state: Mapping[str, Any]) -> bytes:
        try:
            text = json.dumps(
                state,
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
                allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise StateError(f"state 无法序列化为 JSON：{exc}") from None
        return (text + "\n").encode("utf-8")

    def _ensure_branch(self, session: requests.Session) -> None:
        branch_url = self._ref_url(self.branch)
        response = self._send(session, "GET", branch_url)
        status = _status(response)
        if status == 200:
            return
        if status != 404:
            raise self._fail("GET", branch_url, response)

        main_url = self._ref_url(_BASE_BRANCH)
        main_response = self._send(session, "GET", main_url)
        main_status = _status(main_response)
        if main_status != 200:
            raise StateError(
                f"创建状态分支 {self.branch!r} 失败：无法读取 {_BASE_BRANCH!r} 分支"
                f"（HTTP {main_status}）{self._response_detail(main_response)}"
            )
        main_payload = _json_or_none(main_response)
        main_sha: str | None = None
        if isinstance(main_payload, Mapping):
            obj = main_payload.get("object")
            if isinstance(obj, Mapping) and isinstance(obj.get("sha"), str):
                main_sha = obj["sha"]
        if not main_sha:
            raise StateError(
                f"创建状态分支 {self.branch!r} 失败：{_BASE_BRANCH} 分支响应缺少 object.sha"
            )

        create_url = f"{self._api_root}/repos/{self.repo}/git/refs"
        create_response = self._send(
            session,
            "POST",
            create_url,
            json_body={"ref": f"refs/heads/{self.branch}", "sha": main_sha},
        )
        create_status = _status(create_response)
        if create_status in (200, 201):
            return
        if create_status == 422:
            # 并发场景：另一个运行已创建同名分支；再查一次 ref，存在即视为成功。
            recheck = self._send(session, "GET", branch_url)
            if _status(recheck) == 200:
                return
        raise self._fail("POST", create_url, create_response)

    # -- reads --------------------------------------------------------------

    def _load_raw(self, session: requests.Session) -> tuple[dict[str, Any], str | None]:
        url = self._contents_url()
        response = self._send(session, "GET", url, params={"ref": self.branch})
        status = _status(response)
        if status == 404:
            return _empty_state(), None
        if status != 200:
            raise self._fail("GET", url, response)

        payload = _json_or_none(response)
        if not isinstance(payload, Mapping):
            raise StateError(
                f"读取 state.json 失败：content 响应不是 JSON 对象（GET {self._scrub(url)}）"
            )
        sha = payload.get("sha")
        content = payload.get("content")
        encoding = payload.get("encoding")
        if not isinstance(sha, str) or not sha:
            raise StateError(f"读取 state.json 失败：响应缺少文件 sha（GET {self._scrub(url)}）")
        if encoding != "base64" or not isinstance(content, str):
            raise StateError(
                f"读取 state.json 失败：不支持的 content 编码 {encoding!r}"
                f"（GET {self._scrub(url)}）"
            )
        try:
            raw = base64.b64decode(content, validate=False)
        except (binascii.Error, ValueError) as exc:
            raise StateError(f"读取 state.json 失败：base64 内容无法解码（{exc}）") from None
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise StateError("state.json 不是合法的 UTF-8 文本") from None
        try:
            document = json.loads(text)
        except json.JSONDecodeError as exc:
            raise StateError(
                f"state.json 不是合法 JSON：{exc.msg}（第 {exc.lineno} 行）"
            ) from None
        return self._normalize_state(document), sha

    def _normalize_state(self, document: Any) -> dict[str, Any]:
        if not isinstance(document, Mapping):
            raise StateError("state.json 顶层必须是 JSON 对象")
        version = document.get("version")
        if type(version) is not int or version != _STATE_VERSION:
            raise StateError(
                f"state.json version 必须为整数 {_STATE_VERSION}（实际为 {version!r}）"
            )
        failed = document.get("failed_reports")
        if not isinstance(failed, Mapping):
            raise StateError("state.json 的 failed_reports 必须是 JSON 对象")
        entries: dict[str, Any] = {}
        for report_id, entry in failed.items():
            if not isinstance(report_id, str) or not report_id:
                raise StateError("state.json 的 failed_reports 键必须是非空字符串")
            if not isinstance(entry, Mapping):
                raise StateError(
                    f"state.json 的 failed_reports[{report_id!r}] 必须是 JSON 对象"
                )
            entries[report_id] = dict(entry)
        state = {
            key: value
            for key, value in document.items()
            if key not in ("version", "failed_reports")
        }
        state["version"] = _STATE_VERSION
        state["failed_reports"] = entries
        return state

    # -- HTTP plumbing ------------------------------------------------------

    @property
    def _api_root(self) -> str:
        return self.api_base.rstrip("/")

    def _contents_url(self) -> str:
        return (
            f"{self._api_root}/repos/{self.repo}/contents/{quote(self.path.lstrip('/'), safe='/')}"
        )

    def _ref_url(self, branch: str) -> str:
        return f"{self._api_root}/repos/{self.repo}/git/ref/heads/{quote(branch, safe='/')}"

    def _headers(self, *, has_json_body: bool) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": _USER_AGENT,
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if has_json_body:
            headers["Content-Type"] = "application/json"
        return headers

    @contextmanager
    def _client(self) -> Iterator[requests.Session]:
        if self.session is not None:
            yield self.session
        else:
            with requests.Session() as session:
                yield session

    def _send(
        self,
        session: requests.Session,
        method: str,
        url: str,
        *,
        params: Mapping[str, str] | None = None,
        json_body: Mapping[str, Any] | None = None,
    ) -> Any:
        kwargs: dict[str, Any] = {
            "headers": self._headers(has_json_body=json_body is not None),
            "timeout": self.timeout,
        }
        if params is not None:
            kwargs["params"] = dict(params)
        if json_body is not None:
            kwargs["json"] = dict(json_body)
        try:
            if method == "GET":
                return session.get(url, **kwargs)
            if method == "PUT":
                return session.put(url, **kwargs)
            if method == "POST":
                return session.post(url, **kwargs)
        except Exception as exc:
            # requests 传输异常，或注入的 fake session 抛出的模拟网络错误；
            # 消息与异常链都经过脱敏/抑制，不泄漏 token。
            raise StateError(
                f"GitHub API {method} {self._scrub(url)} 网络失败："
                f"{type(exc).__name__}: {self._brief(str(exc))}"
            ) from None
        raise StateError(f"不支持的 HTTP 方法：{method}")

    def _fail(self, method: str, url: str, response: Any) -> StateError:
        return StateError(
            f"GitHub API {method} {self._scrub(url)} 返回 HTTP {_status(response)}"
            f"{self._response_detail(response)}"
        )

    def _response_detail(self, response: Any) -> str:
        message = ""
        payload = _json_or_none(response)
        if isinstance(payload, Mapping):
            raw = payload.get("message")
            if isinstance(raw, str) and raw.strip():
                message = raw
        if not message:
            text = getattr(response, "text", "")
            if isinstance(text, str) and text.strip():
                message = text
        if not message:
            return ""
        return f"：{self._brief(message)}"

    def _scrub(self, text: str) -> str:
        if self.token:
            return text.replace(self.token, "***")
        return text

    def _brief(self, text: str) -> str:
        collapsed = " ".join(self._scrub(text).split())
        if len(collapsed) > _MAX_DETAIL_CHARS:
            collapsed = collapsed[:_MAX_DETAIL_CHARS] + "…"
        return collapsed
