"""Validation of agent-authored briefing reports (raw state).

``validate_report`` validates a raw report section by section so a bad item in
one section does not fail the others (the pipeline publishes valid sections and
reports failed ones as missing).  Every error string starts with a path such as
``vulnerabilities[0].sources[0].url`` or ``judgment.text``.

Validation layers, in order:

1. JSON Schema per section (``briefing.schemas``) plus report-level envelope.
2. First-published time window (or daily ``"unknown"``, which skips the window
   but forbids reusing seen URLs/vulnerability IDs and forbids ``follow_up``).
3. Source URLs: http(s), ASCII host only (no IDN/invisible characters), no
   userinfo, not localhost/loopback/private/link-local, and normalized URL
   present in ``evidence_urls``.
4. Reuse of source URLs or vulnerability IDs (CVE / CNVD / CNNVD / GHSA, from
   ``cve_ids`` / ``title``) seen in
   ``previous_reports`` requires ``follow_up=true`` with a non-empty
   ``follow_up_reason`` (except daily ``"unknown"`` items, which may not reuse
   anything at all).
5. Safety: raw HTML tags, inline event handlers and ``javascript:``/``data:``
   links in text fields fail the section (source URLs are checked by URL
   safety instead); the optional daily ``summary`` is reported as a global
   error.
6. Empty-section rule (``items`` empty <=> non-empty ``empty_note``).
7. ``status == "disputed"`` requires a non-empty ``status_note``.

Errors are deterministic: same input yields the same order and text.
"""

from __future__ import annotations

import ipaddress
import re
import unicodedata
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, tzinfo
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

from briefing import schemas


@dataclass(frozen=True)
class SectionValidation:
    """Validation outcome for one section (or the weekly judgment)."""

    name: str
    ok: bool
    errors: tuple[str, ...]
    item_count: int = 0


@dataclass(frozen=True)
class ValidationResult:
    """Per-section validation outcome plus report-level (global) errors."""

    sections: dict[str, SectionValidation]
    global_errors: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        """True only when at least one section was validated and nothing failed."""
        return (
            bool(self.sections)
            and not self.global_errors
            and all(section.ok for section in self.sections.values())
        )


_SECTION_VALIDATORS: dict[tuple[str, str], Draft202012Validator] = {
    (report_type, name): Draft202012Validator(schema)
    for report_type, sections in schemas.SECTION_SCHEMAS.items()
    for name, schema in sections.items()
}
_ENVELOPE_VALIDATORS: dict[str, Draft202012Validator] = {
    field: Draft202012Validator(schema)
    for field, schema in schemas.ENVELOPE_SCHEMAS.items()
}

_REQUIRED_RE = re.compile(r"'([^']+)' is a required property")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_VULN_ID_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    r"CVE-\d{4}-\d{4,}"
    r"|CNVD-\d{4}-\d{4,}"
    # CNNVD uses YYYYMM (6 digits) today, but historical reports also contain
    # YYYY (4-digit) IDs such as CNNVD-2026-32826384; accept both.
    r"|CNNVD-\d{4,6}-\d{4,}"
    r"|GHSA-[A-Za-z0-9]{4}-[A-Za-z0-9]{4}-[A-Za-z0-9]{4}"
    r")(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_URL_RE = re.compile(
    r"https?://[^\s<>\"'`\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]+",
    re.IGNORECASE,
)
_ASCII_HOST_RE = re.compile(r"^[A-Za-z0-9._:-]+$")

# ---------------------------------------------------------------------------
# Safety scan (raw HTML / dangerous links)
# ---------------------------------------------------------------------------

# Known HTML element names, including the dangerous ones called out explicitly
# in the taskbook (script, iframe, object, img, svg, ...).  We deliberately do
# not treat every ``<word>`` as a tag, so C++ templates such as vector<int> do
# not false-positive.
_HTML_TAGS: tuple[str, ...] = (
    "a", "abbr", "address", "applet", "area", "article", "aside", "audio", "b",
    "base", "basefont", "bdi", "bdo", "bgsound", "big", "blink", "blockquote",
    "body", "br", "button", "canvas", "caption", "center", "cite", "code", "col",
    "colgroup", "data", "datalist", "dd", "del", "details", "dfn", "dialog", "dir",
    "div", "dl", "dt", "em", "embed", "fieldset", "figcaption", "figure", "font",
    "footer", "form", "frame", "frameset", "h1", "h2", "h3", "h4", "h5", "h6",
    "head", "header", "hgroup", "hr", "html", "i", "iframe", "image", "img",
    "input", "ins", "isindex", "kbd", "keygen", "label", "legend", "li", "link",
    "listing", "main", "map", "mark", "marquee", "math", "menu", "menuitem",
    "meta", "meter", "nav", "nextid", "nobr", "noembed", "noframes", "noscript",
    "object", "ol", "optgroup", "option", "output", "p", "param", "picture",
    "plaintext", "portal", "pre", "progress", "q", "rb", "rp", "rt", "rtc",
    "ruby", "s", "samp", "script", "search", "section", "select", "slot", "small",
    "source", "spacer", "span", "strike", "strong", "style", "sub", "summary",
    "sup", "svg", "table", "tbody", "td", "template", "textarea", "tfoot", "th",
    "thead", "time", "title", "tr", "track", "tt", "u", "ul", "var", "video",
    "wbr", "xmp",
)
_HTML_TAG_RE = re.compile(r"</?(?:" + "|".join(_HTML_TAGS) + r")\b", re.IGNORECASE)
_HTML_DECL_RE = re.compile(r"<!\s*(?:doctype|--|\[cdata\[)", re.IGNORECASE)
_HTML_EVENT_RE = re.compile(
    r"\bon(?:"
    r"abort|afterprint|animation\w*|auxclick|beforeprint|beforeunload|blur|"
    r"canplay|canplaythrough|change|click|close|contextmenu|copy|cut|"
    r"dblclick|drag\w*|drop|durationchange|ended|error|focus\w*|input|invalid|"
    r"key\w+|load\w*|mousedown|mouseenter|mouseleave|mousemove|mouseout|mouseover|"
    r"mouseup|mousewheel|paste|pause|play\w*|pointer\w+|progress|ratechange|"
    r"reset|resize|scroll|search|seeked|seeking|select|show|stalled|submit|"
    r"suspend|timeupdate|toggle|touch\w+|transition\w+|unload|volumechange|"
    r"waiting|wheel"
    r")\s*=",
    re.IGNORECASE,
)
_DANGEROUS_URL_RE = re.compile(r"\b(?:javascript|vbscript):|\bdata:\S", re.IGNORECASE)


def _unsafe_reasons(text: str) -> tuple[str, ...]:
    reasons: list[str] = []
    if _HTML_TAG_RE.search(text) or _HTML_DECL_RE.search(text):
        reasons.append("原始 HTML 标签")
    if _HTML_EVENT_RE.search(text):
        reasons.append("HTML 事件属性")
    if _DANGEROUS_URL_RE.search(text):
        reasons.append("javascript:/data: 链接")
    return tuple(reasons)


def _iter_strings(value: object, path: str) -> Iterator[tuple[str, str]]:
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, Mapping):
        for key, child in value.items():
            yield from _iter_strings(child, f"{path}.{key}")
    elif isinstance(value, list | tuple):
        for index, child in enumerate(value):
            yield from _iter_strings(child, f"{path}[{index}]")


# ---------------------------------------------------------------------------
# URL normalization and source checks
# ---------------------------------------------------------------------------

_TRAILING_PUNCTUATION = ".,;:!?'\"`*。，；：！？、…”“’"
_TRAILING_CLOSERS: dict[str, str] = {
    ")": "(",
    "]": "[",
    "}": "{",
    ">": "<",
    "）": "（",
    "】": "【",
    "」": "「",
    "』": "『",
    "》": "《",
    "〕": "〔",
    "〉": "〈",
}


_LEADING_CLOSERS: dict[str, str] = {
    opener: closer for closer, opener in _TRAILING_CLOSERS.items()
}
_WRAPPER_CHARS = "*\"'`“”‘’"


def _strip_url_edges(raw: str) -> str:
    """Drop wrapping brackets/quotes and trailing sentence punctuation."""
    value = raw.strip()
    while value:
        before = value
        while value and value[0] in _WRAPPER_CHARS:
            value = value[1:].lstrip()
        if not value:
            break
        # Wrapping pair such as ``(url)``, ``<url>`` or ``[url]``, or an
        # unmatched opener as in ``(url``.
        opener = value[0]
        closer = _LEADING_CLOSERS.get(opener)
        if closer is not None:
            if value[-1] == closer:
                value = value[1:-1].strip()
                continue
            if value.count(opener) > value.count(closer):
                value = value[1:].lstrip()
                continue
        last = value[-1]
        if last in _TRAILING_PUNCTUATION:
            value = value[:-1].rstrip()
            continue
        opener_of_last = _TRAILING_CLOSERS.get(last)
        if opener_of_last is not None and value.count(last) > value.count(opener_of_last):
            value = value[:-1].rstrip()
            continue
        if value == before:
            break
    return value


def _has_hidden_or_control(value: str) -> bool:
    """True if the text contains whitespace, controls or format/invisible chars."""
    return any(ch.isspace() or unicodedata.category(ch)[0] == "C" for ch in value)


def normalize_url(raw: str) -> str:
    """Normalize an http(s) URL so equivalent spellings compare equal.

    Handles surrounding whitespace/angle brackets, host case, default ports,
    fragments, trailing slashes and trailing sentence punctuation (including
    unbalanced closing brackets from Markdown).  Raises ``ValueError`` for
    non-http(s) URLs, userinfo, missing host, whitespace, backslashes and
    malformed URLs.  Hosts must be ASCII (punycode ``xn--...`` is fine): IDN
    lookalikes, Unicode dot/digit variants and invisible/format characters are
    rejected here so evidence normalization, source checks and reuse detection
    all apply the same rule.  Host safety (private/loopback ranges) is checked
    separately so callers can normalize public evidence/prior-report URLs too.
    """
    if not isinstance(raw, str):
        raise TypeError("URL 必须是字符串")
    value = _strip_url_edges(raw)
    if not value:
        raise ValueError("URL 为空")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise ValueError("URL 包含空白或控制字符")
    if "\\" in value:
        raise ValueError("URL 包含反斜杠")
    try:
        parts = urlsplit(value)
    except ValueError as exc:
        # Some Unicode host spellings are rejected by urllib's own NFKC check
        # before our host validation runs; keep the actionable IDN message.
        if any(ord(ch) > 0x7F for ch in value):
            raise ValueError(
                "主机名包含非 ASCII 或不可见字符，不支持 IDN；请使用 ASCII/punycode 域名"
            ) from exc
        raise ValueError(f"URL 无法解析（{exc}）") from exc
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"只允许 http/https 协议，实际为 {parts.scheme or '空'}")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError("不允许包含用户名或密码（userinfo）")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError("端口非法") from exc
    host = parts.hostname
    if not host:
        raise ValueError("缺少主机名")
    if any(ord(ch) > 0x7F for ch in host):
        raise ValueError(
            "主机名包含非 ASCII 或不可见字符，不支持 IDN；请使用 ASCII/punycode 域名"
        )
    if "%" in host:
        raise ValueError("主机名包含百分号编码，不支持")
    if not _ASCII_HOST_RE.fullmatch(host):
        raise ValueError("主机名包含非法字符")
    if "<" in value or ">" in value:
        raise ValueError("URL 包含 HTML 标记字符（< 或 >）")
    if _has_hidden_or_control(value):
        raise ValueError("URL 包含空白、控制或不可见格式字符")
    host = host.rstrip(".").lower()
    if not host:
        raise ValueError("缺少主机名")
    default_port = 443 if scheme == "https" else 80
    netloc = f"[{host}]" if ":" in host else host
    if port is not None and port != default_port:
        netloc = f"{netloc}:{port}"
    path = (parts.path or "/").rstrip("/") or "/"
    return urlunsplit((scheme, netloc, path, parts.query, ""))


def _parse_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    candidate = host.split("%", 1)[0]
    try:
        return ipaddress.ip_address(candidate)
    except ValueError:
        return None


_NUMERIC_HOST_LABEL_RE = re.compile(r"^(?:0[xX][0-9a-fA-F]+|[0-9]+)$")


def _looks_like_numeric_host(host: str) -> bool:
    labels = host.split(".")
    return bool(labels) and all(_NUMERIC_HOST_LABEL_RE.fullmatch(label) for label in labels)


def _host_problem(normalized: str) -> str | None:
    """Return why a normalized source URL's host is unsafe, or None if public."""
    parts = urlsplit(normalized)
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        return "缺少主机名"
    if host == "localhost" or host.endswith(".localhost") or host == "localhost.localdomain":
        return f"主机 {host} 属于本地地址"
    ip = _parse_ip(host)
    if ip is not None:
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if ip.is_loopback:
            return f"主机 {host} 是环回地址"
        if ip.is_unspecified:
            return f"主机 {host} 是未指定地址"
        if ip.is_link_local:
            return f"主机 {host} 是链路本地地址"
        if ip.is_private:
            return f"主机 {host} 是私网地址"
        if ip.is_multicast:
            return f"主机 {host} 是多播地址"
        if ip.is_reserved or not ip.is_global:
            return f"主机 {host} 不是公网地址"
        return None
    if _looks_like_numeric_host(host):
        return f"主机 {host} 疑似 IP 地址写法"
    return None


def _check_source_url(raw_url: str) -> tuple[str | None, str | None]:
    try:
        normalized = normalize_url(raw_url)
    except ValueError as exc:
        return None, f"来源 URL 不安全（{exc}）"
    problem = _host_problem(normalized)
    if problem is not None:
        return None, f"来源 URL 不安全（{problem}）"
    return normalized, None


def _collect_urls(text: str) -> set[str]:
    urls: set[str] = set()
    for raw in _URL_RE.findall(text):
        try:
            urls.add(normalize_url(raw))
        except ValueError:
            continue
    return urls


def _collect_vuln_ids(text: str) -> set[str]:
    return {match.upper() for match in _VULN_ID_RE.findall(text)}


def _collect_evidence(evidence_urls: Iterable[str]) -> set[str]:
    evidence: set[str] = set()
    for raw in evidence_urls:
        if not isinstance(raw, str):
            raise TypeError("evidence_urls 的元素必须是字符串")
        try:
            evidence.add(normalize_url(raw))
        except ValueError:
            continue
    return evidence


def _collect_previous(previous_reports: Sequence[str]) -> tuple[set[str], set[str]]:
    seen_urls: set[str] = set()
    seen_ids: set[str] = set()
    for text in previous_reports:
        if not isinstance(text, str):
            raise TypeError("previous_reports 的元素必须是字符串")
        seen_urls.update(_collect_urls(text))
        seen_ids.update(_collect_vuln_ids(text))
    return seen_urls, seen_ids


def _item_vuln_ids(item: Mapping[str, Any]) -> set[str]:
    """CVE/CNVD/CNNVD/GHSA IDs that identify this item.

    Only ``cve_ids`` and the title are considered; free-text mentions elsewhere
    (e.g. comparing a new bug with an old CVE) do not make the item a follow-up.
    """
    ids: set[str] = set()
    cve_ids = item.get("cve_ids")
    if isinstance(cve_ids, list):
        for value in cve_ids:
            if isinstance(value, str):
                ids.update(_collect_vuln_ids(value))
    title = item.get("title")
    if isinstance(title, str):
        ids.update(_collect_vuln_ids(title))
    return ids


# ---------------------------------------------------------------------------
# Schema error formatting
# ---------------------------------------------------------------------------


def _json_type_name(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int | float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list | tuple):
        return "array"
    if isinstance(value, Mapping):
        return "object"
    return type(value).__name__


def _join_path(prefix: str, parts: Iterable[object]) -> str:
    path = prefix
    for part in parts:
        if isinstance(part, int):
            path += f"[{part}]"
        else:
            path += f".{part}"
    return path


def _section_error_path(section: str, absolute_path: Sequence[object]) -> str:
    """Render a section schema error path as ``vulnerabilities[0].field``."""
    parts = list(absolute_path)
    if parts and parts[0] == "items":
        out = section
        rest = parts[1:]
        if rest and isinstance(rest[0], int):
            out += f"[{rest[0]}]"
            rest = rest[1:]
        return _join_path(out, rest)
    return _join_path(section, parts)


def _describe_extra_fields(error: ValidationError) -> str:
    extra: list[str] = []
    if isinstance(error.instance, Mapping) and isinstance(error.schema, Mapping):
        known = error.schema.get("properties")
        if isinstance(known, Mapping):
            extra = sorted(str(key) for key in error.instance if key not in known)
    if extra:
        return "不支持的字段: " + ", ".join(extra)
    return error.message


def _describe_error(error: ValidationError) -> str:
    validator = error.validator
    if validator == "required":
        match = _REQUIRED_RE.search(error.message)
        if match:
            return f"缺少必填字段 {match.group(1)}"
        return error.message
    if validator == "additionalProperties":
        return _describe_extra_fields(error)
    if validator == "type":
        expected = error.validator_value
        if isinstance(expected, list):
            expected_text = "/".join(str(item) for item in expected)
        else:
            expected_text = str(expected)
        return f"类型应为 {expected_text}（实际为 {_json_type_name(error.instance)}）"
    if validator == "enum":
        allowed_text = " / ".join(str(item) for item in error.validator_value)
        return f"取值必须是 {allowed_text} 之一（实际为 {error.instance!r}）"
    if validator == "minLength":
        limit = int(error.validator_value)
        if limit <= 1:
            return "不能为空"
        return f"长度不能少于 {limit} 字符（当前 {len(error.instance)} 字符）"
    if validator == "maxLength":
        limit = int(error.validator_value)
        return f"超过最大长度 {limit}（当前 {len(error.instance)} 字符）"
    if validator == "pattern":
        pattern = error.validator_value
        if pattern == schemas.NONBLANK_PATTERN:
            return "不能为空或仅空白"
        if pattern == schemas.VULN_ID_PATTERN:
            return (
                "漏洞编号格式应为 CVE-/CNVD-/CNNVD-/GHSA- 开头"
                "（仅字母、数字与连字符，最长 64 字符）"
            )
        return f"格式不匹配 {pattern}"
    if validator in ("minItems", "maxItems"):
        limit = int(error.validator_value)
        actual = len(error.instance)
        if validator == "minItems":
            return f"至少需要 {limit} 项（当前 {actual} 项）"
        return f"最多允许 {limit} 项（当前 {actual} 项）"
    return error.message


# ---------------------------------------------------------------------------
# Time window checks
# ---------------------------------------------------------------------------


def _parse_published(value: str, window_tz: tzinfo) -> date | datetime:
    if _DATE_ONLY_RE.fullmatch(value):
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"非法日期（{exc}）") from exc
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("格式应为 YYYY-MM-DD、YYYY-MM-DD HH:MM 或 ISO8601") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=window_tz)
    return parsed


def _check_first_published(
    raw: str,
    prefix: str,
    *,
    report_type: str,
    window_start: datetime,
    window_end: datetime,
) -> tuple[str | None, bool]:
    """Check one ``first_published`` value.

    Returns ``(error, unknown)`` where ``unknown`` is True only for a daily item
    using the literal ``"unknown"`` (window check skipped, dedupe handled by
    the caller).
    """
    value = raw.strip()
    if value.lower() == "unknown":
        if value != "unknown":
            return (
                f"{prefix}.first_published: 只支持小写字符串 'unknown'（当前为 {raw!r}）",
                False,
            )
        if report_type == "daily":
            return None, True
        return (
            f"{prefix}.first_published: 周报不允许 first_published='unknown'（仅日报可用）",
            False,
        )
    window_tz = window_start.tzinfo
    if window_tz is None:  # pragma: no cover - guarded by validate_report
        raise ValueError("window_start 必须带时区")
    try:
        parsed = _parse_published(value, window_tz)
    except ValueError as exc:
        return f"{prefix}.first_published: 无法解析首次公开时间 {raw!r}（{exc}）", False
    if isinstance(parsed, datetime):
        if not (window_start <= parsed <= window_end):
            return (
                f"{prefix}.first_published: 首次公开时间 {raw!r} 不在时间窗 "
                f"[{window_start.isoformat()}, {window_end.isoformat()}] 内"
            ), False
        return None, False
    start_date = window_start.astimezone(window_tz).date()
    end_date = window_end.astimezone(window_tz).date()
    if not (start_date <= parsed <= end_date):
        return (
            f"{prefix}.first_published: 首次公开日期 {raw!r} 不在日期区间 "
            f"{start_date.isoformat()}..{end_date.isoformat()} 内"
        ), False
    return None, False


# ---------------------------------------------------------------------------
# Semantic checks
# ---------------------------------------------------------------------------

_EMPTY_NOTE_EMPTY_ITEMS = "items 为空时 empty_note 必须是非空说明"
_EMPTY_NOTE_NONEMPTY_ITEMS = "items 非空时 empty_note 必须为 null 或空字符串"

#: Legacy form labels that must not lead a prose field (the renderer emits no
#: field labels; a model echoing "是什么：..." would leak the form into the
#: public report).  Matches at the start of a field or after a line break.
_FORM_LABEL_PREFIX_RE = re.compile(
    r"(?:^|[\n。！？.!?；;])[ \t]*(?:#{1,6}[ \t]*|[-*+][ \t]*|\d+[.)][ \t]*)?"
    r"(?:是什么|为什么重要|现在能做什么|贡献|边界|状态|前提(?:/不受影响)?|"
    r"发生了什么|跟进|标题|背景/时间线|技术/事件拆解|影响/争议/未知|下一步观察)"
    r"[ \t]*[：:]",
    re.MULTILINE,
)


def has_form_label_prefix(text: str) -> bool:
    """True when rendered prose would contain a legacy fill-in label."""
    return bool(_FORM_LABEL_PREFIX_RE.search(text))


def _unsafe_errors(path: str, text: str) -> list[str]:
    reasons = _unsafe_reasons(text)
    if not reasons:
        return []
    return [f"{path}: 含不允许的内容（{'、'.join(reasons)}）"]


def _reuse_details(urls: Sequence[str], ids: Sequence[str]) -> str:
    parts: list[str] = []
    if urls:
        parts.append("已见 URL: " + ", ".join(urls))
    if ids:
        parts.append("已见漏洞编号: " + ", ".join(ids))
    return "；".join(parts)


def _check_item(
    section: str,
    index: int,
    item: Mapping[str, Any],
    *,
    report_type: str,
    window_start: datetime,
    window_end: datetime,
    evidence: set[str],
    seen_urls: set[str],
    seen_ids: set[str],
) -> list[str]:
    errors: list[str] = []
    prefix = f"{section}[{index}]"

    # 1. Safety: every string in the item except source URLs (URL safety is
    # checked by _check_source_url; source titles and all body text still get
    # the strict HTML / dangerous-link scan).
    for path, text in _iter_strings(item, prefix):
        if path.startswith(f"{prefix}.sources[") and path.endswith("].url"):
            continue
        errors.extend(_unsafe_errors(path, text))

    # 1b. Prose fields must not begin with a fill-in label ("是什么：" etc.).
    for field in (
        "context",
        "what",
        "why",
        "action",
        "status_note",
        "preconditions",
        "follow_up_reason",
        "contribution",
        "boundary",
    ):
        value = item.get(field)
        if isinstance(value, str) and has_form_label_prefix(value):
            errors.append(
                f"{prefix}.{field}: 正文不得以字段标签开头（如'是什么：'、'为什么重要：'）；"
                "请写成完整段落"
            )

    # 2. First-published time window (or daily "unknown").
    unknown_first_published = False
    raw_published = item.get("first_published")
    if isinstance(raw_published, str) and raw_published.strip():
        time_error, unknown_first_published = _check_first_published(
            raw_published,
            prefix,
            report_type=report_type,
            window_start=window_start,
            window_end=window_end,
        )
        if time_error is not None:
            errors.append(time_error)

    # 2b. A disputed vulnerability must explain the dispute.
    if item.get("status") == "disputed":
        status_note = item.get("status_note")
        if status_note is None or (
            isinstance(status_note, str) and not status_note.strip()
        ):
            errors.append(
                f"{prefix}.status_note: status 为 disputed 时必须提供非空 status_note"
                "（说明争议点）"
            )

    # 3. Sources: URL safety + provenance against this run's tool evidence.
    item_urls: list[str] = []
    sources = item.get("sources")
    if isinstance(sources, list):
        for source_index, source in enumerate(sources):
            if not isinstance(source, Mapping):
                continue
            raw_url = source.get("url")
            if not isinstance(raw_url, str) or not raw_url.strip():
                continue  # schema already reports missing/blank URL
            url_path = f"{prefix}.sources[{source_index}].url"
            normalized, problem = _check_source_url(raw_url)
            if problem is not None or normalized is None:
                errors.append(f"{url_path}: {problem}")
                continue
            item_urls.append(normalized)
            if normalized not in evidence:
                errors.append(
                    f"{url_path}: 来源 URL 未出现在本次工具记录 evidence_urls 中（{raw_url}）"
                )

    # 4. Reuse of previously seen URLs / vulnerability IDs.
    item_ids = _item_vuln_ids(item)
    reused_urls = sorted({url for url in item_urls if url in seen_urls})
    reused_ids = sorted(item_ids & seen_ids)
    has_reuse = bool(reused_urls or reused_ids)
    follow_up = item.get("follow_up")
    reason = item.get("follow_up_reason")
    reason_missing = reason is None or (isinstance(reason, str) and not reason.strip())

    if unknown_first_published:
        # Daily "unknown" skips the window, but then it may not repeat anything
        # from previous_reports (caller passes the last three days for daily)
        # and may not be a follow-up at all.
        if has_reuse:
            details = _reuse_details(reused_urls, reused_ids)
            errors.append(
                f"{prefix}.first_published: first_published 为 unknown 的条目"
                f"不得复用已见来源或漏洞编号（{details}）"
            )
        if follow_up is True:
            errors.append(
                f"{prefix}.follow_up: first_published 为 unknown 的条目不得设置 follow_up=true"
            )
    elif has_reuse:
        details = _reuse_details(reused_urls, reused_ids)
        if follow_up is not True:
            errors.append(
                f"{prefix}.follow_up: 复用了已见来源或漏洞编号（{details}），"
                "必须设置 follow_up=true 并提供非空 follow_up_reason"
            )
        elif reason_missing:
            errors.append(
                f"{prefix}.follow_up_reason: 复用已见来源或漏洞编号（{details}）时，"
                "follow_up_reason 不能为空"
            )
    elif follow_up is True and reason_missing:
        errors.append(
            f"{prefix}.follow_up_reason: follow_up=true 时必须提供非空 follow_up_reason"
        )

    return errors


def _check_section_semantics(
    section: str,
    payload: Mapping[str, Any],
    *,
    report_type: str,
    window_start: datetime,
    window_end: datetime,
    evidence: set[str],
    seen_urls: set[str],
    seen_ids: set[str],
) -> list[str]:
    errors: list[str] = []
    items = payload.get("items")
    empty_note = payload.get("empty_note")

    if isinstance(empty_note, str):
        errors.extend(_unsafe_errors(f"{section}.empty_note", empty_note))

    # Empty-section rule.  Missing/wrong-typed empty_note is a schema error and
    # is not duplicated here.
    if isinstance(items, list):
        if items:
            if isinstance(empty_note, str) and empty_note != "":
                errors.append(f"{section}.empty_note: {_EMPTY_NOTE_NONEMPTY_ITEMS}")
        elif empty_note is None or (isinstance(empty_note, str) and not empty_note.strip()):
            errors.append(f"{section}.empty_note: {_EMPTY_NOTE_EMPTY_ITEMS}")

    if not isinstance(items, list):
        return errors
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            continue
        errors.extend(
            _check_item(
                section,
                index,
                item,
                report_type=report_type,
                window_start=window_start,
                window_end=window_end,
                evidence=evidence,
                seen_urls=seen_urls,
                seen_ids=seen_ids,
            )
        )
    return errors


def _validate_judgment(raw: object) -> SectionValidation:
    """Weekly judgment: absent/null is ok; present must be {text: non-empty}."""
    if raw is None:
        return SectionValidation(
            name=schemas.JUDGMENT_SECTION, ok=True, errors=(), item_count=0
        )
    errors: list[str] = []
    validator = _SECTION_VALIDATORS[("weekly", schemas.JUDGMENT_SECTION)]
    for error in validator.iter_errors(raw):
        errors.append(
            f"{_section_error_path(schemas.JUDGMENT_SECTION, error.absolute_path)}: "
            f"{_describe_error(error)}"
        )
    item_count = 0
    if isinstance(raw, Mapping):
        text = raw.get("text")
        if isinstance(text, str):
            if text.strip():
                item_count = 1
            errors.extend(_unsafe_errors("judgment.text", text))
    return SectionValidation(
        name=schemas.JUDGMENT_SECTION,
        ok=not errors,
        errors=tuple(errors),
        item_count=item_count,
    )


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def validate_report(
    report: object,
    *,
    report_type: str,
    window_start: datetime,
    window_end: datetime,
    evidence_urls: Iterable[str],
    previous_reports: Sequence[str] = (),
) -> ValidationResult:
    """Validate an agent-authored raw report, section by section.

    Args:
        report: Parsed JSON payload from the agent (should be a mapping).
        report_type: ``"weekly"`` or ``"daily"``.
        window_start / window_end: Timezone-aware bounds of the reporting window.
            Timed ``first_published`` values must fall inside ``[start, end]``
            (inclusive); date-only values may fall on any date between the two
            bounds' dates in the window timezone.
        evidence_urls: URLs observed in this run's tool logs; every source URL
            must normalize to one of them.
        previous_reports: Prior report texts (Markdown).  Their URLs and
            vulnerability IDs (CVE / CNVD / CNNVD / GHSA) count as already
            seen.  For daily callers pass the last three days.

    Returns:
        ``ValidationResult`` with one ``SectionValidation`` per expected
        section (weekly includes ``judgment``, daily does not) and report-level
        ``global_errors`` (unknown top-level fields, bad daily ``summary`` /
        ``extended``).  ``result.ok`` is True only when at least one section
        was validated, global errors are empty, and every section passed.

    Raises:
        ValueError: unknown ``report_type``, naive/invalid window, or
            ``window_start > window_end``.
        TypeError: non-string entries in ``evidence_urls`` / ``previous_reports``.
    """
    if report_type not in schemas.REPORT_TYPES:
        raise ValueError(f"不支持的 report_type: {report_type!r}")
    if not isinstance(window_start, datetime) or not isinstance(window_end, datetime):
        raise TypeError("window_start 与 window_end 必须是 datetime")
    if window_start.tzinfo is None or window_end.tzinfo is None:
        raise ValueError("window_start 与 window_end 必须带时区")
    if window_start.utcoffset() is None or window_end.utcoffset() is None:
        raise ValueError("window_start 与 window_end 必须带有效时区")
    if window_start > window_end:
        raise ValueError("window_start 不能晚于 window_end")

    if isinstance(evidence_urls, str):
        evidence_iter: Iterable[str] = (evidence_urls,)
    else:
        evidence_iter = evidence_urls
    if isinstance(previous_reports, str):
        previous_iter: Sequence[str] = (previous_reports,)
    else:
        previous_iter = previous_reports

    evidence = _collect_evidence(evidence_iter)
    seen_urls, seen_ids = _collect_previous(previous_iter)

    if not isinstance(report, Mapping):
        message = f"报告必须是 JSON 对象（实际为 {_json_type_name(report)}）"
        sections = {
            name: SectionValidation(name=name, ok=False, errors=(message,), item_count=0)
            for name in schemas.SECTION_ORDER[report_type]
        }
        return ValidationResult(sections=sections, global_errors=(message,))

    global_errors: list[str] = []
    allowed = schemas.ALLOWED_TOP_LEVEL_KEYS[report_type]
    for key in sorted(report, key=lambda item: str(item)):
        if key not in allowed:
            global_errors.append(f"不支持的顶层字段 {key}")

    if report_type == "daily":
        for field in schemas.DAILY_OPTIONAL_FIELDS:
            if field not in report:
                continue
            validator = _ENVELOPE_VALIDATORS[field]
            for error in validator.iter_errors(report[field]):
                path = _join_path(field, error.absolute_path)
                global_errors.append(f"{path}: {_describe_error(error)}")
        summary = report.get("summary")
        if isinstance(summary, str):
            global_errors.extend(_unsafe_errors("summary", summary))

    sections: dict[str, SectionValidation] = {}
    for name in schemas.MAIN_SECTIONS[report_type]:
        if name not in report:
            sections[name] = SectionValidation(
                name=name,
                ok=False,
                errors=(f"缺少必填栏目 {name}",),
                item_count=0,
            )
            continue
        payload = report[name]
        errors: list[str] = []
        validator = _SECTION_VALIDATORS[(report_type, name)]
        for error in validator.iter_errors(payload):
            path = _section_error_path(name, error.absolute_path)
            errors.append(f"{path}: {_describe_error(error)}")
        item_count = 0
        if isinstance(payload, Mapping):
            raw_items = payload.get("items")
            if isinstance(raw_items, list):
                item_count = len(raw_items)
            errors.extend(
                _check_section_semantics(
                    name,
                    payload,
                    report_type=report_type,
                    window_start=window_start,
                    window_end=window_end,
                    evidence=evidence,
                    seen_urls=seen_urls,
                    seen_ids=seen_ids,
                )
            )
        sections[name] = SectionValidation(
            name=name, ok=not errors, errors=tuple(errors), item_count=item_count
        )

    if report_type == "weekly":
        sections[schemas.JUDGMENT_SECTION] = _validate_judgment(report.get("judgment"))

    return ValidationResult(sections=sections, global_errors=tuple(global_errors))
