"""The legacy push script's word count is the contract behind the 5000-unit limit."""

from __future__ import annotations

import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "daily-briefing" / "feishu_push.py"
SPEC = importlib.util.spec_from_file_location("legacy_feishu_push", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def test_counts_cjk_characters_and_english_words() -> None:
    assert MODULE.count_units("安全 abc 123") == 4


def test_ignores_urls_punctuation_whitespace_and_markdown() -> None:
    text = "**安全**：见 https://example.com/a-b?x=1（ABC_def 2.0）\n\n！"
    assert MODULE.count_units(text) == 4


def test_english_identifier_is_one_word() -> None:
    assert MODULE.count_units("OpenSSH 10.6p2 CVE-2026-123158") == 3
