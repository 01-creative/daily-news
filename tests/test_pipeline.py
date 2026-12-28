"""Generation pipeline tests with a fake sandbox (no Docker/model)."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from briefing import pipeline
from briefing.claude import AgentSession, ToolCall

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG = REPO_ROOT / "config" / "update.toml"

VULN_URL = "https://advisory.example/cve-2026-1234"
PAPER_URL = "https://paper.example/abs"
NEWS_URL = "https://news.example/item"
WRONG_URL = "https://not-in-evidence.example/x"

PLAN = {
    "action": "generate",
    "report_type": "weekly",
    "publish_date": "2026-12-26",
    "report_id": "weekly:2026-12-26",
    "publish_at": "2026-12-26T06:00:00+08:00",
    "start_at": "2026-12-26T06:00:00+08:00",
    "window_start": "2026-12-19T06:00:00+08:00",
    "window_end": "2026-12-26T06:00:00+08:00",
    "dry_run": False,
}

DAILY_PLAN = {
    "action": "generate",
    "report_type": "daily",
    "publish_date": "2026-12-26",
    "report_id": "daily:2026-12-26",
    "publish_at": "2026-12-26T06:00:00+08:00",
    "start_at": "2026-12-26T06:00:00+08:00",
    "window_start": "2026-12-25T06:00:00+08:00",
    "window_end": "2026-12-26T06:00:00+08:00",
    "dry_run": False,
}


def _vuln(url: str, first_published: str = "2026-12-20 10:00") -> dict:
    return {
        "title": "CVE-2026-1234 — 测试漏洞",
        "severity": "high",
        "cve_ids": ["CVE-2026-1234"],
        "first_published": first_published,
        "what": "测试根因与触发条件。",
        "why": "影响通用组件。",
        "action": "尽快打补丁。",
        "status": "in_wild",
        "preconditions": "无特殊前提；默认配置受影响。",
        "sources": [{"url": url}],
    }


def _paper(url: str, first_published: str = "2026-12-21") -> dict:
    return {
        "title": "A Test Paper",
        "venue": "arXiv 预印本",
        "first_published": first_published,
        "contribution": "提出一种新的检测方法。",
        "why": "对检测研究有启发。",
        "boundary": "样本有限，未经同行评审。",
        "sources": [{"url": url}],
    }


def _report(*, paper_url: str = PAPER_URL, vuln_url: str = VULN_URL) -> dict:
    return {
        "vulnerabilities": {"items": [_vuln(vuln_url)], "empty_note": None},
        "papers": {"items": [_paper(paper_url)], "empty_note": None},
        "incidents": {"items": [], "empty_note": "本周未发现达到门槛的安全事件。"},
        "judgment": {"text": "本周重点在通用组件漏洞。"},
    }


def _incident(url: str, first_published: str = "2026-12-25") -> dict:
    return {
        "title": "测试安全资讯",
        "first_published": first_published,
        "what": "测试事件经过。",
        "why": "与防守方相关。",
        "sources": [{"url": url}],
    }


def _daily_report(
    *,
    summary: str | None = None,
    extended: bool | None = None,
    paper_url: str = PAPER_URL,
    vuln_url: str = VULN_URL,
    news_url: str = NEWS_URL,
) -> dict:
    report: dict = {
        "vulnerabilities": {
            "items": [_vuln(vuln_url, "2026-12-25 08:00")],
            "empty_note": None,
        },
        "papers": {"items": [_paper(paper_url, "2026-12-25")], "empty_note": None},
        "news_ctf": {"items": [_incident(news_url)], "empty_note": None},
    }
    if summary is not None:
        report["summary"] = summary
    if extended is not None:
        report["extended"] = extended
    return report


def _session(report: dict, urls: list[str]) -> AgentSession:
    calls = [
        ToolCall(
            name="WebFetch",
            input={"url": url, "prompt": "read"},
            result_text="page text",
            is_error=False,
        )
        for url in urls
    ]
    return AgentSession(
        events=[],
        session_id="test-session",
        model="test-model",
        cli_version="test-cli",
        init_tools=("Bash", "WebFetch", "WebSearch"),
        permission_mode="bypassPermissions",
        result_text=json.dumps(report, ensure_ascii=False),
        structured_output=None,
        is_error=False,
        has_result=True,
        result_subtype="success",
        usage={"input_tokens": 10, "output_tokens": 5},
        num_turns=1,
        duration_ms=10,
        tool_calls=calls,
        parse_errors=0,
    )


class FakeSandbox:
    sessions: list[AgentSession] = []
    phases: list[str] = []
    prompts: list[str] = []
    usage_payload: dict = {"max_tokens": 3000000, "total_tokens": 100, "requests": 1}

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        self.phase_prompts: list[tuple[str, str]] = []

    def __enter__(self) -> FakeSandbox:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def usage(self) -> dict:
        return dict(type(self).usage_payload)

    def run_agent(self, *, phase: str, prompt: str, timeout_seconds: int | None = None):
        type(self).phases.append(phase)
        type(self).prompts.append(prompt)
        session = type(self).sessions.pop(0)
        return SimpleNamespace(
            phase=phase,
            session=session,
            exit_code=0,
            timed_out=False,
            duration_seconds=0.1,
            stdout_path=Path("fake.stdout"),
            stderr_path=Path("fake.stderr"),
            stdout_text="",
            stderr_tail="",
            usage_total=int(type(self).usage_payload.get("total_tokens", 0)),
            usage_delta=10,
            usage_requests_delta=1,
            error=None,
        )


@pytest.fixture
def fake_sandbox(monkeypatch: pytest.MonkeyPatch):
    FakeSandbox.sessions = []
    FakeSandbox.phases = []
    FakeSandbox.prompts = []
    FakeSandbox.usage_payload = {
        "max_tokens": 3_000_000,
        "total_tokens": 100,
        "requests": 1,
        "exhausted": False,
    }
    monkeypatch.setattr(pipeline, "Sandbox", FakeSandbox)
    return FakeSandbox


def _run(tmp_path: Path, report: dict, *, sessions: list[AgentSession] | None = None):
    FakeSandbox.sessions = list(sessions or [_session(report, [VULN_URL, PAPER_URL])])
    return pipeline.generate_report(
        plan=PLAN,
        config_path=CONFIG,
        repo_root=tmp_path / "repo",
        out_dir=tmp_path / "out",
        raw_dir=tmp_path / "raw",
        image="test-image",
        env={"ANTHROPIC_AUTH_TOKEN": "test-api-key"},
    )


def test_valid_report_is_rendered_and_audited(tmp_path: Path, fake_sandbox) -> None:
    report = _report()
    result = _run(tmp_path, report)
    assert result.failed_sections == ()
    assert result.units <= pipeline.UNIT_LIMIT
    markdown = (tmp_path / "out" / "report.md").read_text(encoding="utf-8")
    assert markdown.startswith("网安周报 | 2026-12-19 → 2026-12-26\n")
    assert "【高危】CVE-2026-1234 — 测试漏洞" in markdown
    assert "前提/不受影响：无特殊前提；默认配置受影响。" in markdown
    assert "本周判断" in markdown
    assert "学习点" not in markdown
    stored = json.loads((tmp_path / "out" / "report.json").read_text(encoding="utf-8"))
    assert stored["sections"]["vulnerabilities"]["status"] == "ok"
    assert stored["sections"]["papers"]["status"] == "ok"
    assert stored["sections"]["incidents"]["empty_note"].startswith("本周未发现")
    audit = json.loads((tmp_path / "out" / "audit" / "run.json").read_text(encoding="utf-8"))
    assert len(audit["attempts"]) == 1
    assert audit["attempts"][0]["phase"] == "main"
    assert audit["repair"]["attempted"] is False
    assert audit["lengths"]["final_units"] == result.units
    assert audit["token_usage"]["total_tokens"] == 100
    assert audit["failed_sections"] == []
    tool_lines = (
        (tmp_path / "out" / "audit" / "tool-calls.jsonl").read_text(encoding="utf-8").splitlines()
    )
    assert len(tool_lines) == 2
    assert {json.loads(line)["tool"] for line in tool_lines} == {"WebFetch"}
    # The prompt was built with the configured timezone, window, schema and no
    # unresolved placeholders.
    assert FakeSandbox.phases == ["main"]
    assert "2026-12-26 06:00" in FakeSandbox.prompts[0]
    assert "Asia/Shanghai" in FakeSandbox.prompts[0]
    assert "{{" not in FakeSandbox.prompts[0]
    assert '"preconditions"' in FakeSandbox.prompts[0]


def test_repair_fixes_only_failed_section_and_merges_evidence(tmp_path: Path, fake_sandbox) -> None:
    bad = _report(paper_url=WRONG_URL)
    first = _session(bad, [VULN_URL])
    good = _report()
    second = _session(good, [PAPER_URL, VULN_URL])
    result = _run(tmp_path, bad, sessions=[first, second])
    assert result.failed_sections == ()
    assert FakeSandbox.phases == ["main", "repair"]
    assert "打回" in FakeSandbox.prompts[1] or "修正" in FakeSandbox.prompts[1]
    assert "papers" in FakeSandbox.prompts[1]
    stored = json.loads((tmp_path / "out" / "report.json").read_text(encoding="utf-8"))
    assert stored["sections"]["vulnerabilities"]["items"][0]["sources"][0]["url"] == VULN_URL
    assert stored["sections"]["papers"]["status"] == "ok"
    assert stored["sections"]["papers"]["items"][0]["sources"][0]["url"] == PAPER_URL
    audit = json.loads((tmp_path / "out" / "audit" / "run.json").read_text(encoding="utf-8"))
    assert audit["repair"]["attempted"] is True
    assert audit["validation"]["initial"]["sections"]["papers"]["ok"] is False
    assert audit["validation"]["repaired"]["sections"]["papers"]["ok"] is True
    assert audit["attempts"][1]["phase"] == "repair"


def test_partial_failure_publishes_valid_sections_with_placeholder(
    tmp_path: Path, fake_sandbox
) -> None:
    bad = _report(paper_url=WRONG_URL)
    FakeSandbox.usage_payload = {
        "max_tokens": 3_000_000,
        "total_tokens": 3_000_000,
        "requests": 5,
        "exhausted": True,
    }
    result = _run(tmp_path, bad)
    assert result.failed_sections == ("papers",)
    markdown = (tmp_path / "out" / "report.md").read_text(encoding="utf-8")
    assert "（本期未通过校验，暂缺）" in markdown
    assert "【高危】CVE-2026-1234" in markdown
    assert "A Test Paper" not in markdown
    stored = json.loads((tmp_path / "out" / "report.json").read_text(encoding="utf-8"))
    assert stored["sections"]["papers"]["status"] == "failed"
    assert stored["sections"]["papers"]["errors"]
    audit = json.loads((tmp_path / "out" / "audit" / "run.json").read_text(encoding="utf-8"))
    assert audit["repair"]["attempted"] is False
    assert audit["repair"]["skipped_reason"] == "token 预算已用尽"
    assert audit["failed_sections"] == ["papers"]


def test_all_main_sections_failing_publishes_nothing(tmp_path: Path, fake_sandbox) -> None:
    bad = _report(paper_url=WRONG_URL, vuln_url=WRONG_URL)
    bad["incidents"] = {
        "items": [_paper(WRONG_URL)],
        "empty_note": None,
    }  # deliberately wrong schema/source for incidents
    FakeSandbox.usage_payload = {
        "max_tokens": 3_000_000,
        "total_tokens": 3_000_000,
        "requests": 5,
        "exhausted": True,
    }
    with pytest.raises(pipeline.GenerationError, match="所有主栏目均未通过校验"):
        _run(tmp_path, bad)
    assert not (tmp_path / "out" / "report.md").exists()
    assert not (tmp_path / "out" / "report.json").exists()


def test_length_limit_is_a_hard_gate(tmp_path: Path, fake_sandbox, monkeypatch) -> None:
    monkeypatch.setattr(pipeline, "UNIT_LIMIT", 10)
    report = _report()
    with pytest.raises(pipeline.GenerationError, match="超过"):
        _run(
            tmp_path,
            report,
            sessions=[
                _session(report, [VULN_URL, PAPER_URL]),
                _session(report, [VULN_URL, PAPER_URL]),
            ],
        )
    assert not (tmp_path / "out" / "report.md").exists()
    assert FakeSandbox.phases == ["main", "repair"]
    assert "超过 10 units" in FakeSandbox.prompts[1]


def test_previous_reports_selects_last_issue_and_three_days(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    weekly = repo / "ctf-training" / "周报"
    daily = repo / "ctf-training" / "日报"
    weekly.mkdir(parents=True)
    daily.mkdir(parents=True)
    for name, text in (
        ("2026-12-12", "old weekly"),
        ("2026-12-19", "last weekly"),
        ("2026-12-26", "current weekly"),
    ):
        (weekly / f"{name}.md").write_text(text, encoding="utf-8")
    for name in ("2026-12-22", "2026-12-23", "2026-12-24", "2026-12-25"):
        (daily / f"{name}.md").write_text(f"daily {name}", encoding="utf-8")
    assert pipeline.load_previous_reports(
        repo, report_type="weekly", publish_date=date(2026, 12, 26)
    ) == [("2026-12-19", "last weekly")]
    assert pipeline.load_previous_reports(
        repo, report_type="daily", publish_date=date(2026, 12, 26)
    ) == [
        ("2026-12-23", "daily 2026-12-23"),
        ("2026-12-24", "daily 2026-12-24"),
        ("2026-12-25", "daily 2026-12-25"),
    ]


def test_daily_repair_uses_safe_repaired_optional_fields(
    tmp_path: Path, fake_sandbox
) -> None:
    config = tmp_path / "daily.toml"
    config.write_text(
        CONFIG.read_text(encoding="utf-8").replace(
            'report_type = "weekly"', 'report_type = "daily"'
        ),
        encoding="utf-8",
    )
    bad = _daily_report(summary="主线 <script>alert(1)</script>", paper_url=WRONG_URL)
    good = _daily_report(summary="修复后的安全摘要。")
    initial = _session(bad, [VULN_URL, NEWS_URL])
    repair = _session(good, [VULN_URL, PAPER_URL, NEWS_URL])
    FakeSandbox.sessions = [initial, repair]
    result = pipeline.generate_report(
        plan=DAILY_PLAN,
        config_path=config,
        repo_root=tmp_path / "repo",
        out_dir=tmp_path / "out",
        raw_dir=tmp_path / "raw",
        image="test-image",
        env={"ANTHROPIC_AUTH_TOKEN": "test-api-key"},
    )
    assert result.failed_sections == ()
    stored = json.loads((tmp_path / "out" / "report.json").read_text(encoding="utf-8"))
    assert stored["summary"] == "修复后的安全摘要。"
    assert stored["report_type"] == "daily"
    assert "judgment" not in stored["sections"]
    assert stored["sections"]["news_ctf"]["status"] == "ok"
    audit = json.loads((tmp_path / "out" / "audit" / "run.json").read_text(encoding="utf-8"))
    assert audit["repair"]["attempted"] is True
    assert any(
        "summary" in error for error in audit["validation"]["initial"]["global_errors"]
    )


def test_destructive_cleanup_targets_cannot_be_repo_root(tmp_path: Path, fake_sandbox) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    with pytest.raises(pipeline.GenerationError, match="不能是仓库根目录"):
        pipeline.generate_report(
            plan=PLAN,
            config_path=CONFIG,
            repo_root=repo,
            out_dir=repo,
            raw_dir=tmp_path / "raw",
            image="test-image",
            env={"ANTHROPIC_AUTH_TOKEN": "test-api-key"},
        )
    assert FakeSandbox.phases == []
