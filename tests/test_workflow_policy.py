"""Repository policy: workflows must be least-privilege and pin external actions to commits."""

from __future__ import annotations

import re
from pathlib import Path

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
