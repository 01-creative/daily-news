"""文本计数：汉字逐字、英文/数字按词，URL/Markdown/代码不计。"""

from __future__ import annotations

import pytest

from briefing.text import count_units


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("安全 abc 123", 4),
        ("**安全**：见 https://example.com/a-b?x=1（ABC_def 2.0）\n\n！", 5),
        ("OpenSSH 10.6p2 CVE-2026-123158", 3),
    ],
)
def test_legacy_contract_is_preserved(text: str, expected: int) -> None:
    assert count_units(text) == expected


def test_cjk_extension_a_range_is_counted() -> None:
    # 旧口径的汉字范围是 U+3400-U+4DBF 与 U+4E00-U+9FFF
    assert count_units("\u3400\u4dbf\u4e00\u9fff") == 4


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("用 Python3 写 CVE-2026-1234 分析", 6),
        ("漏洞CVE-2026-1234影响", 5),
        ("安全，可靠。ABC：DEF；GHI", 7),
        ("安全（ABC）DEF", 4),
        ("ABC，DEF", 2),
        ("看 https://example.com/a，后续 ABC", 4),
        ("详见https://example.com/a后续", 4),
    ],
)
def test_mixed_chinese_english_and_fullwidth_punctuation(text: str, expected: int) -> None:
    assert count_units(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("CVE-2026-123158", 1),
        ("v1.2.3", 1),
        ("code_name", 1),
        ("2026-12-28", 1),
        ("a_b a-b a.b", 3),
        ("a__b", 2),
        ("foo- bar", 2),
        ("CVE-2026-123158、CVE-2026-000001", 2),
    ],
)
def test_identifier_internal_separators_join_into_one_word(text: str, expected: int) -> None:
    assert count_units(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("https://example.com/a?x=1&y=2#frag", 0),
        ("https://example.com/%E5%AE%89%E5%85%A8", 0),
        ("HTTPS://example.com/X", 0),
        ("http://[::1]:8080/x", 0),
        ("https://example.com/a。ABC", 1),
        ("https://example.com/a，ABC", 1),
        ("https://example.com/a：说明", 2),
        ("https://example.com/a—ABC", 1),
        ("https://example.com/a…ABC", 1),
        ("https://example.com/a\u3000ABC", 1),
        ("看“https://example.com/a”ABC", 2),
        ("（https://example.com/a）ABC", 1),
        ("(https://example.com/a)ABC", 1),
        ("[https://example.com/a]ABC", 1),
        ("<https://example.com/a>ABC", 1),
        ("[公告](https://example.com/a) **重点**", 4),
        ("见 https://a.example/x 与 https://b.example/y 完", 3),
        ("来源 https://example.com/a. 完", 3),
    ],
)
def test_url_terminates_at_non_ascii_and_wrapping_punctuation(
    text: str, expected: int
) -> None:
    assert count_units(text) == expected


def test_fenced_code_block_is_ignored() -> None:
    text = "前文\n```python\nprint('安全')  # code_only 123\n```\n后文"
    assert count_units(text) == 4


def test_tilde_and_crlf_fenced_blocks_are_ignored() -> None:
    assert count_units("甲\n~~~\ncode word 安全\n~~~\n乙") == 2
    assert count_units("前文\r\n```python\r\ncode 安全\r\n```\r\n后文") == 4
    assert count_units("   ```\nindented fence 安全\n   ```") == 0


def test_multiple_fenced_blocks_do_not_swallow_between_text() -> None:
    text = "甲\n```\ncode\n```\n乙\n```\ncode2\n```\n丙"
    assert count_units(text) == 3


def test_unclosed_fence_treats_rest_of_text_as_code() -> None:
    assert count_units("开头\n```\ncode abc\n未闭合") == 2


def test_backticks_inside_fence_do_not_leak_into_inline_code() -> None:
    text = "前\n```\ninline `code` 安全\n```\n后"
    assert count_units(text) == 2


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("见 `https://example.com/x` 与 `code_name` 完", 3),
        ("用 ``a ` b`` 说明", 3),
        ("foo`bar`baz", 2),
        ("`**not_bold**`", 0),
        ("`CVE-2026-1234`后", 1),
        ("a `x` b", 2),
    ],
)
def test_inline_code_is_ignored_without_gluing_neighbours(text: str, expected: int) -> None:
    assert count_units(text) == expected


def test_markdown_symbols_are_not_counted() -> None:
    text = (
        "## 标题\n"
        "- **要点**：`code`、[链接](https://example.com) 与 `code`\n"
        "| 栏目 | 说明 |\n"
        "> 引用"
    )
    assert count_units(text) == 13
    assert count_units("| 漏洞 | CVE-2026-1234 |") == 3


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", 0),
        (" \n\t\r\n", 0),
        ("。，！？：；（）【】“”‘’—…", 0),
        ("---\n***\n___", 0),
    ],
)
def test_empty_and_punctuation_only_text_counts_zero(text: str, expected: int) -> None:
    assert count_units(text) == expected
