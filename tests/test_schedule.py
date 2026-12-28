"""调度计划：最近一期选择、时间窗、提前模式、时区换算、跨月/跨年、DST 与校验。"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from briefing.config import UpdateConfig, resolve_timezone
from briefing.schedule import ReportPlan, latest_plan, plan_for_date

SHANGHAI = timezone(timedelta(hours=8), "Asia/Shanghai")
NEW_YORK = ZoneInfo("America/New_York")


def make_config(**overrides: object) -> UpdateConfig:
    base: dict[str, object] = {
        "report_type": "weekly",
        "weekday": 5,  # Saturday
        "time": time(6, 0),
        "run_ahead_hours": 0,
        "timezone": "Asia/Shanghai",
        "enabled": True,
        "deep_dive": False,
        "max_tokens": 3_000_000,
    }
    base.update(overrides)
    return UpdateConfig(**base)  # type: ignore[arg-type]


def shanghai(
    year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0
) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=SHANGHAI)


def new_york(
    year: int,
    month: int,
    day: int,
    hour: int = 0,
    minute: int = 0,
    second: int = 0,
    *,
    fold: int = 0,
) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=NEW_YORK, fold=fold)


def utc(
    year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0
) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=UTC)


def assert_actual_span(start: datetime, end: datetime, expected: timedelta) -> None:
    """按 UTC 瞬时断言实际经过时长（而非墙上时间差）。"""
    assert end.astimezone(UTC) - start.astimezone(UTC) == expected


def test_plan_for_date_weekly_builds_all_fields() -> None:
    plan = plan_for_date(make_config(), date(2026, 12, 26))
    assert plan == ReportPlan(
        report_type="weekly",
        publish_date=date(2026, 12, 26),
        publish_at=shanghai(2026, 12, 26, 6),
        start_at=shanghai(2026, 12, 26, 6),
        window_start=shanghai(2026, 12, 19, 6),
        window_end=shanghai(2026, 12, 26, 6),
        report_id="weekly:2026-12-26",
    )


def test_plan_for_date_weekly_rejects_wrong_weekday() -> None:
    # 2026-12-27 是周日，配置的周报日是周六
    with pytest.raises(ValueError) as excinfo:
        plan_for_date(make_config(), date(2026, 12, 27))
    msg = str(excinfo.value)
    assert "2026-12-27" in msg
    assert "weekday=5" in msg


@pytest.mark.parametrize(
    "bad",
    [datetime(2026, 12, 26, 12, 0), "2026-12-26", None],
)
def test_plan_for_date_rejects_non_date_or_datetime(bad: object) -> None:
    with pytest.raises(TypeError):
        plan_for_date(make_config(), bad)  # type: ignore[arg-type]


def test_plan_for_date_weekly_requires_weekday_in_config() -> None:
    with pytest.raises(ValueError, match="weekday"):
        plan_for_date(make_config(weekday=None), date(2026, 12, 26))


def test_plan_for_date_daily_builds_one_day_window() -> None:
    cfg = make_config(report_type="daily", weekday=None, time=time(7, 30), run_ahead_hours=2)
    plan = plan_for_date(cfg, date(2026, 12, 28))
    assert plan == ReportPlan(
        report_type="daily",
        publish_date=date(2026, 12, 28),
        publish_at=shanghai(2026, 12, 28, 7, 30),
        start_at=shanghai(2026, 12, 28, 5, 30),
        window_start=shanghai(2026, 12, 27, 5, 30),
        window_end=shanghai(2026, 12, 28, 5, 30),
        report_id="daily:2026-12-28",
    )


def test_plan_for_date_daily_ignores_weekday_mismatch() -> None:
    cfg = make_config(report_type="daily", weekday=5, time=time(6, 0))
    plan = plan_for_date(cfg, date(2026, 12, 27))  # 周日
    assert plan.report_id == "daily:2026-12-27"
    assert plan.window_start == shanghai(2026, 12, 26, 6)
    assert plan.window_end == shanghai(2026, 12, 27, 6)


def test_latest_plan_weekly_report_day_boundaries() -> None:
    cfg = make_config()
    before = latest_plan(shanghai(2026, 12, 26, 5, 59, 59), cfg)
    assert before.report_id == "weekly:2026-12-19"
    assert before.window_start == shanghai(2026, 12, 12, 6)
    assert before.window_end == shanghai(2026, 12, 19, 6)

    at_start = latest_plan(shanghai(2026, 12, 26, 6, 0, 0), cfg)
    assert at_start.report_id == "weekly:2026-12-26"
    assert at_start.start_at == at_start.window_end == shanghai(2026, 12, 26, 6)

    later = latest_plan(shanghai(2026, 12, 26, 23, 0), cfg)
    assert later.report_id == "weekly:2026-12-26"


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (shanghai(2026, 12, 27, 0, 0), "weekly:2026-12-26"),  # Sunday
        (shanghai(2026, 12, 28, 10, 0), "weekly:2026-12-26"),  # Monday
        (shanghai(2026, 12, 25, 23, 59, 59), "weekly:2026-12-19"),  # Friday late
    ],
)
def test_latest_plan_weekly_on_non_report_days(now: datetime, expected: str) -> None:
    assert latest_plan(now, make_config()).report_id == expected


def test_ahead_mode_enters_future_publish_window() -> None:
    cfg = make_config(run_ahead_hours=4)  # 周六 06:00 发布 → 周六 02:00 开始

    assert latest_plan(shanghai(2026, 12, 25, 23, 0), cfg).report_id == "weekly:2026-12-19"
    assert (
        latest_plan(shanghai(2026, 12, 26, 1, 59, 59), cfg).report_id
        == "weekly:2026-12-19"
    )

    now = shanghai(2026, 12, 26, 2, 0)
    plan = latest_plan(now, cfg)
    assert plan.report_id == "weekly:2026-12-26"
    assert plan.start_at == shanghai(2026, 12, 26, 2)
    assert plan.start_at <= now
    assert plan.publish_at == shanghai(2026, 12, 26, 6)
    assert plan.publish_at > now  # 发布点在未来
    assert plan.window_end == plan.start_at  # 窗口截至开始生成时刻，而非 now/发布点
    assert plan.window_start == shanghai(2026, 12, 19, 2)

    # 到正式发布点前仍属于同一期，窗口不随 now 漂移
    assert latest_plan(shanghai(2026, 12, 26, 5, 59, 59), cfg) == plan
    assert latest_plan(shanghai(2026, 12, 26, 6, 0), cfg) == plan

    # 同一时刻用 UTC 表示结果一致：UTC 12-25 18:00 == 上海 12-26 02:00
    assert latest_plan(datetime(2026, 12, 25, 18, 0, tzinfo=UTC), cfg) == plan
    assert (
        latest_plan(datetime(2026, 12, 25, 17, 59, 59, tzinfo=UTC), cfg).report_id
        == "weekly:2026-12-19"
    )


def test_ahead_mode_daily() -> None:
    cfg = make_config(
        report_type="daily", weekday=None, time=time(8, 0), run_ahead_hours=2
    )
    assert latest_plan(shanghai(2026, 12, 28, 5, 59, 59), cfg).report_id == "daily:2026-12-27"

    now = shanghai(2026, 12, 28, 6, 0)
    plan = latest_plan(now, cfg)
    assert plan.report_id == "daily:2026-12-28"
    assert plan.start_at == shanghai(2026, 12, 28, 6)
    assert plan.publish_at == shanghai(2026, 12, 28, 8)
    assert plan.publish_at > now
    assert plan.window_start == shanghai(2026, 12, 27, 6)
    assert plan.window_end == shanghai(2026, 12, 28, 6)


def test_ahead_can_move_start_to_previous_calendar_day_daily() -> None:
    # 01:00 发布、提前 4h → 开始时刻是发布日前一天 21:00
    cfg = make_config(report_type="daily", weekday=None, time=time(1, 0), run_ahead_hours=4)

    before = latest_plan(shanghai(2026, 12, 28, 20, 59, 59), cfg)
    assert before.report_id == "daily:2026-12-28"
    assert before.window_end == shanghai(2026, 12, 27, 21, 0)

    now = shanghai(2026, 12, 28, 21, 0)
    plan = latest_plan(now, cfg)
    assert plan.report_id == "daily:2026-12-29"  # 已进入次日期次
    assert plan.start_at == shanghai(2026, 12, 28, 21, 0)
    assert plan.publish_at == shanghai(2026, 12, 29, 1, 0)
    assert plan.publish_at > now
    assert plan.window_start == shanghai(2026, 12, 27, 21, 0)
    assert plan.window_end == shanghai(2026, 12, 28, 21, 0)


def test_ahead_can_move_start_to_previous_calendar_day_weekly() -> None:
    # 周六 02:00 发布、提前 4h → 开始时刻是周五 22:00
    cfg = make_config(time=time(2, 0), run_ahead_hours=4)

    before = latest_plan(shanghai(2026, 12, 25, 21, 59, 59), cfg)
    assert before.report_id == "weekly:2026-12-19"
    assert before.window_end == shanghai(2026, 12, 18, 22, 0)

    now = shanghai(2026, 12, 25, 22, 0)  # 周五 22:00，已进入 12-26 期次
    plan = latest_plan(now, cfg)
    assert plan.report_id == "weekly:2026-12-26"
    assert plan.start_at == shanghai(2026, 12, 25, 22, 0)
    assert plan.publish_at == shanghai(2026, 12, 26, 2, 0)
    assert plan.publish_at > now
    assert plan.window_start == shanghai(2026, 12, 18, 22, 0)
    assert plan.window_end == shanghai(2026, 12, 25, 22, 0)

    # 周六 01:30 仍在同一期；到点后仍是同一期
    assert latest_plan(shanghai(2026, 12, 26, 1, 30), cfg) == plan
    assert latest_plan(shanghai(2026, 12, 26, 2, 0), cfg) == plan


def test_utc_now_is_converted_to_config_timezone() -> None:
    cfg = make_config()  # 周六 06:00 Asia/Shanghai
    # UTC 周五 21:59 == 上海周六 05:59 → 仍是上一期
    before = latest_plan(datetime(2026, 12, 25, 21, 59, tzinfo=UTC), cfg)
    assert before.report_id == "weekly:2026-12-19"
    assert before.window_end == shanghai(2026, 12, 19, 6)

    # UTC 周五 22:00 == 上海周六 06:00 → 本期
    at = latest_plan(datetime(2026, 12, 25, 22, 0, tzinfo=UTC), cfg)
    assert at.report_id == "weekly:2026-12-26"
    assert at.window_end == shanghai(2026, 12, 26, 6)

    # UTC 周一 02:00 == 上海周一 10:00 → 仍是周六 12-26 期
    monday = latest_plan(datetime(2026, 12, 28, 2, 0, tzinfo=UTC), cfg)
    assert monday.report_id == "weekly:2026-12-26"


def test_config_timezone_is_used_for_publish_and_window() -> None:
    cfg = make_config(timezone="UTC")  # 周六 06:00 UTC
    before = latest_plan(datetime(2026, 12, 26, 5, 59, 59, tzinfo=UTC), cfg)
    assert before.report_id == "weekly:2026-12-19"
    assert before.window_end == datetime(2026, 12, 19, 6, 0, tzinfo=UTC)

    plan = latest_plan(datetime(2026, 12, 26, 6, 0, tzinfo=UTC), cfg)
    assert plan.report_id == "weekly:2026-12-26"
    assert plan.publish_at == datetime(2026, 12, 26, 6, 0, tzinfo=UTC)
    assert plan.window_start == datetime(2026, 12, 19, 6, 0, tzinfo=UTC)
    assert plan.window_end == datetime(2026, 12, 26, 6, 0, tzinfo=UTC)

    # 同一瞬间以上海时间给出，仍换算回配置时区（UTC）判断
    assert latest_plan(shanghai(2026, 12, 26, 15, 0), cfg) == plan
    assert latest_plan(shanghai(2026, 12, 26, 13, 59, 59), cfg).report_id == "weekly:2026-12-19"


def test_now_ahead_of_config_timezone_is_converted_back() -> None:
    # 配置时区 UTC、每天 23:59 发布；上海时间 2026-12-28 02:00 == UTC 2026-12-27 18:00。
    # 此时 12-27 23:59 UTC 尚未开始，最近一期应为 12-26；若忽略换算会误判到 12-27 甚至无解。
    cfg = make_config(
        report_type="daily", weekday=None, time=time(23, 59), timezone="UTC"
    )
    now = shanghai(2026, 12, 28, 2, 0)
    plan = latest_plan(now, cfg)
    assert plan.report_id == "daily:2026-12-26"
    assert plan.publish_at == datetime(2026, 12, 26, 23, 59, tzinfo=UTC)
    assert plan.start_at == datetime(2026, 12, 26, 23, 59, tzinfo=UTC)
    assert plan.window_start == datetime(2026, 12, 25, 23, 59, tzinfo=UTC)
    assert plan.window_end == datetime(2026, 12, 26, 23, 59, tzinfo=UTC)


def test_now_with_other_offset_is_converted() -> None:
    cfg = make_config()
    tokyo = timezone(timedelta(hours=9), "Asia/Tokyo")
    # 东京周五 23:00 == 上海周五 22:00 → 上一期
    assert (
        latest_plan(datetime(2026, 12, 25, 23, 0, tzinfo=tokyo), cfg).report_id
        == "weekly:2026-12-19"
    )
    # 东京周六 07:00 == 上海周六 06:00 → 本期
    assert (
        latest_plan(datetime(2026, 12, 26, 7, 0, tzinfo=tokyo), cfg).report_id
        == "weekly:2026-12-26"
    )


def test_cross_month_daily_window() -> None:
    cfg = make_config(report_type="daily", weekday=None)
    before = latest_plan(shanghai(2026, 3, 1, 5, 59, 59), cfg)
    assert before.report_id == "daily:2026-02-28"
    assert before.window_start == shanghai(2026, 2, 27, 6)
    assert before.window_end == shanghai(2026, 2, 28, 6)

    at = latest_plan(shanghai(2026, 3, 1, 6, 0), cfg)
    assert at.report_id == "daily:2026-03-01"
    assert at.window_start == shanghai(2026, 2, 28, 6)
    assert at.window_end == shanghai(2026, 3, 1, 6)


def test_cross_month_weekly_window() -> None:
    cfg = make_config()
    # 2026-11-07 周六；窗口跨 10 月/11 月
    plan = latest_plan(shanghai(2026, 11, 7, 16, 0), cfg)
    assert plan.report_id == "weekly:2026-11-07"
    assert plan.window_start == shanghai(2026, 10, 31, 6)
    assert plan.window_end == shanghai(2026, 11, 7, 6)


def test_cross_year_weekly_window() -> None:
    cfg = make_config()
    # 2027-01-01 周五 → 仍取 2026-12-26 期（上一自然年）
    assert latest_plan(shanghai(2027, 1, 1, 12, 0), cfg).report_id == "weekly:2026-12-26"
    assert (
        latest_plan(shanghai(2027, 1, 2, 5, 59, 59), cfg).report_id
        == "weekly:2026-12-26"
    )

    plan = latest_plan(shanghai(2027, 1, 2, 6, 0), cfg)
    assert plan.report_id == "weekly:2027-01-02"
    assert plan.publish_date == date(2027, 1, 2)
    assert plan.window_start == shanghai(2026, 12, 26, 6)
    assert plan.window_end == shanghai(2027, 1, 2, 6)


def test_cross_year_ahead_window() -> None:
    cfg = make_config(run_ahead_hours=4)  # 2027-01-02 周六 06:00 发布 → 02:00 开始
    assert (
        latest_plan(shanghai(2027, 1, 2, 1, 59, 59), cfg).report_id
        == "weekly:2026-12-26"
    )
    previous = latest_plan(shanghai(2027, 1, 2, 1, 59, 59), cfg)
    assert previous.window_start == shanghai(2026, 12, 19, 2)
    assert previous.window_end == shanghai(2026, 12, 26, 2)

    now = shanghai(2027, 1, 2, 2, 0)
    plan = latest_plan(now, cfg)
    assert plan.report_id == "weekly:2027-01-02"
    assert plan.start_at == shanghai(2027, 1, 2, 2)
    assert plan.publish_at == shanghai(2027, 1, 2, 6)
    assert plan.publish_at > now
    assert plan.window_start == shanghai(2026, 12, 26, 2)
    assert plan.window_end == shanghai(2027, 1, 2, 2)


def test_cross_year_daily_window() -> None:
    cfg = make_config(report_type="daily", weekday=None)
    new_year = latest_plan(shanghai(2027, 1, 1, 6, 0), cfg)
    assert new_year.report_id == "daily:2027-01-01"
    assert new_year.window_start == shanghai(2026, 12, 31, 6)
    assert new_year.window_end == shanghai(2027, 1, 1, 6)


def test_daily_midnight_boundary() -> None:
    cfg = make_config(report_type="daily", weekday=None, time=time(0, 0))
    assert latest_plan(shanghai(2026, 12, 27, 23, 59, 59), cfg).report_id == "daily:2026-12-27"

    plan = latest_plan(shanghai(2026, 12, 28, 0, 0), cfg)
    assert plan.report_id == "daily:2026-12-28"
    assert plan.start_at == shanghai(2026, 12, 28, 0, 0)
    assert plan.window_start == shanghai(2026, 12, 27, 0, 0)


@pytest.mark.parametrize(
    "cfg",
    [
        make_config(time=time(2, 0), run_ahead_hours=4),  # 开始时刻跨到前一天
        make_config(time=time(6, 0), run_ahead_hours=0),
        make_config(time=time(0, 0), run_ahead_hours=4),
        make_config(report_type="daily", weekday=None, time=time(1, 0), run_ahead_hours=4),
        make_config(report_type="daily", weekday=None, time=time(6, 0), run_ahead_hours=0),
        make_config(timezone="UTC"),
    ],
)
def test_latest_plan_matches_brute_force_reference(cfg: UpdateConfig) -> None:
    """独立参照实现：枚举前后 9 天的所有期次，取 start_at <= now 中最晚的一期。

    仅覆盖无 DST 的 Asia/Shanghai 与 UTC；参照实现复用了 `plan_for_date`，无法独立
    验证 UTC 瞬时语义。DST 用例见文件末尾，直接断言 UTC 瞬时与时长差。
    """
    tz = resolve_timezone(cfg.timezone)
    sample_times = [
        (0, 0, 0),
        (1, 59, 59),
        (2, 0, 0),
        (5, 59, 59),
        (6, 0, 0),
        (21, 59, 59),
        (22, 0, 0),
        (23, 59, 59),
    ]
    for day_offset in range(12):
        day = date(2026, 12, 24) + timedelta(days=day_offset)
        for hour, minute, second in sample_times:
            now = datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=tz)
            expected: ReportPlan | None = None
            for delta in range(-9, 10):
                try:
                    candidate = plan_for_date(cfg, day + timedelta(days=delta))
                except ValueError:
                    continue
                if candidate.start_at <= now and (
                    expected is None or candidate.start_at > expected.start_at
                ):
                    expected = candidate
            assert expected is not None
            assert latest_plan(now, cfg) == expected, f"now={now.isoformat()} cfg={cfg}"


def test_latest_plan_rejects_naive_now() -> None:
    with pytest.raises(ValueError, match="aware"):
        latest_plan(datetime(2026, 12, 26, 6, 0), make_config())


def test_latest_plan_rejects_non_datetime() -> None:
    with pytest.raises(TypeError):
        latest_plan(date(2026, 12, 26), make_config())  # type: ignore[arg-type]


def test_weekly_without_weekday_rejected_by_latest_plan() -> None:
    with pytest.raises(ValueError, match="weekday"):
        latest_plan(shanghai(2026, 12, 26, 6, 0), make_config(weekday=None))


def test_unknown_report_type_rejected() -> None:
    cfg = make_config(report_type="monthly")
    with pytest.raises(ValueError, match="report_type"):
        plan_for_date(cfg, date(2026, 12, 26))
    with pytest.raises(ValueError, match="report_type"):
        latest_plan(shanghai(2026, 12, 26, 6, 0), cfg)


# ---------------------------------------------------------------------------
# DST（America/New_York）
#
# 2026 年美国夏令时：3-8（周日）02:00 EST → 03:00 EDT；11-1（周日）02:00 EDT → 01:00 EST。
# 以下用例不复用 plan_for_date 作参照，直接断言 UTC 瞬时、UTC 时长差与本地偏移，
# 以便抓出"按墙上时间算 ahead/窗口"或"静默挪 1h"的问题。
# ---------------------------------------------------------------------------


def test_spring_forward_daily_ahead_is_actual_four_hours() -> None:
    cfg = make_config(
        report_type="daily",
        weekday=None,
        time=time(6, 0),
        run_ahead_hours=4,
        timezone="America/New_York",
    )
    plan = plan_for_date(cfg, date(2026, 3, 8))

    # 发布点：本地 06:00 EDT（-04:00）= 10:00Z，保持本地墙上时间
    assert plan.publish_at == new_york(2026, 3, 8, 6, 0)
    assert plan.publish_at.utcoffset() == timedelta(hours=-4)
    assert plan.publish_at.astimezone(UTC) == utc(2026, 3, 8, 10, 0)

    # 提前 4 个实际小时 → 06:00Z = 本地 01:00 EST（-05:00），不是墙上 02:00
    assert plan.start_at == new_york(2026, 3, 8, 1, 0)
    assert plan.start_at.utcoffset() == timedelta(hours=-5)
    assert plan.start_at.astimezone(UTC) == utc(2026, 3, 8, 6, 0)
    assert_actual_span(plan.start_at, plan.publish_at, timedelta(hours=4))
    assert plan.window_end == plan.start_at

    # 日报窗口是实际 24h：06:00Z 往前一天 = 3-7 06:00Z = 本地 3-7 01:00 EST
    assert plan.window_start == new_york(2026, 3, 7, 1, 0)
    assert plan.window_start.utcoffset() == timedelta(hours=-5)
    assert plan.window_start.astimezone(UTC) == utc(2026, 3, 7, 6, 0)
    assert_actual_span(plan.window_start, plan.window_end, timedelta(hours=24))


def test_spring_forward_latest_plan_boundary_and_review_repro() -> None:
    cfg = make_config(
        report_type="daily",
        weekday=None,
        time=time(6, 0),
        run_ahead_hours=4,
        timezone="America/New_York",
    )
    # 2026-03-08 01:00 EST == 06:00Z 是 03-08 期次开始时刻
    before = latest_plan(new_york(2026, 3, 8, 0, 59, 59), cfg)
    assert before.report_id == "daily:2026-03-07"
    assert before.start_at.astimezone(UTC) == utc(2026, 3, 7, 7, 0)
    assert latest_plan(utc(2026, 3, 8, 5, 59, 59), cfg) == before

    at_start = latest_plan(new_york(2026, 3, 8, 1, 0, 0), cfg)
    assert at_start.report_id == "daily:2026-03-08"
    assert at_start.start_at.astimezone(UTC) == utc(2026, 3, 8, 6, 0)
    assert at_start.publish_at.astimezone(UTC) == utc(2026, 3, 8, 10, 0)
    assert at_start.start_at == at_start.window_end

    # 审查复现：2026-03-08T01:30:00-05:00（06:30Z）必须已进入 03-08 期次
    repro = latest_plan(new_york(2026, 3, 8, 1, 30, 0), cfg)
    assert repro.report_id == "daily:2026-03-08"
    assert repro.start_at.astimezone(UTC) == utc(2026, 3, 8, 6, 0)
    assert repro.publish_at.astimezone(UTC) == utc(2026, 3, 8, 10, 0)
    assert_actual_span(repro.start_at, repro.publish_at, timedelta(hours=4))
    assert repro.start_at <= new_york(2026, 3, 8, 1, 30, 0) < repro.publish_at
    assert latest_plan(utc(2026, 3, 8, 6, 30), cfg) == repro


def test_spring_forward_weekly_window_is_actual_168_hours() -> None:
    cfg = make_config(
        weekday=6,
        time=time(6, 0),
        run_ahead_hours=0,
        timezone="America/New_York",
    )
    plan = plan_for_date(cfg, date(2026, 3, 8))

    assert plan.publish_at == new_york(2026, 3, 8, 6, 0)  # 06:00-04:00 = 10:00Z
    assert plan.publish_at.utcoffset() == timedelta(hours=-4)
    assert plan.publish_at.astimezone(UTC) == utc(2026, 3, 8, 10, 0)
    assert plan.start_at == plan.publish_at
    assert plan.window_end == plan.start_at
    assert plan.window_start == new_york(2026, 3, 1, 5, 0)  # 05:00-05:00 = 10:00Z
    assert plan.window_start.utcoffset() == timedelta(hours=-5)
    assert plan.window_start.astimezone(UTC) == utc(2026, 3, 1, 10, 0)

    # 墙上时间差是 7d1h，但实际窗口必须是 168h（旧实现会算出 169h）
    wall = plan.window_end.replace(tzinfo=None) - plan.window_start.replace(tzinfo=None)
    assert wall == timedelta(days=7, hours=1)
    assert_actual_span(plan.window_start, plan.window_end, timedelta(hours=168))


def test_spring_forward_weekly_ahead_enters_future_publish_before_02_00() -> None:
    cfg = make_config(
        weekday=6,
        time=time(6, 0),
        run_ahead_hours=4,
        timezone="America/New_York",
    )
    plan = plan_for_date(cfg, date(2026, 3, 8))
    assert plan.publish_at.astimezone(UTC) == utc(2026, 3, 8, 10, 0)  # 06:00 EDT
    assert plan.start_at == new_york(2026, 3, 8, 1, 0)  # 01:00 EST = 06:00Z
    assert plan.start_at.utcoffset() == timedelta(hours=-5)
    assert plan.start_at.astimezone(UTC) == utc(2026, 3, 8, 6, 0)
    assert_actual_span(plan.start_at, plan.publish_at, timedelta(hours=4))
    assert plan.window_start.astimezone(UTC) == utc(2026, 3, 1, 6, 0)
    assert_actual_span(plan.window_start, plan.window_end, timedelta(hours=168))

    # 00:59:59 EST 仍是上一期；01:00 EST（01:30 复现同）已进入 03-08 期次
    assert latest_plan(new_york(2026, 3, 8, 0, 59, 59), cfg).report_id == "weekly:2026-03-01"
    assert latest_plan(new_york(2026, 3, 8, 1, 0, 0), cfg) == plan
    assert latest_plan(new_york(2026, 3, 8, 1, 30, 0), cfg) == plan
    assert latest_plan(utc(2026, 3, 8, 6, 30), cfg) == plan


def test_fall_back_daily_ahead_is_actual_four_hours() -> None:
    cfg = make_config(
        report_type="daily",
        weekday=None,
        time=time(5, 0),
        run_ahead_hours=4,
        timezone="America/New_York",
    )
    plan = plan_for_date(cfg, date(2026, 11, 1))

    # 发布点：本地 05:00 EST（-05:00）= 10:00Z
    assert plan.publish_at == new_york(2026, 11, 1, 5, 0)
    assert plan.publish_at.utcoffset() == timedelta(hours=-5)
    assert plan.publish_at.astimezone(UTC) == utc(2026, 11, 1, 10, 0)

    # 提前 4 个实际小时 → 06:00Z = 本地 01:00 EST（-05:00，fall-back 第二次出现）；
    # 旧实现按墙上减 4h 会得到 01:00 EDT（05:00Z），实际提前了 5h。
    assert plan.start_at == new_york(2026, 11, 1, 1, 0, fold=1)
    assert plan.start_at.utcoffset() == timedelta(hours=-5)
    assert plan.start_at.astimezone(UTC) == utc(2026, 11, 1, 6, 0)
    assert_actual_span(plan.start_at, plan.publish_at, timedelta(hours=4))
    assert plan.window_end == plan.start_at

    # 日报窗口是实际 24h：06:00Z 往前一天 = 10-31 06:00Z = 本地 10-31 02:00 EDT
    assert plan.window_start == new_york(2026, 10, 31, 2, 0)
    assert plan.window_start.utcoffset() == timedelta(hours=-4)
    assert plan.window_start.astimezone(UTC) == utc(2026, 10, 31, 6, 0)
    assert_actual_span(plan.window_start, plan.window_end, timedelta(hours=24))


def test_fall_back_latest_plan_boundaries_and_fold_distinction() -> None:
    cfg = make_config(
        report_type="daily",
        weekday=None,
        time=time(5, 0),
        run_ahead_hours=4,
        timezone="America/New_York",
    )
    # 2026-11-01 06:00Z == 01:00 EST（fold=1）是 11-01 期次开始；此前仍是 10-31 期次
    before = latest_plan(new_york(2026, 11, 1, 1, 59, 59, fold=0), cfg)
    assert before.report_id == "daily:2026-10-31"
    assert before.start_at.astimezone(UTC) == utc(2026, 10, 31, 5, 0)
    assert before.publish_at.astimezone(UTC) == utc(2026, 10, 31, 9, 0)
    assert latest_plan(utc(2026, 11, 1, 5, 59, 59), cfg) == before

    at_start = latest_plan(utc(2026, 11, 1, 6, 0), cfg)
    assert at_start.report_id == "daily:2026-11-01"
    assert at_start.start_at.astimezone(UTC) == utc(2026, 11, 1, 6, 0)
    assert at_start.publish_at.astimezone(UTC) == utc(2026, 11, 1, 10, 0)
    assert at_start.window_end == at_start.start_at

    # 同一本地钟面 01:30：fold=0（EDT，05:30Z）仍属 10-31；fold=1（EST，06:30Z）已属 11-01
    first_pass = latest_plan(new_york(2026, 11, 1, 1, 30, fold=0), cfg)
    second_pass = latest_plan(new_york(2026, 11, 1, 1, 30, fold=1), cfg)
    assert first_pass.report_id == "daily:2026-10-31"
    assert second_pass.report_id == "daily:2026-11-01"
    assert first_pass.start_at.astimezone(UTC) == utc(2026, 10, 31, 5, 0)
    assert second_pass.start_at.astimezone(UTC) == utc(2026, 11, 1, 6, 0)
    # 用 UTC 表示同一瞬间，结论一致（05:30Z / 06:30Z）
    assert latest_plan(utc(2026, 11, 1, 5, 30), cfg) == first_pass
    assert latest_plan(utc(2026, 11, 1, 6, 30), cfg) == second_pass


def test_fall_back_weekly_window_is_actual_168_hours() -> None:
    cfg = make_config(
        weekday=6,
        time=time(6, 0),
        run_ahead_hours=0,
        timezone="America/New_York",
    )
    plan = plan_for_date(cfg, date(2026, 11, 1))

    assert plan.publish_at == new_york(2026, 11, 1, 6, 0)  # 06:00-05:00 = 11:00Z
    assert plan.publish_at.utcoffset() == timedelta(hours=-5)
    assert plan.publish_at.astimezone(UTC) == utc(2026, 11, 1, 11, 0)
    assert plan.start_at == plan.publish_at
    assert plan.window_end == plan.start_at
    assert plan.window_start == new_york(2026, 10, 25, 7, 0)  # 07:00-04:00 = 11:00Z
    assert plan.window_start.utcoffset() == timedelta(hours=-4)
    assert plan.window_start.astimezone(UTC) == utc(2026, 10, 25, 11, 0)

    # 墙上时间差是 6d23h，但实际窗口必须是 168h（旧实现会算出 167h）
    wall = plan.window_end.replace(tzinfo=None) - plan.window_start.replace(tzinfo=None)
    assert wall == timedelta(days=6, hours=23)
    assert_actual_span(plan.window_start, plan.window_end, timedelta(hours=168))

    # 11-01 06:00 EST（11:00Z）开始；05:59:59 EST（10:59:59Z）仍是 10-25 期次
    assert latest_plan(new_york(2026, 11, 1, 5, 59, 59), cfg).report_id == "weekly:2026-10-25"
    assert latest_plan(utc(2026, 11, 1, 11, 0), cfg).report_id == "weekly:2026-11-01"


def test_ambiguous_publish_time_uses_first_occurrence_fold_zero() -> None:
    # 2026-11-01 01:30 在纽约出现两次；发布时刻取 fold=0（EDT，-04:00，05:30Z）
    cfg = make_config(
        report_type="daily",
        weekday=None,
        time=time(1, 30),
        run_ahead_hours=0,
        timezone="America/New_York",
    )
    plan = plan_for_date(cfg, date(2026, 11, 1))
    assert plan.publish_at.fold == 0
    assert plan.publish_at.utcoffset() == timedelta(hours=-4)
    assert plan.publish_at.astimezone(UTC) == utc(2026, 11, 1, 5, 30)
    roundtrip = plan.publish_at.astimezone(UTC).astimezone(NEW_YORK)
    assert roundtrip.replace(tzinfo=None) == plan.publish_at.replace(tzinfo=None)
    assert roundtrip.fold == 0
    assert plan.start_at == plan.publish_at
    assert plan.window_start.astimezone(UTC) == utc(2026, 10, 31, 5, 30)
    assert_actual_span(plan.window_start, plan.window_end, timedelta(hours=24))

    # fold=0 的发布点提前 4 个实际小时 → 11-01 01:30Z = 本地 10-31 21:30 EDT
    ahead_cfg = make_config(
        report_type="daily",
        weekday=None,
        time=time(1, 30),
        run_ahead_hours=4,
        timezone="America/New_York",
    )
    ahead = plan_for_date(ahead_cfg, date(2026, 11, 1))
    assert ahead.publish_at.utcoffset() == timedelta(hours=-4)
    assert ahead.publish_at.astimezone(UTC) == utc(2026, 11, 1, 5, 30)
    assert ahead.start_at == new_york(2026, 10, 31, 21, 30)
    assert ahead.start_at.astimezone(UTC) == utc(2026, 11, 1, 1, 30)
    assert_actual_span(ahead.start_at, ahead.publish_at, timedelta(hours=4))
    assert ahead.window_start.astimezone(UTC) == utc(2026, 10, 31, 1, 30)
    assert_actual_span(ahead.window_start, ahead.window_end, timedelta(hours=24))

    # 即使调用方手工传入 fold=1 的 time，也固定取首次出现（fold=0）
    fold_cfg = make_config(
        report_type="daily",
        weekday=None,
        time=time(1, 30, fold=1),
        run_ahead_hours=0,
        timezone="America/New_York",
    )
    fold_plan = plan_for_date(fold_cfg, date(2026, 11, 1))
    assert fold_plan.publish_at.fold == 0
    assert fold_plan.publish_at.utcoffset() == timedelta(hours=-4)
    assert fold_plan.publish_at.astimezone(UTC) == utc(2026, 11, 1, 5, 30)


@pytest.mark.parametrize("bad_time", [time(2, 0), time(2, 30), time(2, 59)])
def test_spring_forward_nonexistent_publish_time_raises(bad_time: time) -> None:
    cfg = make_config(
        report_type="daily",
        weekday=None,
        time=bad_time,
        timezone="America/New_York",
    )
    with pytest.raises(ValueError) as excinfo:
        plan_for_date(cfg, date(2026, 3, 8))
    msg = str(excinfo.value)
    assert "America/New_York" in msg
    assert "2026-03-08" in msg
    assert bad_time.strftime("%H:%M") in msg
    assert "夏令时" in msg
    assert "不存在" in msg
    assert "update.time" in msg


def test_spring_forward_nonexistent_weekly_publish_time_raises() -> None:
    cfg = make_config(
        weekday=6,
        time=time(2, 30),
        timezone="America/New_York",
    )
    with pytest.raises(ValueError, match="夏令时"):
        plan_for_date(cfg, date(2026, 3, 8))


@pytest.mark.parametrize(
    ("good_time", "expected_utc"),
    [
        (time(1, 59), utc(2026, 3, 8, 6, 59)),
        (time(3, 0), utc(2026, 3, 8, 7, 0)),
    ],
)
def test_times_adjacent_to_spring_forward_gap_are_valid(
    good_time: time, expected_utc: datetime
) -> None:
    cfg = make_config(
        report_type="daily",
        weekday=None,
        time=good_time,
        timezone="America/New_York",
    )
    plan = plan_for_date(cfg, date(2026, 3, 8))
    assert plan.publish_at.astimezone(UTC) == expected_utc


def test_latest_plan_with_nonexistent_publish_time() -> None:
    cfg = make_config(
        report_type="daily",
        weekday=None,
        time=time(2, 30),
        timezone="America/New_York",
    )
    # 3-7 当天正常：下一期（3-8）发布时刻不存在不应误伤当天/上一期选择
    assert latest_plan(new_york(2026, 3, 7, 12, 0), cfg).report_id == "daily:2026-03-07"
    assert latest_plan(new_york(2026, 3, 7, 2, 0), cfg).report_id == "daily:2026-03-06"

    # 3-8 是当前应发布日且发布时刻不存在：明确报错，不静默回退/挪动
    with pytest.raises(ValueError) as excinfo:
        latest_plan(new_york(2026, 3, 8, 1, 0), cfg)
    msg = str(excinfo.value)
    assert "2026-03-08" in msg
    assert "夏令时" in msg
    assert "不存在" in msg

    # 下一期正常开始后（3-9 02:30 EDT = 06:30Z 之后）恢复
    assert latest_plan(new_york(2026, 3, 9, 3, 0), cfg).report_id == "daily:2026-03-09"


def test_latest_plan_weekly_around_nonexistent_publish_sunday() -> None:
    cfg = make_config(
        weekday=6,
        time=time(2, 30),
        timezone="America/New_York",
    )
    # 周六（3-7）仍取上一期 3-1，不因次日发布时刻不存在而报错
    assert latest_plan(new_york(2026, 3, 7, 12, 0), cfg).report_id == "weekly:2026-03-01"
    # 周日（3-8）当前应发布时刻不存在 → 报错
    with pytest.raises(ValueError, match="夏令时"):
        latest_plan(new_york(2026, 3, 8, 1, 0), cfg)
