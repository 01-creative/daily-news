"""发布前密钥扫描：高置信模式 + 已知密钥值精确匹配。

约束：
- 错误信息只报告来源（文件/行号）与命中的模式名，**不打印密钥值**；
- ``exact_values`` 用于传入真实密钥（GitHub/飞书等），长度不足 8 或空白值被忽略；
- 扫描普通文本与 UTF-8 文本文件；二进制或不可读文件跳过；目录会递归展开。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from pathlib import Path

_MIN_EXACT_VALUE_LENGTH = 8

# 模式顺序即报告顺序。合成测试值务必在测试里运行时拼接，避免把形似密钥的连续
# 字符串写进仓库（push protection 会拦截）。
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "GitHub token",
        re.compile(
            r"(?<![A-Za-z0-9_])(?:"
            r"gh[pousr]_[A-Za-z0-9]{30,}"
            r"|github_pat_[A-Za-z0-9_]{30,}"
            r")(?![A-Za-z0-9_])"
        ),
    ),
    (
        "Feishu webhook URL",
        re.compile(
            r"https?://(?:[A-Za-z0-9-]+\.)*(?:feishu\.cn|larksuite\.com)"
            r"/open-apis/bot/v2/hook/[A-Za-z0-9_-]+",
            re.IGNORECASE,
        ),
    ),
    (
        "AWS access key ID",
        re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])"),
    ),
    (
        "private key header",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----", re.IGNORECASE),
    ),
    (
        "sk- secret",
        re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{20,}"),
    ),
)


class SecretLeakError(ValueError):
    """文本或文件中检测到疑似密钥；消息只含来源/行号/模式名，不含密钥值。"""


def _normalize_exact_values(values: Iterable[str]) -> tuple[str, ...]:
    """过滤空白、过短值并去重；单独传入一个字符串时视为一个值。"""
    source: Iterable[object]
    if isinstance(values, str):
        source = (values,)
    else:
        source = values
    normalized: list[str] = []
    for value in source:
        if not isinstance(value, str):
            continue
        if not value.strip() or len(value) < _MIN_EXACT_VALUE_LENGTH:
            continue
        if value not in normalized:
            normalized.append(value)
    return tuple(normalized)


def _line_of(text: str, index: int) -> int:
    return text.count("\n", 0, index) + 1


def _findings(text: str, exact_values: tuple[str, ...], source: str) -> list[str]:
    """收集命中项（只含来源/行号/模式名）。每个模式每个来源最多报一处。"""
    findings: list[str] = []
    for name, pattern in _PATTERNS:
        match = pattern.search(text)
        if match is not None:
            line = _line_of(text, match.start())
            findings.append(f"{source} 第 {line} 行命中模式「{name}」")
    positions = [position for value in exact_values if (position := text.find(value)) != -1]
    if positions:
        line = _line_of(text, min(positions))
        findings.append(f"{source} 第 {line} 行命中模式「已知密钥值」")
    return findings


def _raise_if_findings(findings: list[str]) -> None:
    if findings:
        raise SecretLeakError("检测到疑似密钥泄漏：" + "；".join(findings))


def scan_text_for_secrets(
    text: str,
    *,
    exact_values: Iterable[str] = (),
    source: str = "output",
) -> None:
    """扫描一段文本；发现疑似密钥抛 ``SecretLeakError``（消息不含密钥值）。"""
    if not isinstance(text, str):
        raise TypeError("text 必须是字符串")
    findings = _findings(text, _normalize_exact_values(exact_values), str(source))
    _raise_if_findings(findings)


def _expand_paths(paths: Iterable[Path]) -> Iterator[Path]:
    """展开输入路径：文件原样产出；目录递归产出其中文件（按路径排序）。"""
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            yield from sorted(child for child in path.rglob("*") if child.is_file())
        else:
            # 普通文件、缺失路径或无权限条目：交给读取阶段决定（读失败即跳过）
            yield path


def _read_text_file(path: Path) -> str | None:
    """读取 UTF-8 文本；缺失、不可读、含 NUL 或非 UTF-8 的文件返回 None。"""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    except OSError:  # pragma: no cover - read_bytes 已覆盖，防御异常文件系统
        return None


def scan_files_for_secrets(
    paths: Iterable[Path],
    *,
    exact_values: Iterable[str] = (),
) -> None:
    """扫描文件/目录中的 UTF-8 文本；发现疑似密钥抛 ``SecretLeakError``。

    - 目录递归扫描；缺失、不可读、二进制（非 UTF-8 或含 NUL）文件跳过；
    - 错误消息报告文件路径、行号与模式名，不含密钥值。
    """
    if isinstance(paths, str | Path):
        paths = (paths,)
    values = _normalize_exact_values(exact_values)
    findings: list[str] = []
    for path in _expand_paths(paths):
        text = _read_text_file(path)
        if text is None:
            continue
        findings.extend(_findings(text, values, str(path)))
    _raise_if_findings(findings)
