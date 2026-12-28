"""配置加载与校验：默认样例、别名归一化、字段级错误定位。"""

from __future__ import annotations

from datetime import time
from pathlib import Path

import pytest

from briefing.config import ConfigError, UpdateConfig, load_update_config

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = REPO_ROOT / "config" / "update.toml"

BASE = """\
[update]
report_type = "weekly"
weekday = "saturday"
time = "06:00"
run_ahead_hours = 0
timezone = "Asia/Shanghai"
enabled = true

[experimental]
deep_dive = false

[limits]
max_tokens = 3000000
"""


def write_config(tmp_path: Path, content: str = BASE) -> Path:
    path = tmp_path / "update.toml"
    path.write_text(content, encoding="utf-8")
    return path


def load_error(tmp_path: Path, content: str) -> str:
    with pytest.raises(ConfigError) as excinfo:
        load_update_config(write_config(tmp_path, content))
    return str(excinfo.value)


def test_shipped_config_matches_documented_v0_5_defaults() -> None:
    cfg = load_update_config(DEFAULT_CONFIG)
    assert cfg == UpdateConfig(
        report_type="weekly",
        weekday=5,
        time=time(6, 0),
        run_ahead_hours=0,
        timezone="Asia/Shanghai",
        enabled=True,
        deep_dive=False,
        max_tokens=5_000_000,
    )


def test_default_path_parameter_resolves_relative_to_cwd(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(REPO_ROOT)
    cfg = load_update_config()
    assert (cfg.report_type, cfg.weekday, cfg.time) == ("weekly", 5, time(6, 0))


def test_custom_values_are_parsed_not_hardcoded(tmp_path: Path) -> None:
    content = """\
# 中文注释应被接受
[update]
report_type = "daily"
time = "23:59"       # 一天最后一分钟
run_ahead_hours = 4  # 允许的最大提前量
timezone = "UTC"
enabled = false

[experimental]
deep_dive = false

[limits]
max_tokens = 500
"""
    cfg = load_update_config(write_config(tmp_path, content))
    assert cfg == UpdateConfig(
        report_type="daily",
        weekday=None,
        time=time(23, 59),
        run_ahead_hours=4,
        timezone="UTC",
        enabled=False,
        deep_dive=False,
        max_tokens=500,
    )


def test_daily_report_rejects_experimental_deep_dive(tmp_path: Path) -> None:
    content = BASE.replace('report_type = "weekly"', 'report_type = "daily"').replace(
        "deep_dive = false", "deep_dive = true"
    ).replace('weekday = "saturday"\n', "")
    message = load_error(tmp_path, content)
    assert "deep_dive" in message and "仅支持周报" in message


@pytest.mark.parametrize(
    ("raw_type", "expected"),
    [
        ("weekly", "weekly"),
        ("Weekly", "weekly"),
        ("周报", "weekly"),
        ("daily", "daily"),
        ("日报", "daily"),
    ],
)
def test_report_type_aliases(tmp_path: Path, raw_type: str, expected: str) -> None:
    content = BASE.replace('report_type = "weekly"', f'report_type = "{raw_type}"')
    if expected == "daily":
        content = content.replace('weekday = "saturday"\n', "")
    cfg = load_update_config(write_config(tmp_path, content))
    assert cfg.report_type == expected
    assert cfg.weekday == (5 if expected == "weekly" else None)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("monday", 0),
        ("Tuesday", 1),
        ("WEDNESDAY", 2),
        ("thursday", 3),
        ("friday", 4),
        ("saturday", 5),
        ("sunday", 6),
        ("周一", 0),
        ("周二", 1),
        ("周三", 2),
        ("周四", 3),
        ("周五", 4),
        ("周六", 5),
        ("周日", 6),
        ("周天", 6),
    ],
)
def test_weekday_aliases_map_to_zero_based_index(
    tmp_path: Path, raw: str, expected: int
) -> None:
    content = BASE.replace('weekday = "saturday"', f'weekday = "{raw}"')
    cfg = load_update_config(write_config(tmp_path, content))
    assert cfg.report_type == "weekly"
    assert cfg.weekday == expected


def test_chinese_weekly_aliases_together(tmp_path: Path) -> None:
    content = BASE.replace('report_type = "weekly"', 'report_type = "周报"').replace(
        'weekday = "saturday"', 'weekday = "周天"'
    )
    cfg = load_update_config(write_config(tmp_path, content))
    assert (cfg.report_type, cfg.weekday) == ("weekly", 6)


@pytest.mark.parametrize("raw", ["saturday", "周日", "not-a-weekday", "5"])
def test_daily_ignores_weekday_entirely(tmp_path: Path, raw: str) -> None:
    content = BASE.replace('report_type = "weekly"', 'report_type = "daily"').replace(
        'weekday = "saturday"', f'weekday = "{raw}"'
    )
    cfg = load_update_config(write_config(tmp_path, content))
    assert (cfg.report_type, cfg.weekday) == ("daily", None)


def test_weekly_requires_weekday(tmp_path: Path) -> None:
    content = BASE.replace('weekday = "saturday"\n', "")
    msg = load_error(tmp_path, content)
    assert "update.weekday" in msg
    assert "必填" in msg


@pytest.mark.parametrize("raw", ['""', '"funday"', '"周八"', "5", "true"])
def test_weekly_rejects_invalid_weekday(tmp_path: Path, raw: str) -> None:
    content = BASE.replace('weekday = "saturday"', f"weekday = {raw}")
    msg = load_error(tmp_path, content)
    assert "update.weekday" in msg


@pytest.mark.parametrize("raw", ['"monthly"', '"周"', '""', "7"])
def test_unknown_report_type_rejected(tmp_path: Path, raw: str) -> None:
    content = BASE.replace('report_type = "weekly"', f"report_type = {raw}")
    msg = load_error(tmp_path, content)
    assert "update.report_type" in msg


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('"00:00"', time(0, 0)),
        ('"06:00"', time(6, 0)),
        ('"23:59"', time(23, 59)),
    ],
)
def test_valid_times_accepted(tmp_path: Path, raw: str, expected: time) -> None:
    content = BASE.replace('time = "06:00"', f"time = {raw}")
    assert load_update_config(write_config(tmp_path, content)).time == expected


@pytest.mark.parametrize(
    "raw",
    [
        '"6:00"',
        '"24:00"',
        '"23:60"',
        '"06:60"',
        '"06:00:00"',
        '"06:00 PM"',
        '"0600"',
        '"06-00"',
        '""',
        "6",
        "true",
    ],
)
def test_invalid_time_rejected(tmp_path: Path, raw: str) -> None:
    content = BASE.replace('time = "06:00"', f"time = {raw}")
    msg = load_error(tmp_path, content)
    assert "update.time" in msg


@pytest.mark.parametrize("value", [0, 1, 2, 3, 4])
def test_run_ahead_hours_accepts_full_range(tmp_path: Path, value: int) -> None:
    content = BASE.replace("run_ahead_hours = 0", f"run_ahead_hours = {value}")
    cfg = load_update_config(write_config(tmp_path, content))
    assert cfg.run_ahead_hours == value


@pytest.mark.parametrize("raw", ["-1", "5", "100", "2.0", '"2"', "true"])
def test_run_ahead_hours_rejects_out_of_range_or_wrong_type(
    tmp_path: Path, raw: str
) -> None:
    content = BASE.replace("run_ahead_hours = 0", f"run_ahead_hours = {raw}")
    msg = load_error(tmp_path, content)
    assert "update.run_ahead_hours" in msg


@pytest.mark.parametrize(
    "raw",
    ['""', '"   "', '"Mars/Olympus"', '"../etc/passwd"', "8"],
)
def test_invalid_or_empty_timezone_rejected(tmp_path: Path, raw: str) -> None:
    content = BASE.replace('timezone = "Asia/Shanghai"', f"timezone = {raw}")
    msg = load_error(tmp_path, content)
    assert "update.timezone" in msg


@pytest.mark.parametrize("raw", ["0", "-100", "1.5", '"3000000"', "true"])
def test_max_tokens_must_be_positive_int(tmp_path: Path, raw: str) -> None:
    content = BASE.replace("max_tokens = 3000000", f"max_tokens = {raw}")
    msg = load_error(tmp_path, content)
    assert "limits.max_tokens" in msg


@pytest.mark.parametrize(
    ("needle", "replacement", "field"),
    [
        ("enabled = true", "enabled = 1", "update.enabled"),
        ("enabled = true", 'enabled = "true"', "update.enabled"),
        ("deep_dive = false", "deep_dive = 0", "experimental.deep_dive"),
        ("deep_dive = false", 'deep_dive = "false"', "experimental.deep_dive"),
    ],
)
def test_boolean_fields_require_toml_bool(
    tmp_path: Path, needle: str, replacement: str, field: str
) -> None:
    content = BASE.replace(needle, replacement)
    msg = load_error(tmp_path, content)
    assert field in msg


@pytest.mark.parametrize(
    ("needle", "replacement", "expected"),
    [
        ("enabled = true", 'enabled = true\nweek_day = "sunday"', "update.week_day"),
        ("deep_dive = false", "deep_dive = false\nextra = 1", "experimental.extra"),
        ("max_tokens = 3000000", "max_tokens = 3000000\nlimit = 1", "limits.limit"),
        ("deep_dive = false", "deep_dive = false\n\n[update.extra]\nx = 1", "update.extra"),
    ],
)
def test_unknown_keys_rejected_with_field_name(
    tmp_path: Path, needle: str, replacement: str, expected: str
) -> None:
    content = BASE.replace(needle, replacement)
    msg = load_error(tmp_path, content)
    assert expected in msg
    assert "未知" in msg


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (BASE + '\n[misc]\nfoo = 1\n', "misc"),
        ("foo = 1\n" + BASE, "foo"),
    ],
)
def test_unknown_section_or_top_level_key_rejected(
    tmp_path: Path, content: str, expected: str
) -> None:
    msg = load_error(tmp_path, content)
    assert expected in msg
    assert "未知" in msg


@pytest.mark.parametrize(
    ("needle", "expected"),
    [
        ("[experimental]\ndeep_dive = false\n", "experimental"),
        ("[limits]\nmax_tokens = 3000000\n", "limits"),
        ('time = "06:00"\n', "update.time"),
        ("run_ahead_hours = 0\n", "update.run_ahead_hours"),
        ('timezone = "Asia/Shanghai"\n', "update.timezone"),
        ("enabled = true\n", "update.enabled"),
        ('report_type = "weekly"\n', "update.report_type"),
        ("deep_dive = false\n", "experimental.deep_dive"),
        ("max_tokens = 3000000\n", "limits.max_tokens"),
    ],
)
def test_missing_section_or_key_rejected_with_field_name(
    tmp_path: Path, needle: str, expected: str
) -> None:
    assert needle in BASE
    content = BASE.replace(needle, "")
    msg = load_error(tmp_path, content)
    assert expected in msg
    assert "缺少" in msg


def test_section_must_be_a_table(tmp_path: Path) -> None:
    content = (
        'update = "oops"\n'
        "[experimental]\ndeep_dive = false\n"
        "[limits]\nmax_tokens = 1\n"
    )
    msg = load_error(tmp_path, content)
    assert "update" in msg
    assert "table" in msg


def test_missing_file_reported_with_path(tmp_path: Path) -> None:
    missing = tmp_path / "missing.toml"
    with pytest.raises(ConfigError) as excinfo:
        load_update_config(missing)
    assert "missing.toml" in str(excinfo.value)


def test_invalid_toml_syntax_reported(tmp_path: Path) -> None:
    msg = load_error(tmp_path, "[update\nreport_type = 'weekly'\n")
    assert "TOML" in msg


def test_utf8_bom_is_accepted(tmp_path: Path) -> None:
    # Windows 编辑器可能给 UTF-8 文件加 BOM，不应因此报 TOML 语法错误
    path = write_config(tmp_path, "\ufeff" + BASE)
    cfg = load_update_config(path)
    assert (cfg.report_type, cfg.weekday) == ("weekly", 5)


def test_non_utf8_config_rejected(tmp_path: Path) -> None:
    path = tmp_path / "update.toml"
    path.write_bytes(b"\xff\xfe[update]\n")
    with pytest.raises(ConfigError) as excinfo:
        load_update_config(path)
    assert "UTF-8" in str(excinfo.value)
