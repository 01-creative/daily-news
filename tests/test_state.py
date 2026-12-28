"""briefing.state 测试：用内存 fake 模拟 GitHub Contents/refs API，绝不联网。"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

import pytest
import requests

from briefing.state import StateError, StateStore

REPO = "acme/weekly"
TOKEN = "test-token-do-not-leak-123"
BASE = "https://api.github.com"
STATE_BRANCH = "automation-state"

CONTENTS_PATH = f"/repos/{REPO}/contents/state.json"
BRANCH_REF_PATH = f"/repos/{REPO}/git/ref/heads/{STATE_BRANCH}"
MAIN_REF_PATH = f"/repos/{REPO}/git/ref/heads/main"
REFS_PATH = f"/repos/{REPO}/git/refs"


@dataclass
class FakeResponse:
    status_code: int
    payload: Any = None
    text: str = ""

    def json(self) -> Any:
        if self.payload is None:
            raise ValueError("response has no JSON body")
        return self.payload


@dataclass
class Call:
    method: str
    url: str
    params: dict[str, Any] | None
    json_body: Any
    headers: dict[str, str]
    timeout: float | None


@dataclass
class FakeGitHub:
    """极简 GitHub Contents + Git refs 内存实现，带请求记录与故障注入。"""

    branch_exists: bool = True
    main_sha: str = "main-commit-sha"
    raw_state: str | None = None
    calls: list[Call] = field(default_factory=list)
    files: dict[str, bytes] = field(default_factory=dict)
    file_sha: str = ""
    _sha_counter: int = 0
    _overrides: list[tuple[str, str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.raw_state is not None:
            self.files["state.json"] = self.raw_state.encode("utf-8")
            self._sha_counter = 1
            self.file_sha = "sha-1"

    # -- test helpers -------------------------------------------------------

    def override(self, method: str, suffix: str, outcome: Any) -> None:
        """下一次匹配 method+URL 后缀的请求返回 outcome（响应/异常/可调用）。"""
        self._overrides.append((method, suffix, outcome))

    def persisted_state(self) -> dict[str, Any]:
        return json.loads(self.files["state.json"].decode("utf-8"))

    def replace_state(self, entries: dict[str, Any]) -> None:
        """模拟另一写者直接更新状态文件并推进 sha。"""
        doc = {"version": 1, "failed_reports": entries}
        self.files["state.json"] = json.dumps(doc, ensure_ascii=False).encode("utf-8")
        self._sha_counter += 1
        self.file_sha = f"sha-{self._sha_counter}"

    # -- requests.Session duck-typing --------------------------------------

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        return self._handle("GET", url, kwargs, None)

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        return self._handle("POST", url, kwargs, kwargs.get("json"))

    def put(self, url: str, **kwargs: Any) -> FakeResponse:
        return self._handle("PUT", url, kwargs, kwargs.get("json"))

    def _handle(
        self, method: str, url: str, kwargs: dict[str, Any], json_body: Any
    ) -> FakeResponse:
        self.calls.append(
            Call(
                method=method,
                url=url,
                params=kwargs.get("params"),
                json_body=json_body,
                headers=dict(kwargs.get("headers", {})),
                timeout=kwargs.get("timeout"),
            )
        )
        for index, (override_method, suffix, outcome) in enumerate(self._overrides):
            if override_method == method and url.endswith(suffix):
                self._overrides.pop(index)
                if isinstance(outcome, BaseException):
                    raise outcome
                if callable(outcome):
                    outcome = outcome(self)
                if isinstance(outcome, BaseException):
                    raise outcome
                return outcome
        return self._default(method, url, kwargs)

    def _default(self, method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse:
        path = urlsplit(url).path
        if method == "GET" and path == CONTENTS_PATH:
            params = kwargs.get("params") or {}
            if params.get("ref") != STATE_BRANCH:
                return FakeResponse(404, {"message": "No commit found for the ref"})
            return self._get_contents()
        if method == "PUT" and path == CONTENTS_PATH:
            return self._put_contents(kwargs.get("json") or {})
        if method == "GET" and path == MAIN_REF_PATH:
            return FakeResponse(
                200, {"ref": "refs/heads/main", "object": {"sha": self.main_sha}}
            )
        if method == "GET" and path == BRANCH_REF_PATH:
            if self.branch_exists:
                return FakeResponse(
                    200,
                    {"ref": f"refs/heads/{STATE_BRANCH}", "object": {"sha": self.main_sha}},
                )
            return FakeResponse(404, {"message": "Not Found"})
        if method == "POST" and path == REFS_PATH:
            body = kwargs.get("json") or {}
            if body.get("ref") != f"refs/heads/{STATE_BRANCH}":
                return FakeResponse(422, {"message": "invalid ref"})
            if self.branch_exists:
                return FakeResponse(422, {"message": "Reference already exists"})
            if body.get("sha") != self.main_sha:
                return FakeResponse(422, {"message": "sha does not match main"})
            self.branch_exists = True
            return FakeResponse(201, {"ref": body["ref"], "object": {"sha": body["sha"]}})
        return FakeResponse(404, {"message": "Not Found"})

    def _get_contents(self) -> FakeResponse:
        if not self.branch_exists or "state.json" not in self.files:
            return FakeResponse(404, {"message": "Not Found"})
        encoded = base64.b64encode(self.files["state.json"]).decode("ascii")
        # GitHub 的 content 字段会带换行；store 必须能正确解码。
        wrapped = "\n".join(encoded[i : i + 60] for i in range(0, len(encoded), 60)) + "\n"
        return FakeResponse(
            200,
            {
                "type": "file",
                "encoding": "base64",
                "path": "state.json",
                "sha": self.file_sha,
                "content": wrapped,
            },
        )

    def _put_contents(self, body: dict[str, Any]) -> FakeResponse:
        if not self.branch_exists:
            return FakeResponse(404, {"message": "No commit found for the ref"})
        if "state.json" in self.files:
            if body.get("sha") != self.file_sha:
                return FakeResponse(409, {"message": "state.json does not match sha"})
            created = False
        else:
            if body.get("sha") is not None:
                return FakeResponse(422, {"message": "sha is not valid"})
            created = True
        if body.get("branch") != STATE_BRANCH:
            return FakeResponse(422, {"message": "branch mismatch"})
        if not isinstance(body.get("message"), str) or not body["message"]:
            return FakeResponse(422, {"message": "commit message required"})
        content = body.get("content")
        if not isinstance(content, str):
            return FakeResponse(422, {"message": "content required"})
        try:
            data = base64.b64decode(content)
            json.loads(data.decode("utf-8"))
        except Exception:
            return FakeResponse(422, {"message": "invalid content"})
        self.files["state.json"] = data
        self._sha_counter += 1
        self.file_sha = f"sha-{self._sha_counter}"
        return FakeResponse(201 if created else 200, {"content": {"sha": self.file_sha}})


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_store(fake: FakeGitHub, **overrides: Any) -> StateStore:
    args: dict[str, Any] = {"repo": REPO, "token": TOKEN, "session": fake, "timeout": 7.5}
    args.update(overrides)
    return StateStore(**args)


def method_paths(fake: FakeGitHub) -> list[tuple[str, str]]:
    return [(call.method, urlsplit(call.url).path) for call in fake.calls]


def make_entry(report_id: str, failed_at: datetime, **overrides: Any) -> dict[str, Any]:
    report_type, _, publish_date = report_id.partition(":")
    entry = {
        "report_id": report_id,
        "report_type": report_type or "weekly",
        "publish_date": publish_date or "2027-01-02",
        "stage": "generate",
        "reason": "boom",
        "failed_at": failed_at.isoformat(),
    }
    entry.update(overrides)
    return entry


def state_doc(entries: dict[str, Any]) -> str:
    return json.dumps({"version": 1, "failed_reports": entries}, ensure_ascii=False)


def decode_put(fake: FakeGitHub, call_index: int = -1) -> dict[str, Any]:
    body = fake.calls[call_index].json_body
    return json.loads(base64.b64decode(body["content"]).decode("utf-8"))


# ---------------------------------------------------------------------------
# load
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("branch_exists", [False, True])
def test_load_missing_branch_or_file_is_empty_and_does_not_create_branch(
    branch_exists: bool,
) -> None:
    fake = FakeGitHub(branch_exists=branch_exists)
    store = make_store(fake)

    assert store.load() == {"version": 1, "failed_reports": {}}

    assert method_paths(fake) == [("GET", CONTENTS_PATH)]
    assert fake.calls[0].params == {"ref": STATE_BRANCH}
    assert fake.branch_exists == branch_exists  # 读取不创建分支/文件
    assert "state.json" not in fake.files


def test_load_reads_existing_state_with_auth_headers_and_query() -> None:
    failures = {
        "weekly:2027-01-02": make_entry(
            "weekly:2027-01-02",
            datetime(2027, 1, 2, 6, 5, tzinfo=UTC),
            stage="publish",
            reason="feishu failed",
            workflow_run_url="https://github.com/acme/weekly/actions/runs/1",
        )
    }
    fake = FakeGitHub(raw_state=state_doc(failures))
    store = make_store(fake)

    loaded = store.load()

    assert loaded == {"version": 1, "failed_reports": failures}
    assert method_paths(fake) == [("GET", CONTENTS_PATH)]
    call = fake.calls[0]
    assert call.url == f"{BASE}{CONTENTS_PATH}"
    assert call.params == {"ref": STATE_BRANCH}
    assert call.timeout == 7.5
    assert call.headers["Authorization"] == f"Bearer {TOKEN}"
    assert call.headers["Accept"] == "application/vnd.github+json"
    assert call.headers["X-GitHub-Api-Version"] == "2022-11-28"
    assert call.headers["User-Agent"]
    assert TOKEN not in call.url


def test_load_returns_independent_copy() -> None:
    entry = make_entry("weekly:2027-01-02", datetime(2027, 1, 2, tzinfo=UTC))
    fake = FakeGitHub(raw_state=state_doc({"weekly:2027-01-02": entry}))
    store = make_store(fake)

    first = store.load()
    first["failed_reports"]["weekly:2027-01-02"]["stage"] = "tampered"
    first["failed_reports"]["daily:2027-01-01"] = {"report_id": "daily:2027-01-01"}

    assert store.load() == {
        "version": 1,
        "failed_reports": {"weekly:2027-01-02": entry},
    }


def test_empty_token_omits_authorization_header() -> None:
    fake = FakeGitHub(branch_exists=False)
    store = make_store(fake, token="")

    store.load()

    assert "Authorization" not in fake.calls[0].headers


# ---------------------------------------------------------------------------
# record_failure: branch creation / PUT payload
# ---------------------------------------------------------------------------


def test_record_failure_creates_branch_from_main_then_puts() -> None:
    fake = FakeGitHub(branch_exists=False)
    store = make_store(fake)
    failed_at = datetime(2027, 1, 2, 6, 5, tzinfo=UTC)

    state = store.record_failure(
        "weekly:2027-01-02",
        report_type="weekly",
        publish_date="2027-01-02",
        stage="publish",
        reason="feishu timeout",
        workflow_run_url="https://github.com/acme/weekly/actions/runs/42",
        failed_at=failed_at,
    )

    assert method_paths(fake) == [
        ("GET", CONTENTS_PATH),  # 先重读
        ("GET", BRANCH_REF_PATH),  # 分支不存在
        ("GET", MAIN_REF_PATH),  # 取 main 的 sha
        ("POST", REFS_PATH),  # 从 main 创建空分支
        ("PUT", CONTENTS_PATH),  # 再写 state.json
    ]
    create = fake.calls[3]
    assert create.url == f"{BASE}{REFS_PATH}"
    assert create.json_body == {
        "ref": f"refs/heads/{STATE_BRANCH}",
        "sha": "main-commit-sha",
    }
    put = fake.calls[4]
    assert put.url == f"{BASE}{CONTENTS_PATH}"
    assert put.json_body["branch"] == STATE_BRANCH
    assert "sha" not in put.json_body  # 新文件不能带 sha
    assert "record" in put.json_body["message"]
    assert "weekly:2027-01-02" in put.json_body["message"]
    assert "publish" in put.json_body["message"]
    assert "feishu timeout" not in put.json_body["message"]  # 失败原因不写进提交信息
    assert put.headers["Authorization"] == f"Bearer {TOKEN}"
    assert put.headers["X-GitHub-Api-Version"] == "2022-11-28"
    assert put.timeout == 7.5

    assert fake.branch_exists is True
    assert "state.json" in fake.files
    assert state == fake.persisted_state()
    entry = state["failed_reports"]["weekly:2027-01-02"]
    assert entry == {
        "report_id": "weekly:2027-01-02",
        "report_type": "weekly",
        "publish_date": "2027-01-02",
        "stage": "publish",
        "reason": "feishu timeout",
        "failed_at": "2027-01-02T06:05:00+00:00",
        "workflow_run_url": "https://github.com/acme/weekly/actions/runs/42",
    }


def test_record_failure_adds_missing_file_on_existing_branch_without_creating_branch() -> None:
    fake = FakeGitHub(branch_exists=True)
    store = make_store(fake)

    state = store.record_failure(
        "daily:2027-01-02",
        report_type="daily",
        publish_date="2027-01-02",
        stage="generate",
        reason="agent error",
        failed_at=datetime(2027, 1, 2, 1, tzinfo=UTC),
    )

    assert method_paths(fake) == [
        ("GET", CONTENTS_PATH),
        ("GET", BRANCH_REF_PATH),  # 分支已存在：只确认，不 POST
        ("PUT", CONTENTS_PATH),
    ]
    put = fake.calls[2]
    assert "sha" not in put.json_body
    assert put.json_body["branch"] == STATE_BRANCH
    assert decode_put(fake) == state
    entry = state["failed_reports"]["daily:2027-01-02"]
    assert "workflow_run_url" not in entry  # 未传就不写该字段
    assert fake.persisted_state() == state


def test_record_failure_updates_existing_file_with_sha() -> None:
    fake = FakeGitHub(
        raw_state=state_doc(
            {"weekly:2027-01-02": make_entry("weekly:2027-01-02", datetime(2027, 1, 2, tzinfo=UTC))}
        )
    )
    store = make_store(fake)

    state = store.record_failure(
        "daily:2027-01-03",
        report_type="daily",
        publish_date="2027-01-03",
        stage="publish",
        reason="disk full",
        failed_at=datetime(2027, 1, 3, 2, tzinfo=UTC),
    )

    assert method_paths(fake) == [("GET", CONTENTS_PATH), ("PUT", CONTENTS_PATH)]
    put = fake.calls[1]
    assert put.json_body["sha"] == "sha-1"
    assert put.json_body["branch"] == STATE_BRANCH
    assert decode_put(fake) == state
    assert set(state["failed_reports"]) == {"weekly:2027-01-02", "daily:2027-01-03"}


# ---------------------------------------------------------------------------
# record_failure: merge / prune / replace / timestamps
# ---------------------------------------------------------------------------


def test_record_failure_merges_and_prunes_failures_older_than_30_days() -> None:
    reference = datetime(2027, 1, 30, 6, 5, tzinfo=UTC)
    old = reference - timedelta(days=30, seconds=1)
    boundary = reference - timedelta(days=30)
    recent = reference - timedelta(days=2)
    existing = {
        "weekly:2026-12-26": make_entry("weekly:2026-12-26", old, stage="old-stage"),
        "daily:2026-12-31": make_entry("daily:2026-12-31", boundary),
        "daily:2027-01-28": make_entry("daily:2027-01-28", recent),
        "legacy:no-parseable-time": {
            **make_entry("legacy:no-parseable-time", recent),
            "failed_at": "not-a-date",
        },
        "legacy:missing-time": {
            "report_id": "legacy:missing-time",
            "report_type": "legacy",
            "publish_date": "2026-01-01",
            "stage": "generate",
            "reason": "old but no timestamp",
        },
    }
    fake = FakeGitHub(raw_state=state_doc(existing))
    store = make_store(fake)

    state = store.record_failure(
        "weekly:2027-01-30",
        report_type="weekly",
        publish_date="2027-01-30",
        stage="publish",
        reason="new failure",
        failed_at=reference,
    )

    assert method_paths(fake) == [("GET", CONTENTS_PATH), ("PUT", CONTENTS_PATH)]
    assert fake.calls[1].json_body["sha"] == "sha-1"
    entries = state["failed_reports"]
    # 超过 30 天（30 天 + 1 秒）的旧记录被清理
    assert "weekly:2026-12-26" not in entries
    # 恰好 30 天整保留（“超过 30 天”才清理）
    assert entries["daily:2026-12-31"] == existing["daily:2026-12-31"]
    assert entries["daily:2027-01-28"] == existing["daily:2027-01-28"]
    # 时间无法解析的记录保留，不静默丢失败
    assert entries["legacy:no-parseable-time"] == existing["legacy:no-parseable-time"]
    assert entries["legacy:missing-time"] == existing["legacy:missing-time"]
    assert entries["weekly:2027-01-30"] == {
        "report_id": "weekly:2027-01-30",
        "report_type": "weekly",
        "publish_date": "2027-01-30",
        "stage": "publish",
        "reason": "new failure",
        "failed_at": reference.isoformat(),
    }
    assert state == fake.persisted_state()


def test_record_failure_replaces_same_report_id_without_duplicates() -> None:
    earlier = datetime(2027, 1, 2, 6, 5, tzinfo=UTC)
    later = datetime(2027, 1, 2, 7, 0, tzinfo=UTC)
    existing = {
        "weekly:2027-01-02": make_entry(
            "weekly:2027-01-02", earlier, stage="generate", reason="first error"
        ),
        "daily:2027-01-01": make_entry("daily:2027-01-01", earlier),
    }
    fake = FakeGitHub(raw_state=state_doc(existing))
    store = make_store(fake)

    state = store.record_failure(
        "weekly:2027-01-02",
        report_type="weekly",
        publish_date="2027-01-02",
        stage="publish",
        reason="second error",
        failed_at=later,
    )

    entries = state["failed_reports"]
    assert set(entries) == {"weekly:2027-01-02", "daily:2027-01-01"}
    assert entries["weekly:2027-01-02"]["stage"] == "publish"
    assert entries["weekly:2027-01-02"]["reason"] == "second error"
    assert entries["weekly:2027-01-02"]["failed_at"] == later.isoformat()
    assert entries["daily:2027-01-01"] == existing["daily:2027-01-01"]


@pytest.mark.parametrize(
    ("given", "stored"),
    [
        (
            datetime(2027, 1, 2, 14, 0, tzinfo=timezone(timedelta(hours=8))),
            "2027-01-02T06:00:00+00:00",
        ),
        (datetime(2027, 1, 2, 6, 0), "2027-01-02T06:00:00+00:00"),  # naive 按 UTC
    ],
)
def test_record_failure_stores_failed_at_as_utc(given: datetime, stored: str) -> None:
    fake = FakeGitHub(raw_state=state_doc({}))
    store = make_store(fake)

    state = store.record_failure(
        "weekly:2027-01-02",
        report_type="weekly",
        publish_date="2027-01-02",
        stage="publish",
        reason="x",
        failed_at=given,
    )

    assert state["failed_reports"]["weekly:2027-01-02"]["failed_at"] == stored


def test_record_failure_defaults_failed_at_to_now_and_prunes_relative_to_now() -> None:
    now = datetime.now(UTC)
    existing = {
        "daily:old": make_entry("daily:old", now - timedelta(days=31)),
        "daily:recent": make_entry("daily:recent", now - timedelta(days=1)),
    }
    fake = FakeGitHub(raw_state=state_doc(existing))
    store = make_store(fake)

    before = datetime.now(UTC)
    state = store.record_failure(
        "weekly:now",
        report_type="weekly",
        publish_date="2027-01-02",
        stage="generate",
        reason="x",
    )
    after = datetime.now(UTC)

    entries = state["failed_reports"]
    assert set(entries) == {"daily:recent", "weekly:now"}
    stored = entries["weekly:now"]["failed_at"]
    parsed = datetime.fromisoformat(stored)
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() == timedelta(0)
    assert before <= parsed <= after


# ---------------------------------------------------------------------------
# clear_failure
# ---------------------------------------------------------------------------


def test_clear_failure_removes_only_target_with_sha() -> None:
    failed_at = datetime(2027, 1, 2, 6, 5, tzinfo=UTC)
    existing = {
        "weekly:2027-01-02": make_entry("weekly:2027-01-02", failed_at),
        "daily:2027-01-01": make_entry("daily:2027-01-01", failed_at),
    }
    fake = FakeGitHub(raw_state=state_doc(existing))
    store = make_store(fake)

    state = store.clear_failure("weekly:2027-01-02")

    assert method_paths(fake) == [("GET", CONTENTS_PATH), ("PUT", CONTENTS_PATH)]
    put = fake.calls[1]
    assert put.json_body["sha"] == "sha-1"
    assert put.json_body["branch"] == STATE_BRANCH
    assert "clear" in put.json_body["message"]
    assert "weekly:2027-01-02" in put.json_body["message"]
    assert state == {
        "version": 1,
        "failed_reports": {"daily:2027-01-01": existing["daily:2027-01-01"]},
    }
    assert decode_put(fake) == state
    assert "weekly:2027-01-02" not in fake.persisted_state()["failed_reports"]


def test_clear_failure_missing_report_is_noop_without_put() -> None:
    fake = FakeGitHub(
        raw_state=state_doc(
            {"daily:2027-01-01": make_entry("daily:2027-01-01", datetime(2027, 1, 2, tzinfo=UTC))}
        )
    )
    store = make_store(fake)

    state = store.clear_failure("weekly:does-not-exist")

    assert method_paths(fake) == [("GET", CONTENTS_PATH)]
    assert set(state["failed_reports"]) == {"daily:2027-01-01"}
    assert fake.file_sha == "sha-1"


@pytest.mark.parametrize("branch_exists", [False, True])
def test_clear_failure_without_state_file_is_noop(branch_exists: bool) -> None:
    fake = FakeGitHub(branch_exists=branch_exists)
    store = make_store(fake)

    state = store.clear_failure("weekly:2027-01-02")

    assert state == {"version": 1, "failed_reports": {}}
    assert method_paths(fake) == [("GET", CONTENTS_PATH)]
    assert fake.branch_exists == branch_exists
    assert "state.json" not in fake.files


def test_clear_failure_retries_once_on_sha_conflict() -> None:
    failed_at = datetime(2027, 1, 2, 6, 5, tzinfo=UTC)
    existing = {
        "weekly:2027-01-02": make_entry("weekly:2027-01-02", failed_at),
        "daily:2027-01-01": make_entry("daily:2027-01-01", failed_at),
    }
    fake = FakeGitHub(raw_state=state_doc(existing))
    fake.override(
        "PUT", "/contents/state.json", FakeResponse(409, {"message": "sha does not match"})
    )
    store = make_store(fake)

    state = store.clear_failure("weekly:2027-01-02")

    assert method_paths(fake) == [
        ("GET", CONTENTS_PATH),
        ("PUT", CONTENTS_PATH),
        ("GET", CONTENTS_PATH),
        ("PUT", CONTENTS_PATH),
    ]
    assert fake.calls[3].json_body["sha"] == "sha-1"
    assert set(state["failed_reports"]) == {"daily:2027-01-01"}
    assert state == fake.persisted_state()


def test_clear_failure_http_error_raises_without_token() -> None:
    existing = {
        "weekly:2027-01-02": make_entry("weekly:2027-01-02", datetime(2027, 1, 2, tzinfo=UTC))
    }
    fake = FakeGitHub(raw_state=state_doc(existing))
    fake.override("PUT", "/contents/state.json", FakeResponse(500, {"message": "oops"}))
    store = make_store(fake)

    with pytest.raises(StateError) as excinfo:
        store.clear_failure("weekly:2027-01-02")

    assert method_paths(fake) == [("GET", CONTENTS_PATH), ("PUT", CONTENTS_PATH)]
    assert "HTTP 500" in str(excinfo.value)
    assert TOKEN not in str(excinfo.value)
    assert fake.persisted_state()["failed_reports"] == existing


# ---------------------------------------------------------------------------
# retry / concurrency
# ---------------------------------------------------------------------------


def test_record_failure_retries_once_on_sha_conflict_and_merges_concurrent_write() -> None:
    reference = datetime(2027, 1, 30, 6, 5, tzinfo=UTC)
    fake = FakeGitHub(
        raw_state=state_doc(
            {"daily:2027-01-01": make_entry("daily:2027-01-01", reference)}
        )
    )

    def concurrent_writer(server: FakeGitHub) -> FakeResponse:
        entries = server.persisted_state()["failed_reports"]
        entries["daily:2027-01-29"] = make_entry("daily:2027-01-29", reference)
        server.replace_state(entries)
        return FakeResponse(409, {"message": "state.json does not match sha"})

    fake.override("PUT", "/contents/state.json", concurrent_writer)
    store = make_store(fake)

    state = store.record_failure(
        "weekly:2027-01-30",
        report_type="weekly",
        publish_date="2027-01-30",
        stage="publish",
        reason="new failure",
        failed_at=reference,
    )

    assert method_paths(fake) == [
        ("GET", CONTENTS_PATH),
        ("PUT", CONTENTS_PATH),  # 第一次 PUT 因并发写入 409
        ("GET", CONTENTS_PATH),  # 重读，拿到并发写入的新 sha 与新记录
        ("PUT", CONTENTS_PATH),
    ]
    assert fake.calls[3].json_body["sha"] == "sha-2"
    assert set(state["failed_reports"]) == {
        "daily:2027-01-01",
        "daily:2027-01-29",
        "weekly:2027-01-30",
    }
    assert state == fake.persisted_state()


def test_record_failure_gives_up_after_conflict_retry_exhausted() -> None:
    fake = FakeGitHub(raw_state=state_doc({}))
    conflict = FakeResponse(409, {"message": "sha does not match"})
    fake.override("PUT", "/contents/state.json", conflict)
    fake.override(
        "PUT", "/contents/state.json", FakeResponse(409, {"message": "sha does not match"})
    )
    store = make_store(fake)

    with pytest.raises(StateError) as excinfo:
        store.record_failure(
            "weekly:2027-01-02",
            report_type="weekly",
            publish_date="2027-01-02",
            stage="publish",
            reason="x",
            failed_at=datetime(2027, 1, 2, tzinfo=UTC),
        )

    assert method_paths(fake) == [
        ("GET", CONTENTS_PATH),
        ("PUT", CONTENTS_PATH),
        ("GET", CONTENTS_PATH),
        ("PUT", CONTENTS_PATH),
    ]
    assert "HTTP 409" in str(excinfo.value)
    assert TOKEN not in str(excinfo.value)
    assert fake.persisted_state() == {"version": 1, "failed_reports": {}}


def test_branch_creation_race_treats_existing_branch_as_success() -> None:
    fake = FakeGitHub(branch_exists=False)

    def lost_race(server: FakeGitHub) -> FakeResponse:
        server.branch_exists = True
        return FakeResponse(422, {"message": "Reference already exists"})

    fake.override("POST", "/git/refs", lost_race)
    store = make_store(fake)

    state = store.record_failure(
        "weekly:2027-01-02",
        report_type="weekly",
        publish_date="2027-01-02",
        stage="publish",
        reason="x",
        failed_at=datetime(2027, 1, 2, tzinfo=UTC),
    )

    assert method_paths(fake) == [
        ("GET", CONTENTS_PATH),
        ("GET", BRANCH_REF_PATH),
        ("GET", MAIN_REF_PATH),
        ("POST", REFS_PATH),
        ("GET", BRANCH_REF_PATH),  # 422 后再确认分支已存在
        ("PUT", CONTENTS_PATH),
    ]
    assert "sha" not in fake.calls[5].json_body
    assert "weekly:2027-01-02" in state["failed_reports"]
    assert state == fake.persisted_state()


# ---------------------------------------------------------------------------
# error handling
# ---------------------------------------------------------------------------


def test_load_http_error_raises_state_error_and_scrubs_token() -> None:
    fake = FakeGitHub()
    fake.override(
        "GET",
        "/contents/state.json",
        FakeResponse(500, {"message": f"boom echo {TOKEN} end"}),
    )
    store = make_store(fake)

    with pytest.raises(StateError) as excinfo:
        store.load()

    message = str(excinfo.value)
    assert "HTTP 500" in message
    assert "boom echo" in message
    assert "***" in message
    assert TOKEN not in message
    assert method_paths(fake) == [("GET", CONTENTS_PATH)]


def test_load_network_error_raises_state_error_and_scrubs_token() -> None:
    fake = FakeGitHub()
    fake.override(
        "GET",
        "/contents/state.json",
        requests.ConnectionError(f"failed to reach {BASE}/x with {TOKEN}"),
    )
    store = make_store(fake)

    with pytest.raises(StateError) as excinfo:
        store.load()

    message = str(excinfo.value)
    assert "ConnectionError" in message
    assert "网络失败" in message
    assert TOKEN not in message
    assert excinfo.value.__cause__ is None
    assert method_paths(fake) == [("GET", CONTENTS_PATH)]


def test_load_generic_transport_error_becomes_state_error_without_token() -> None:
    # 注入的 fake session 可能抛出非 requests 异常；对调用方同样是“状态不可读”。
    fake = FakeGitHub()
    fake.override("GET", "/contents/state.json", RuntimeError(f"boom {TOKEN}"))
    store = make_store(fake)

    with pytest.raises(StateError) as excinfo:
        store.load()

    message = str(excinfo.value)
    assert "RuntimeError" in message
    assert "网络失败" in message
    assert TOKEN not in message
    assert excinfo.value.__cause__ is None


def test_write_http_500_is_not_retried_and_keeps_old_state() -> None:
    existing = {
        "daily:2027-01-01": make_entry("daily:2027-01-01", datetime(2027, 1, 2, tzinfo=UTC))
    }
    fake = FakeGitHub(raw_state=state_doc(existing))
    fake.override("PUT", "/contents/state.json", FakeResponse(500, {"message": "oops"}))
    store = make_store(fake)

    with pytest.raises(StateError) as excinfo:
        store.record_failure(
            "weekly:2027-01-02",
            report_type="weekly",
            publish_date="2027-01-02",
            stage="publish",
            reason="x",
            failed_at=datetime(2027, 1, 2, tzinfo=UTC),
        )

    assert method_paths(fake) == [("GET", CONTENTS_PATH), ("PUT", CONTENTS_PATH)]
    assert "HTTP 500" in str(excinfo.value)
    assert TOKEN not in str(excinfo.value)
    assert fake.persisted_state()["failed_reports"] == existing


def test_branch_creation_fails_when_main_ref_unavailable() -> None:
    fake = FakeGitHub(branch_exists=False)
    fake.override(
        "GET", MAIN_REF_PATH, FakeResponse(404, {"message": "main branch missing"})
    )
    store = make_store(fake)

    with pytest.raises(StateError) as excinfo:
        store.record_failure(
            "weekly:2027-01-02",
            report_type="weekly",
            publish_date="2027-01-02",
            stage="publish",
            reason="x",
            failed_at=datetime(2027, 1, 2, tzinfo=UTC),
        )

    message = str(excinfo.value)
    assert "main" in message
    assert "HTTP 404" in message
    assert TOKEN not in message
    assert method_paths(fake) == [
        ("GET", CONTENTS_PATH),
        ("GET", BRANCH_REF_PATH),
        ("GET", MAIN_REF_PATH),
    ]
    assert fake.branch_exists is False
    assert "state.json" not in fake.files


def test_branch_creation_post_failure_does_not_put_state() -> None:
    fake = FakeGitHub(branch_exists=False)
    fake.override("POST", "/git/refs", FakeResponse(500, {"message": f"create failed {TOKEN}"}))
    store = make_store(fake)

    with pytest.raises(StateError) as excinfo:
        store.record_failure(
            "weekly:2027-01-02",
            report_type="weekly",
            publish_date="2027-01-02",
            stage="publish",
            reason="x",
            failed_at=datetime(2027, 1, 2, tzinfo=UTC),
        )

    message = str(excinfo.value)
    assert "HTTP 500" in message
    assert "***" in message
    assert TOKEN not in message
    assert method_paths(fake) == [
        ("GET", CONTENTS_PATH),
        ("GET", BRANCH_REF_PATH),
        ("GET", MAIN_REF_PATH),
        ("POST", REFS_PATH),
    ]
    assert fake.branch_exists is False
    assert "state.json" not in fake.files


@pytest.mark.parametrize(
    "raw_state",
    [
        "not json at all",
        "[]",
        json.dumps({"version": 2, "failed_reports": {}}),
        json.dumps({"version": True, "failed_reports": {}}),
        json.dumps({"version": 1, "failed_reports": []}),
        json.dumps({"version": 1, "failed_reports": {"weekly:2027-01-02": "oops"}}),
        json.dumps({"failed_reports": {}}),
    ],
)
def test_malformed_state_raises_instead_of_treating_as_empty(raw_state: str) -> None:
    fake = FakeGitHub(raw_state=raw_state)
    store = make_store(fake)

    with pytest.raises(StateError):
        store.load()

    assert method_paths(fake) == [("GET", CONTENTS_PATH)]


@pytest.mark.parametrize(
    "payload",
    [
        {"sha": "sha-1", "encoding": "none", "content": ""},
        {"sha": "sha-1", "encoding": "base64"},
        {"encoding": "base64", "content": "e30="},
    ],
)
def test_malformed_contents_payload_raises_without_leaking_token(payload: dict[str, Any]) -> None:
    fake = FakeGitHub()
    fake.override("GET", "/contents/state.json", FakeResponse(200, payload))
    store = make_store(fake)

    with pytest.raises(StateError) as excinfo:
        store.load()

    assert TOKEN not in str(excinfo.value)


def test_state_file_with_invalid_utf8_raises_state_error() -> None:
    # 原始字节不是合法 UTF-8：load 不能把它当作空状态或崩溃为 UnicodeDecodeError。
    raw = base64.b64encode(b"\xff\xfe{}").decode("ascii")
    fake = FakeGitHub()
    fake.override(
        "GET",
        "/contents/state.json",
        FakeResponse(200, {"sha": "sha-1", "encoding": "base64", "content": raw}),
    )
    store = make_store(fake)

    with pytest.raises(StateError) as excinfo:
        store.load()

    assert "UTF-8" in str(excinfo.value)
    assert TOKEN not in str(excinfo.value)


def test_record_failure_validates_inputs_before_any_request() -> None:
    fake = FakeGitHub()
    store = make_store(fake)

    with pytest.raises(ValueError, match="reason"):
        store.record_failure(
            "weekly:2027-01-02",
            report_type="weekly",
            publish_date="2027-01-02",
            stage="publish",
            reason="  ",
        )
    with pytest.raises(ValueError, match="report_id"):
        store.clear_failure("")
    with pytest.raises(TypeError):
        store.record_failure(
            "weekly:2027-01-02",
            report_type="weekly",
            publish_date="2027-01-02",
            stage="publish",
            reason="x",
            failed_at="2027-01-02T00:00:00Z",  # type: ignore[arg-type]
        )
    assert fake.calls == []
