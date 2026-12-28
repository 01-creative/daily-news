"""Repository policy: workflows must be least-privilege and pin external actions to commits."""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
USES = re.compile(r"^\s*uses:\s*(\S+)", re.MULTILINE)
PINNED_ACTION = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[^@]+)?@[0-9a-f]{40}$")


def test_external_actions_are_pinned_to_full_commit_sha() -> None:
    violations: list[str] = []
    for workflow in sorted(WORKFLOWS.glob("*.yml")):
        text = workflow.read_text(encoding="utf-8")
        for match in USES.finditer(text):
            ref = match.group(1).strip("\"'")
            if ref.startswith("./") or ref.startswith("docker://"):
                continue
            if not PINNED_ACTION.fullmatch(ref):
                violations.append(f"{workflow.name}: {ref}")
    assert violations == []


def test_every_workflow_declares_permissions() -> None:
    violations = [
        workflow.name
        for workflow in sorted(WORKFLOWS.glob("*.yml"))
        if not re.search(r"^permissions:\s*$", workflow.read_text(encoding="utf-8"), re.MULTILINE)
    ]
    assert violations == []


def test_ci_workflow_is_read_only() -> None:
    text = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
    assert re.search(r"^permissions:\n  contents: read$", text, re.MULTILINE)
    assert "contents: write" not in text


def _load(name: str) -> dict:
    document = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    # YAML 1.1 (PyYAML) reads a bare ``on`` key as boolean True.
    if "on" not in document and True in document:
        document["on"] = document.pop(True)
    return document


def _all_text(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def test_briefing_workflow_has_heartbeat_dispatch_and_single_flight() -> None:
    workflow = _load("briefing.yml")
    trigger = workflow["on"]
    assert trigger["schedule"] == [{"cron": "*/15 * * * *"}]
    dispatch = trigger["workflow_dispatch"]["inputs"]
    assert set(dispatch) == {"dry_run", "force", "publish_date"}
    assert dispatch["dry_run"]["type"] == "boolean"
    assert dispatch["force"]["type"] == "boolean"
    assert workflow["concurrency"] == {"group": "briefing", "cancel-in-progress": False}
    assert workflow["permissions"] == {"contents": "read", "actions": "read"}
    assert "contents: write" not in (WORKFLOWS / "briefing.yml").read_text(encoding="utf-8")


def test_briefing_jobs_are_ordered_and_dry_run_cannot_publish() -> None:
    jobs = _load("briefing.yml")["jobs"]
    assert set(jobs) == {"plan", "generate", "publish", "finalize"}
    assert jobs["generate"]["needs"] == "plan"
    assert set(jobs["publish"]["needs"]) == {"plan", "generate"}
    assert set(jobs["finalize"]["needs"]) == {"plan", "generate", "publish"}
    assert "always()" in jobs["publish"]["if"]
    assert "dry_run != 'true'" in jobs["publish"]["if"]
    assert "action == 'generate'" in jobs["publish"]["if"]
    assert "github.ref == 'refs/heads/main'" in jobs["publish"]["if"]
    assert jobs["generate"]["if"] == "needs.plan.outputs.action == 'generate'"
    assert jobs["plan"]["outputs"]["plan"] == "${{ steps.plan.outputs.plan_json }}"


def test_briefing_finalizer_covers_setup_failures() -> None:
    jobs = _load("briefing.yml")["jobs"]
    finalize = jobs["finalize"]
    condition = finalize["if"]
    assert "always()" in condition
    assert "needs.plan.result == 'success'" in condition
    assert "action == 'generate'" in condition
    assert "dry_run != 'true'" in condition
    assert "needs.generate.result != 'success'" in condition
    assert "needs.publish.result != 'success'" in condition
    finalize_steps = finalize["steps"]
    finalize_checkout = [
        step
        for step in finalize_steps
        if str(step.get("uses", "")).startswith("actions/checkout@")
    ]
    assert len(finalize_checkout) == 1
    assert finalize_checkout[0]["with"]["persist-credentials"] is False
    assert "token" not in finalize_checkout[0]["with"]
    finalize_checkout_index = finalize_steps.index(finalize_checkout[0])
    finalize_install_index = next(
        i
        for i, step in enumerate(finalize_steps)
        if step.get("name") == "Install runtime dependencies"
    )
    assert finalize_checkout_index < finalize_install_index
    step = next(s for s in finalize["steps"] if "mark-failed" in str(s.get("run", "")))
    assert "BRIEFING_PUSH_TOKEN" in step["env"]
    assert "PLAN_JSON" in step["env"]
    assert "GENERATE_RESULT" in step["env"]
    assert "PUBLISH_RESULT" in step["env"]
    assert "ANTHROPIC_AUTH_TOKEN" not in _all_text(finalize)
    assert "FEISHU_WEBHOOK" not in _all_text(finalize)


def test_briefing_secret_boundaries() -> None:
    jobs = _load("briefing.yml")["jobs"]
    plan_text = _all_text(jobs["plan"])
    generate_text = _all_text(jobs["generate"])
    publish_text = _all_text(jobs["publish"])

    # The plan step reads state with the ephemeral read-only GITHUB_TOKEN.
    assert "github.token" in plan_text
    # Preflight may reference the secret NAMES only to compute existence
    # booleans; the values are never passed to the plan job.
    plan_step = next(step for step in jobs["plan"]["steps"] if step.get("id") == "plan")
    assert plan_step["env"]["HAS_MODEL_KEY"] == "${{ secrets.ANTHROPIC_AUTH_TOKEN != '' }}"
    assert plan_step["env"]["HAS_PUSH_TOKEN"] == "${{ secrets.BRIEFING_PUSH_TOKEN != '' }}"
    assert plan_step["env"]["HAS_FEISHU_WEBHOOK"] == "${{ secrets.FEISHU_WEBHOOK != '' }}"
    for secret in ("ANTHROPIC_AUTH_TOKEN", "BRIEFING_PUSH_TOKEN", "FEISHU_WEBHOOK"):
        assert f"${{{{ secrets.{secret} }}}}" not in plan_text

    # The generation job gets ONLY the model key; no repo push or Feishu secret.
    assert "secrets.ANTHROPIC_AUTH_TOKEN" in generate_text
    assert "BRIEFING_PUSH_TOKEN" not in generate_text
    assert "FEISHU_WEBHOOK" not in generate_text

    # The publish job gets push/webhook credentials, but never the model key.
    assert "secrets.BRIEFING_PUSH_TOKEN" in publish_text
    assert "secrets.FEISHU_WEBHOOK" in publish_text
    assert "ANTHROPIC_AUTH_TOKEN" not in publish_text

    # Read-only checkouts in plan/generate; publish checkout uses the PAT and
    # keeps credentials for git push.
    for job_name in ("plan", "generate"):
        checkouts = [
            step
            for step in jobs[job_name]["steps"]
            if str(step.get("uses", "")).startswith("actions/checkout@")
        ]
        assert len(checkouts) == 1
        assert checkouts[0]["with"]["persist-credentials"] is False
        assert "token" not in checkouts[0]["with"]

    publish_checkouts = [
        step
        for step in jobs["publish"]["steps"]
        if str(step.get("uses", "")).startswith("actions/checkout@")
    ]
    assert len(publish_checkouts) == 2
    early_checkout, push_checkout = publish_checkouts
    assert early_checkout["with"]["persist-credentials"] is False
    assert "token" not in early_checkout["with"]
    assert early_checkout["with"]["ref"] == "main"
    assert push_checkout["with"]["token"] == "${{ secrets.BRIEFING_PUSH_TOKEN }}"
    assert push_checkout["with"]["ref"] == "main"
    assert push_checkout["with"]["fetch-depth"] == 0
    # The PAT checkout must come after pip/artifact steps so install-time code
    # cannot read the token from .git/config.  A read-only checkout must come
    # first so requirements.txt/briefing exist on a fresh runner.
    publish_steps = jobs["publish"]["steps"]
    early_index = publish_steps.index(early_checkout)
    push_index = publish_steps.index(push_checkout)
    install_index = next(
        i
        for i, step in enumerate(publish_steps)
        if step.get("name") == "Install runtime dependencies"
    )
    download_index = next(
        i
        for i, step in enumerate(publish_steps)
        if str(step.get("uses", "")).startswith("actions/download-artifact@")
    )
    assert early_index < install_index
    assert install_index < push_index
    assert download_index < push_index

    # Finalizer gets only the push PAT (to write the state branch), never the
    # model key or the Feishu webhook.
    finalize = jobs["finalize"]
    assert "${{ secrets.BRIEFING_PUSH_TOKEN }}" in _all_text(finalize)
    assert "${{ secrets.ANTHROPIC_AUTH_TOKEN }}" not in _all_text(finalize)
    assert "${{ secrets.FEISHU_WEBHOOK }}" not in _all_text(finalize)


def test_briefing_artifacts_and_timeouts() -> None:
    jobs = _load("briefing.yml")["jobs"]
    uploads = [
        step
        for job in jobs.values()
        for step in job["steps"]
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert len(uploads) == 3
    assert {step["with"]["name"] for step in uploads} == {
        "briefing-output",
        "briefing-raw",
        "briefing-publish",
    }
    assert all(step["with"]["retention-days"] == 90 for step in uploads)
    raw_upload = next(step for step in uploads if step["with"]["name"] == "briefing-raw")
    assert raw_upload["if"] == "always()"
    output_upload = next(step for step in uploads if step["with"]["name"] == "briefing-output")
    assert output_upload["if"] == "success()"
    download = [
        step
        for step in jobs["publish"]["steps"]
        if str(step.get("uses", "")).startswith("actions/download-artifact@")
    ]
    assert len(download) == 1
    assert download[0]["with"]["name"] == "briefing-output"
    assert download[0]["if"] == "needs.generate.result == 'success'"
    assert jobs["plan"]["timeout-minutes"] == 10
    assert jobs["generate"]["timeout-minutes"] == 90
    assert jobs["publish"]["timeout-minutes"] >= 300
    assert jobs["finalize"]["timeout-minutes"] == 10


def test_tag_workflow_creates_snapshot_and_report_tags() -> None:
    text = (WORKFLOWS / "tag.yml").read_text(encoding="utf-8")
    assert "snapshot-$(date +%Y.%m.%d)-${GITHUB_RUN_NUMBER}" in text
    assert "report-weekly-" in text
    assert "report-daily-" in text
    assert 'git diff --name-only --diff-filter=A -z "HEAD^" "HEAD"' in text
