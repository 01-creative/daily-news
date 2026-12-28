"""读取并校验 `config/update.toml`，产出调度与管线共用的 `UpdateConfig`。"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from datetime import UTC, time, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_CONFIG_PATH = "config/update.toml"

_SECTIONS = ("update", "experimental", "limits")
_SECTION_KEYS: dict[str, frozenset[str]] = {
    "update": frozenset(
        {"report_type", "weekday", "time", "run_ahead_hours", "timezone", "enabled"}
    ),
    "experimental": frozenset({"deep_dive"}),
    "limits": frozenset({"max_tokens"}),
}

_REPORT_TYPE_ALIASES: dict[str, str] = {
    "weekly": "weekly",
    "周报": "weekly",
    "daily": "daily",
    "日报": "daily",
}

_WEEKDAY_ALIASES: dict[str, int] = {
    "monday": 0,
    "周一": 0,
    "tuesday": 1,
    "周二": 1,
    "wednesday": 2,
    "周三": 2,
    "thursday": 3,
    "周四": 3,
    "friday": 4,
    "周五": 4,
    "saturday": 5,
    "周六": 5,
    "sunday": 6,
    "周日": 6,
    "周天": 6,
}

_TIME_RE = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")

# Windows 开发机未安装 tzdata 时 zoneinfo 读不到 IANA 数据库；这里为不实行夏令时的
# 常用时区提供固定偏移兜底（较新日期上与 IANA 数据一致）。Linux/CI 上不走此表。
_FALLBACK_FIXED_OFFSETS: dict[str, float] = {
    "UTC": 0,
    "Etc/UTC": 0,
    "GMT": 0,
    "Asia/Shanghai": 8,
    "Asia/Chongqing": 8,
    "Asia/Hong_Kong": 8,
    "Asia/Taipei": 8,
    "Asia/Singapore": 8,
    "Asia/Tokyo": 9,
    "Asia/Seoul": 9,
    "Asia/Kolkata": 5.5,
    "Asia/Dubai": 4,
}


@dataclass(frozen=True)
class UpdateConfig:
    report_type: str  # "weekly" | "daily"
    weekday: int | None  # 0=Monday ... 6=Sunday；daily 为 None
    time: time  # 本地时区，naive
    run_ahead_hours: int  # 0..4
    timezone: str
    enabled: bool
    deep_dive: bool
    max_tokens: int


class ConfigError(ValueError):
    """配置文件缺失、格式非法或取值越界；错误信息带字段路径。"""


def resolve_timezone(name: str) -> tzinfo:
    """把 IANA 时区名解析为 tzinfo；无法解析时抛 ConfigError。

    优先 `zoneinfo.ZoneInfo`。若当前环境缺少 IANA 时区数据（典型是 Windows 上
    未安装 `tzdata`），仅对 `_FALLBACK_FIXED_OFFSETS` 中不实行夏令时的时区
    回退到固定偏移；其它时区名仍报错，避免悄悄算错时间。
    """
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        offset = _FALLBACK_FIXED_OFFSETS.get(name)
        if offset is None:
            fallback = "、".join(sorted(_FALLBACK_FIXED_OFFSETS))
            raise ConfigError(
                f"update.timezone 无法解析为有效时区: {name!r}；"
                f"请使用 IANA 时区名（当前环境无 IANA 数据时仅支持: {fallback}）"
            ) from None
        if offset == 0 and name in {"UTC", "Etc/UTC", "GMT"}:
            return UTC
        return timezone(timedelta(hours=offset), name)


def _read_document(config_path: Path) -> dict[str, Any]:
    try:
        # utf-8-sig 兼容 Windows 编辑器可能写入的 UTF-8 BOM；其它编码仍按 UTF-8 拒绝。
        raw = config_path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ConfigError(f"{config_path}: 无法读取配置文件: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise ConfigError(f"{config_path}: 配置文件必须是 UTF-8 文本: {exc}") from exc
    try:
        document = tomllib.loads(raw)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{config_path}: TOML 语法错误: {exc}") from exc
    if not isinstance(document, dict):  # pragma: no cover - tomllib 总是返回 dict
        raise ConfigError(f"{config_path}: 顶层必须是 TOML table")
    return document


def _section(document: dict[str, Any], name: str, config_path: Path) -> dict[str, Any]:
    if name not in document:
        raise ConfigError(f"{config_path}: 缺少 [{name}] section")
    value = document[name]
    if not isinstance(value, dict):
        raise ConfigError(f"{config_path}: [{name}] 必须是 TOML table")
    return value


def _reject_unknown_keys(
    section: str, table: dict[str, Any], config_path: Path
) -> None:
    for key in table:
        if key not in _SECTION_KEYS[section]:
            raise ConfigError(f"{config_path}: 未知键 {section}.{key}")


def _required(table: dict[str, Any], section: str, key: str, config_path: Path) -> Any:
    if key not in table:
        raise ConfigError(f"{config_path}: 缺少 {section}.{key}")
    return table[key]


def _parse_report_type(value: Any, config_path: Path) -> str:
    normalized = value.strip().lower() if isinstance(value, str) else None
    if normalized not in _REPORT_TYPE_ALIASES:
        raise ConfigError(
            f"{config_path}: update.report_type 只接受 weekly/daily 或 周报/日报，"
            f"当前为 {value!r}"
        )
    return _REPORT_TYPE_ALIASES[normalized]


def _parse_weekday(value: Any, config_path: Path) -> int:
    normalized = value.strip().lower() if isinstance(value, str) else None
    if normalized not in _WEEKDAY_ALIASES:
        raise ConfigError(
            f"{config_path}: update.weekday 只接受 monday..sunday 或 周一..周日/周天，"
            f"当前为 {value!r}"
        )
    return _WEEKDAY_ALIASES[normalized]


def _parse_time(value: Any, config_path: Path) -> time:
    match = _TIME_RE.fullmatch(value.strip()) if isinstance(value, str) else None
    if match is None:
        raise ConfigError(
            f"{config_path}: update.time 必须是 24 小时制 HH:MM（如 06:00），"
            f"当前为 {value!r}"
        )
    return time(int(match.group(1)), int(match.group(2)))


def _parse_run_ahead_hours(value: Any, config_path: Path) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 4:
        raise ConfigError(
            f"{config_path}: update.run_ahead_hours 必须是 0..4 的整数，当前为 {value!r}"
        )
    return value


def _parse_timezone(value: Any, config_path: Path) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{config_path}: update.timezone 不能为空，当前为 {value!r}")
    name = value.strip()
    try:
        resolve_timezone(name)
    except ConfigError as exc:
        raise ConfigError(f"{config_path}: {exc}") from None
    return name


def _parse_bool(value: Any, field: str, config_path: Path) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(
            f"{config_path}: {field} 必须是布尔值 true/false，当前为 {value!r}"
        )
    return value


def _parse_max_tokens(value: Any, config_path: Path) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigError(
            f"{config_path}: limits.max_tokens 必须是正整数，当前为 {value!r}"
        )
    return value


def load_update_config(path: str | Path = DEFAULT_CONFIG_PATH) -> UpdateConfig:
    """从 TOML 文件加载并校验配置；任何问题都以 ConfigError 报出并指明字段。"""
    config_path = Path(path)
    document = _read_document(config_path)

    for key in document:
        if key not in _SECTIONS:
            raise ConfigError(
                f"{config_path}: 未知 section 或顶层键 {key!r}，"
                f"只支持 {', '.join(f'[{name}]' for name in _SECTIONS)}"
            )

    update = _section(document, "update", config_path)
    experimental = _section(document, "experimental", config_path)
    limits = _section(document, "limits", config_path)
    for name, table in (
        ("update", update),
        ("experimental", experimental),
        ("limits", limits),
    ):
        _reject_unknown_keys(name, table, config_path)

    report_type = _parse_report_type(
        _required(update, "update", "report_type", config_path), config_path
    )

    if report_type == "weekly":
        if "weekday" not in update:
            raise ConfigError(
                f"{config_path}: update.weekday 在周报模式（report_type=weekly）下必填"
            )
        weekday = _parse_weekday(update["weekday"], config_path)
    else:
        # 日报按天触发，weekday 无意义；即使残留旧值（甚至拼错）也忽略。
        weekday = None

    deep_dive = _parse_bool(
        _required(experimental, "experimental", "deep_dive", config_path),
        "experimental.deep_dive",
        config_path,
    )
    if deep_dive and report_type != "weekly":
        raise ConfigError(
            f"{config_path}: experimental.deep_dive=true 仅支持周报（report_type=weekly）"
        )

    return UpdateConfig(
        report_type=report_type,
        weekday=weekday,
        time=_parse_time(_required(update, "update", "time", config_path), config_path),
        run_ahead_hours=_parse_run_ahead_hours(
            _required(update, "update", "run_ahead_hours", config_path), config_path
        ),
        timezone=_parse_timezone(
            _required(update, "update", "timezone", config_path), config_path
        ),
        enabled=_parse_bool(
            _required(update, "update", "enabled", config_path),
            "update.enabled",
            config_path,
        ),
        deep_dive=deep_dive,
        max_tokens=_parse_max_tokens(
            _required(limits, "limits", "max_tokens", config_path), config_path
        ),
    )
