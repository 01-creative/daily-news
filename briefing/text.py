"""报告文本计数：沿用旧推送脚本口径，并补上 URL 边界与 Markdown 代码块处理。

口径：
- 汉字（CJK 基本区 + 扩展 A）逐字计 1；
- 英文/数字连续串计 1 词，串内 `.` `_` `-` 连接的部分算同一个词（如 `CVE-2026-1234`）；
- URL、Markdown 标点/空白、围栏代码块与行内反引号代码不计；
- URL 在非 ASCII 字符（中文、全角标点、弯引号、破折号等）及成对括号的右括号处
  终止，避免把其后的标识符吞进 URL。
"""

from __future__ import annotations

import re

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_WORD_RE = re.compile(r"[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*")

# 围栏代码块：行首（可缩进）3 个以上 ` 或 ~ 开头，直到同种围栏独占一行关闭或文末。
_FENCED_CODE_RE = re.compile(
    r"^[ \t]*(?P<fence>`{3,}|~{3,})[^\r\n]*(?:\r?\n).*?"
    r"(?:^[ \t]*(?P=fence)[ \t]*(?:\r?\n|\Z)|\Z)",
    re.MULTILINE | re.DOTALL,
)

# 行内代码：成对的反引号（支持 ``…`` 里再出现 `）。
_INLINE_CODE_RE = re.compile(r"(`+).*?\1", re.DOTALL)

# URL：仅吃 ASCII 可打印字符，遇到中文/全角标点/弯引号/破折号/空白即止；
# 右括号、引号、尖括号、星号、反引号等常见 Markdown/正文包裹符不作为 URL 内容，
# 这样 `(https://example.com/a)ABC` 或 `“https://example.com/a”ABC` 里的 ABC 仍会被计数。
_URL_RE = re.compile(
    r"https?://(?:\[[0-9A-Fa-f:.]+\])?[A-Za-z0-9\-._~:/?#@!$&(+,;=%]*",
    re.IGNORECASE,
)


def count_units(text: str) -> int:
    """统计报告正文的“汉字 + 英文/数字词”数量。"""
    stripped = _FENCED_CODE_RE.sub(" ", text)
    stripped = _INLINE_CODE_RE.sub(" ", stripped)
    stripped = _URL_RE.sub(" ", stripped)
    return len(_CJK_RE.findall(stripped)) + len(_WORD_RE.findall(stripped))
