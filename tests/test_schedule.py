"""调度计划：最近一期选择、时间窗、提前模式、时区换算、跨月/跨年与校验。"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta, timezone

import pytest

from briefing.config import UpdateConfig, resolve_timezone
from briefing.schedule import ReportPlan, latest_plan, plan_for_date

SHANGHAI = timezone(timedelta(hours=8), "Asia/Shanghai")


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
    """独立参照实现：枚举前后 9 天的所有期次，取 start_at <= now 中最晚的一期。"""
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
