"""Plan CLI: due/disabled/existing/failed-state/dry-run behaviour."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from briefing import cli

CONFIG = Path(__file__).resolve().parents[1] / "config" / "update.toml"
NOW = "2026-12-28T12:00:00+08:00"  # Monday, after the 2026-12-26 weekly slot


def _base_env(monkeypatch, tmp_path: Path) -> None:
    for name in (
        "GITHUB_OUTPUT",
        "GITHUB_REPOSITORY",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GITHUB_REF",
        "HAS_MODEL_KEY",
        "HAS_PUSH_TOKEN",
        "HAS_FEISHU_WEBHOOK",
        "BRIEFING_PUSH_TOKEN",
        "GENERATE_RESULT",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)


def _plan(monkeypatch, tmp_path: Path, *args: str) -> tuple[int, str, str]:
    from io import StringIO

    out, err = StringIO(), StringIO()
    monkeypatch.setattr("sys.stdout", out)
    monkeypatch.setattr("sys.stderr", err)
    code = cli.main(
        [
            "plan",
            "--config",
            str(CONFIG),
            "--repo-root",
            str(tmp_path),
            "--now",
            NOW,
            *args,
        ]
    )
    return code, out.getvalue(), err.getvalue()


def _add_report(tmp_path: Path) -> None:
    directory = tmp_path / "ctf-training" / "周报"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "2026-12-26.md").write_text("old report\n", encoding="utf-8")


def test_plan_generates_when_due_report_missing(monkeypatch, tmp_path) -> None:
    _base_env(monkeypatch, tmp_path)
    code, out, err = _plan(monkeypatch, tmp_path)
    assert code == 0, err
    plan = json.loads(out)
    assert plan["action"] == "generate"
    assert plan["report_id"] == "weekly:2026-12-26"
    assert plan["window_start"] == "2026-12-19T06:00:00+08:00"
    assert plan["window_end"] == "2026-12-26T06:00:00+08:00"
    assert plan["dry_run"] is False
    assert plan["existing_report"] is False


def test_plan_skips_existing_report_unless_forced_or_dry_run(monkeypatch, tmp_path) -> None:
    _base_env(monkeypatch, tmp_path)
    _add_report(tmp_path)
    code, out, _err = _plan(monkeypatch, tmp_path)
    assert code == 0
    assert json.loads(out)["action"] == "skip"
    assert json.loads(out)["skip_reason"] == "report_exists"

    code, out, _err = _plan(monkeypatch, tmp_path, "--dry-run")
    assert code == 0
    assert json.loads(out)["action"] == "generate"
    assert json.loads(out)["dry_run"] is True

    code, out, _err = _plan(monkeypatch, tmp_path, "--force")
    assert code == 0
    assert json.loads(out)["action"] == "generate"
    assert json.loads(out)["force"] is True


def test_plan_outputs_github_outputs(monkeypatch, tmp_path) -> None:
    _base_env(monkeypatch, tmp_path)
    output = tmp_path / "github-output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    code, out, err = _plan(monkeypatch, tmp_path)
    assert code == 0, err
    lines = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    assert lines["action"] == "generate"
    assert lines["dry_run"] == "false"
    assert json.loads(lines["plan_json"])["report_id"] == "weekly:2026-12-26"
    assert "plan action=generate" in out


def test_plan_failed_state_skips_until_forced(monkeypatch, tmp_path) -> None:
    _base_env(monkeypatch, tmp_path)
    calls: list[tuple[str, str]] = []

    class FakeStateStore:
        def __init__(self, *, repo: str, token: str) -> None:
            calls.append((repo, token))

        def load(self) -> dict:
            return {
                "version": 1,
                "failed_reports": {
                    "weekly:2026-12-26": {
                        "report_id": "weekly:2026-12-26",
                        "stage": "generate",
                    }
                },
            }

    monkeypatch.setattr(cli, "StateStore", FakeStateStore)
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("GH_TOKEN", "read-token")
    code, out, err = _plan(monkeypatch, tmp_path)
    assert code == 0, err
    assert calls == [("owner/repo", "read-token")]
    plan = json.loads(out)
    assert plan["action"] == "skip"
    assert plan["skip_reason"] == "failed_state"
    assert plan["failed_state"] is True

    code, out, _ = _plan(monkeypatch, tmp_path, "--force")
    assert code == 0
    assert json.loads(out)["action"] == "generate"
    assert len(calls) == 1  # force does not need the failed-state read


def test_plan_rejects_weekday_mismatch_and_future_real_target(
    monkeypatch, tmp_path
) -> None:
    _base_env(monkeypatch, tmp_path)
    code, _out, err = _plan(monkeypatch, tmp_path, "--publish-date", "2026-12-27")
    assert code == 1
    assert "weekday" in err

    code, _out, err = _plan(monkeypatch, tmp_path, "--publish-date", "2027-01-02")
    assert code == 1
    assert "尚未到开始生成时间" in err

    # Dry-run may target a future slot for validation/debugging.
    code, out, _err = _plan(
        monkeypatch, tmp_path, "--publish-date", "2027-01-02", "--dry-run"
    )
    assert code == 0
    assert json.loads(out)["publish_date"] == "2027-01-02"


def test_plan_returns_error_for_bad_config(monkeypatch, tmp_path) -> None:
    _base_env(monkeypatch, tmp_path)
    from io import StringIO

    out, err = StringIO(), StringIO()
    monkeypatch.setattr("sys.stdout", out)
    monkeypatch.setattr("sys.stderr", err)
    code = cli.main(
        [
            "plan",
            "--config",
            str(tmp_path / "missing.toml"),
            "--repo-root",
            str(tmp_path),
            "--now",
            NOW,
        ]
    )
    assert code == 1
    assert "配置" in err.getvalue() or "错误" in err.getvalue()


def test_plan_rejects_real_runs_from_a_feature_branch(monkeypatch, tmp_path) -> None:
    _base_env(monkeypatch, tmp_path)
    monkeypatch.setenv("GITHUB_REF", "refs/heads/feat/runtime-publish")
    code, _out, err = _plan(monkeypatch, tmp_path)
    assert code == 1
    assert "真实发布只能从 main 触发" in err
    code, out, _err = _plan(monkeypatch, tmp_path, "--dry-run")
    assert code == 0
    assert json.loads(out)["action"] == "generate"


def test_plan_preflight_checks_required_secrets(monkeypatch, tmp_path) -> None:
    _base_env(monkeypatch, tmp_path)
    monkeypatch.setenv("HAS_MODEL_KEY", "false")
    code, _out, err = _plan(monkeypatch, tmp_path)
    assert code == 1
    assert "ANTHROPIC_AUTH_TOKEN" in err
    code, _out, err = _plan(monkeypatch, tmp_path, "--dry-run")
    assert code == 1
    assert "ANTHROPIC_AUTH_TOKEN" in err

    monkeypatch.setenv("HAS_MODEL_KEY", "true")
    monkeypatch.setenv("HAS_PUSH_TOKEN", "false")
    monkeypatch.setenv("HAS_FEISHU_WEBHOOK", "true")
    code, _out, err = _plan(monkeypatch, tmp_path)
    assert code == 1
    assert "BRIEFING_PUSH_TOKEN" in err
    code, out, _err = _plan(monkeypatch, tmp_path, "--dry-run")
    assert code == 0
    assert json.loads(out)["action"] == "generate"

    monkeypatch.setenv("HAS_PUSH_TOKEN", "true")
    monkeypatch.setenv("HAS_FEISHU_WEBHOOK", "false")
    code, _out, err = _plan(monkeypatch, tmp_path)
    assert code == 1
    assert "FEISHU_WEBHOOK" in err

    # A skip action must not require model/publish credentials.
    _add_report(tmp_path)
    code, out, _err = _plan(monkeypatch, tmp_path)
    assert code == 0
    assert json.loads(out)["action"] == "skip"


def test_plan_requires_token_when_repository_is_configured(monkeypatch, tmp_path) -> None:
    _base_env(monkeypatch, tmp_path)
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    code, _out, err = _plan(monkeypatch, tmp_path)
    assert code == 1
    assert "GH_TOKEN" in err
    # dry-run does not read the failed state and therefore needs no token
    code, out, _err = _plan(monkeypatch, tmp_path, "--dry-run")
    assert code == 0
    assert json.loads(out)["action"] == "generate"


def test_mark_failed_skips_archived_report_and_records_missing_one(
    monkeypatch, tmp_path
) -> None:
    _base_env(monkeypatch, tmp_path)
    plan = {
        "action": "generate",
        "dry_run": False,
        "report_type": "weekly",
        "publish_date": "2026-12-26",
        "report_id": "weekly:2026-12-26",
    }
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(plan), encoding="utf-8")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("BRIEFING_PUSH_TOKEN", "push-token")
    monkeypatch.setenv("GENERATE_RESULT", "failure")
    monkeypatch.setenv("GITHUB_RUN_ID", "12")
    calls: list[dict] = []

    class FakeStateStore:
        def __init__(self, *, repo: str, token: str) -> None:
            calls.append({"repo": repo, "token": token})

        def record_failure(self, report_id: str, **kwargs: object) -> dict:
            calls.append({"report_id": report_id, **kwargs})
            return {}

    monkeypatch.setattr(cli, "StateStore", FakeStateStore)

    from io import StringIO

    def run(resp: object) -> tuple[int, str]:
        monkeypatch.setattr(cli.requests, "get", lambda *a, **k: resp)
        out, err = StringIO(), StringIO()
        monkeypatch.setattr("sys.stdout", out)
        monkeypatch.setattr("sys.stderr", err)
        code = cli.main(["mark-failed", "--plan-file", str(plan_file)])
        return code, out.getvalue() + err.getvalue()

    # Report already on main (e.g. commit succeeded, Feishu failed): no marker.
    code, text = run(SimpleNamespace(status_code=200))
    assert code == 0, text
    assert "无需失败标记" in text
    assert calls == []

    # Report missing (generate failure or publish setup failure): mark once.
    code, text = run(SimpleNamespace(status_code=404))
    assert code == 0, text
    assert calls[0] == {"repo": "owner/repo", "token": "push-token"}
    record = calls[1]
    assert record["report_id"] == "weekly:2026-12-26"
    assert record["stage"] == "generate"
    assert record["report_type"] == "weekly"
    assert record["publish_date"] == "2026-12-26"
    assert record["workflow_run_url"] == "https://github.com/owner/repo/actions/runs/12"
