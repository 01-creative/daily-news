"""briefing.secret_scan 测试：合成假模式（运行时拼接，避免入库形似真实密钥的串）。"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from briefing.secret_scan import (
    SecretLeakError,
    scan_files_for_secrets,
    scan_text_for_secrets,
)

# ---------------------------------------------------------------------------
# 合成假值：用拼接构造，运行时才出现连续模式，仓库文本里不出现完整 key。
# ---------------------------------------------------------------------------


def fake_github_token(prefix: str = "ghp") -> str:
    return f"{prefix}_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


def fake_fine_grained_token() -> str:
    return "github_pat_" + "a" * 22 + "_" + "B" * 59


def fake_feishu_webhook(host: str = "open.feishu.cn") -> str:
    token = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
    return f"https://{host}/open-apis/bot/v2/hook/" + token


def fake_aws_key() -> str:
    return "AKIA" + "A1B2C3D4E5F6G7H8"


def fake_private_key_header(kind: str = "RSA ") -> str:
    return "-----BEGIN " + kind + "PRIVATE KEY-----"


def fake_sk_key() -> str:
    return "sk-" + "proj-A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6"


def fake_exact_secret() -> str:
    return "exact-secret-value-" + "9f8e7d6c5b4a"


# 普通内容：URL、Feishu 文档链接、哈希、英文词与短前缀都不应误报。
SAFE_TEXT = """\
# 周报正文
来源：https://github.com/acme/weekly/pull/128 与 https://example.com/news/2026/12/28
文档：https://open.feishu.cn/document/server-docs/im-v1/message/create
哈希：sha256=9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08
术语：task-management、risk-assessment、disk-usage、sk-learn、desk-lamp
短示例：ghp_short、github_pat_short、AKIA1234、sk-short、-----BEGIN CERTIFICATE-----
代理路径：https://example.com/open-apis/bot/v2/hook/abc（非飞书域名，不是 webhook）
"""


# ---------------------------------------------------------------------------
# scan_text_for_secrets：各模式命中，错误不泄漏密钥值
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("secret", "pattern_name"),
    [
        (fake_github_token("ghp"), "GitHub token"),
        (fake_github_token("gho"), "GitHub token"),
        (fake_github_token("ghu"), "GitHub token"),
        (fake_github_token("ghs"), "GitHub token"),
        (fake_github_token("ghr"), "GitHub token"),
        (fake_fine_grained_token(), "GitHub token"),
        (fake_feishu_webhook("open.feishu.cn"), "Feishu webhook URL"),
        (fake_feishu_webhook("open.larksuite.com"), "Feishu webhook URL"),
        (fake_aws_key(), "AWS access key ID"),
        (fake_private_key_header("RSA "), "private key header"),
        (fake_private_key_header("EC "), "private key header"),
        (fake_private_key_header("OPENSSH "), "private key header"),
        (fake_private_key_header(""), "private key header"),
        (fake_sk_key(), "sk- secret"),
    ],
)
def test_text_pattern_hits_report_source_line_and_name_without_value(
    secret: str, pattern_name: str
) -> None:
    text = f"第一行\n\n{secret}\n结束"

    with pytest.raises(SecretLeakError) as excinfo:
        scan_text_for_secrets(text, source="report.md")

    message = str(excinfo.value)
    assert "report.md" in message
    assert "第 3 行" in message
    assert pattern_name in message
    assert secret not in message
    assert "***" not in message  # 不打印值，也不需要脱敏占位泄露长度


def test_default_source_is_output() -> None:
    with pytest.raises(SecretLeakError) as excinfo:
        scan_text_for_secrets("x\n" + fake_github_token())
    assert "output" in str(excinfo.value)


def test_exact_values_hit_reports_line_and_never_value() -> None:
    secret = fake_exact_secret()
    text = f"line one\nline two\nprefix {secret} suffix"

    with pytest.raises(SecretLeakError) as excinfo:
        scan_text_for_secrets(text, exact_values=[secret], source="archive.md")

    message = str(excinfo.value)
    assert "archive.md" in message
    assert "第 3 行" in message
    assert "已知密钥值" in message
    assert secret not in message


def test_exact_values_ignore_blank_and_short_and_non_string() -> None:
    short = "1234567"  # 7 字符，低于阈值 8
    whitespace = " " * 12
    # 假值里故意包含这些短串/空白/非字符串，都不应触发。
    scan_text_for_secrets(
        f"short={short} blank=[{whitespace}] ok",
        exact_values=["", "   ", short, whitespace, None, 12345],  # type: ignore[list-item]
    )


def test_exact_value_of_exactly_eight_chars_is_detected() -> None:
    value = "12345678"
    with pytest.raises(SecretLeakError) as excinfo:
        scan_text_for_secrets(f"a {value} b", exact_values=[value])
    assert value not in str(excinfo.value)
    assert "已知密钥值" in str(excinfo.value)


def test_exact_values_accepts_a_single_string() -> None:
    secret = fake_exact_secret()
    with pytest.raises(SecretLeakError):
        scan_text_for_secrets(f"prefix {secret}", exact_values=secret)


def test_exact_value_matching_is_case_sensitive() -> None:
    # 精确值只做大小写敏感的原文匹配；大写变体不误报。
    secret = fake_exact_secret()
    scan_text_for_secrets(secret.upper(), exact_values=[secret])


def test_multiple_patterns_are_all_reported_in_order_and_without_values() -> None:
    github = fake_github_token()
    feishu = fake_feishu_webhook()
    aws = fake_aws_key()
    text = f"intro\ngithub: {github}\nfeishu: {feishu}\naws: {aws}\n"

    with pytest.raises(SecretLeakError) as excinfo:
        scan_text_for_secrets(text, source="merged.md")

    message = str(excinfo.value)
    for label in ("GitHub token", "Feishu webhook URL", "AWS access key ID"):
        assert label in message
    assert "第 2 行" in message
    assert "第 3 行" in message
    assert "第 4 行" in message
    assert "merged.md" in message
    assert github not in message
    assert feishu not in message
    assert aws not in message
    assert message.index("GitHub token") < message.index("Feishu webhook URL")
    assert message.index("Feishu webhook URL") < message.index("AWS access key ID")


def test_clean_text_with_urls_hashes_and_words_passes() -> None:
    scan_text_for_secrets(SAFE_TEXT)
    scan_text_for_secrets(SAFE_TEXT + SAFE_TEXT)


@pytest.mark.parametrize(
    "text",
    [
        "ghp_short and github_pat_short",
        "ghp_" + "A" * 29,  # 比经典 token 的 36 位短
        "github_pat_" + "a" * 20,
        "AKIA1234",  # 缺 16 位后缀
        "AKIA" + "a" * 16,  # 真实 AKIA 后缀为大写
        "AKIA" + "A" * 15,
        "AKIA" + "A" * 17,  # 超长也不是合法 AKIA
        "prefixAKIA" + "A" * 16,
        "-----BEGIN CERTIFICATE-----",
        "-----BEGIN PUBLIC KEY-----",
        "sk-short",
        "task-management and risk-assessment and disk-usage",
        "https://example.com/open-apis/bot/v2/hook/abc",
    ],
)
def test_lookalikes_do_not_false_positive(text: str) -> None:
    scan_text_for_secrets(text)


def test_non_string_text_rejected() -> None:
    with pytest.raises(TypeError):
        scan_text_for_secrets(123)  # type: ignore[arg-type]


def test_secret_leak_error_is_value_error() -> None:
    assert issubclass(SecretLeakError, ValueError)


# ---------------------------------------------------------------------------
# scan_files_for_secrets：路径、行号、递归、跳过二进制、exact_values 生成器
# ---------------------------------------------------------------------------


def test_scan_files_reports_path_line_and_pattern_without_value(tmp_path: Path) -> None:
    secret = fake_feishu_webhook()
    path = tmp_path / "reports" / "weekly.md"
    path.parent.mkdir()
    path.write_text(f"# 周报\n\n正文 {secret}\n", encoding="utf-8")

    with pytest.raises(SecretLeakError) as excinfo:
        scan_files_for_secrets([path])

    message = str(excinfo.value)
    assert str(path) in message
    assert "第 3 行" in message
    assert "Feishu webhook URL" in message
    assert secret not in message


def test_scan_files_accepts_a_single_path(tmp_path: Path) -> None:
    path = tmp_path / "leak.md"
    path.write_text(fake_aws_key(), encoding="utf-8")
    with pytest.raises(SecretLeakError) as excinfo:
        scan_files_for_secrets(path)
    assert str(path) in str(excinfo.value)


def test_scan_files_skips_binary_missing_and_nul_files(tmp_path: Path) -> None:
    safe = tmp_path / "safe.md"
    safe.write_text(SAFE_TEXT, encoding="utf-8")
    # 非 UTF-8 二进制文件，即使字节里藏着 token 也跳过
    binary = tmp_path / "binary.dat"
    binary.write_bytes(b"\xff\xfe\x00" + fake_feishu_webhook().encode("utf-8"))
    # 能按 UTF-8 解码但含 NUL：按二进制跳过
    nul = tmp_path / "nul.dat"
    nul.write_bytes(b"\x00" + fake_github_token().encode("utf-8"))
    missing = tmp_path / "missing.md"

    scan_files_for_secrets([safe, binary, nul, missing, tmp_path / "no-such-dir"])


def test_scan_files_recurses_directories_aggregates_and_orders_findings(tmp_path: Path) -> None:
    github = fake_github_token()
    aws = fake_aws_key()
    feishu = fake_feishu_webhook()
    clean = tmp_path / "a" / "clean.md"
    clean.parent.mkdir()
    clean.write_text(SAFE_TEXT, encoding="utf-8")
    first = tmp_path / "b" / "sub" / "leak.md"
    first.parent.mkdir(parents=True)
    first.write_text(f"ok\n{github}\nmid\n{aws}\n", encoding="utf-8")
    second = tmp_path / "c" / "leak2.md"
    second.parent.mkdir()
    second.write_text(f"{feishu}\n", encoding="utf-8")

    with pytest.raises(SecretLeakError) as excinfo:
        scan_files_for_secrets([tmp_path])

    message = str(excinfo.value)
    assert str(first) in message
    assert str(second) in message
    assert "GitHub token" in message
    assert "AWS access key ID" in message
    assert "Feishu webhook URL" in message
    assert "第 2 行" in message
    assert "第 4 行" in message
    assert str(clean) not in message
    for secret in (github, aws, feishu):
        assert secret not in message
    # 目录内按路径排序，报告顺序稳定。
    assert message.index(str(first)) < message.index(str(second))


def test_scan_files_exact_values_generator_consumed_once_across_files(tmp_path: Path) -> None:
    secret = fake_exact_secret()
    clean = tmp_path / "clean.md"
    clean.write_text("nothing here\n", encoding="utf-8")
    leak = tmp_path / "leak.md"
    leak.write_text(f"line1\nline2 {secret}\n", encoding="utf-8")

    def values() -> Iterator[str]:
        yield ""
        yield "short"
        yield secret

    with pytest.raises(SecretLeakError) as excinfo:
        scan_files_for_secrets([clean, leak], exact_values=values())

    message = str(excinfo.value)
    assert str(leak) in message
    assert "第 2 行" in message
    assert "已知密钥值" in message
    assert secret not in message


def test_scan_files_clean_directory_and_empty_input_pass(tmp_path: Path) -> None:
    (tmp_path / "safe.md").write_text(SAFE_TEXT, encoding="utf-8")
    (tmp_path / "notes.txt").write_text("普通说明文字\n", encoding="utf-8")
    scan_files_for_secrets([tmp_path])
    scan_files_for_secrets([])
    scan_files_for_secrets([], exact_values=[fake_exact_secret()])
