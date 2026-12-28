"""调度计算：根据 `UpdateConfig` 与当前时间确定最近一期报告及其时间窗。

时间语义（DST 时区同样成立）：
- `publish_at` 是配置时区下的本地计划墙上时间（如「周六 06:00」）；
- `run_ahead_hours`（提前量）是按 **UTC 瞬时** 回推的实际小时数；
- 周/日窗口是按 UTC 瞬时回推的实际 168/24 小时，`window_end == start_at`；
- fall-back 重复出现的本地发布时刻取 `fold=0`（第一次出现，夏令时偏移）；
- spring-forward 被跳过的本地发布时刻直接报错，不静默挪动。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo

from briefing.config import UpdateConfig, resolve_timezone

_WEEKLY_WINDOW = timedelta(days=7)
_DAILY_WINDOW = timedelta(days=1)


@dataclass(frozen=True)
class ReportPlan:
    report_type: str
    publish_date: date
    publish_at: datetime  # 本地计划墙上时间（带 cfg.timezone；歧义时刻 fold=0）
    start_at: datetime  # 本地时间；UTC 瞬时 = publish_at(UTC) - ahead 小时
    window_start: datetime  # 本地时间；UTC 瞬时 = start_at(UTC) - 168h/24h
    window_end: datetime  # == start_at
    report_id: str  # f"{type}:{publish_date.isoformat()}"


class _NonexistentPublishTimeError(ValueError):
    """发布时刻落在 spring-forward 跳过的本地时间区间内，无法落到真实瞬间。"""


def _window_length(report_type: str) -> timedelta:
    if report_type == "weekly":
        return _WEEKLY_WINDOW
    if report_type == "daily":
        return _DAILY_WINDOW
    raise ValueError(f"未知 report_type: {report_type!r}（只支持 weekly/daily）")


def _check_weekly_weekday(cfg: UpdateConfig, publish_date: date) -> None:
    if cfg.weekday is None:
        raise ValueError("周报模式必须配置 weekday")
    if publish_date.weekday() != cfg.weekday:
        raise ValueError(
            f"publish_date {publish_date.isoformat()} 的 weekday={publish_date.weekday()} "
            f"与配置的周报日 weekday={cfg.weekday} 不一致"
        )


def _resolve_publish_at(cfg: UpdateConfig, publish_date: date, tz: tzinfo) -> datetime:
    """把发布日 + 本地时间落到时区，返回本地墙上时间（歧义时刻 fold=0）。"""
    # combine 会沿用 time.fold；这里固定 fold=0，保证 fall-back 重复时刻取首次出现。
    publish_at = datetime.combine(publish_date, cfg.time.replace(fold=0), tzinfo=tz)
    # 该墙上时间若不存在于本地（spring-forward 跳过），经 UTC round-trip 后墙上时间会改变
    # （如 02:30 → 03:30）；不能静默接受这种偏移，否则发布/提前量都会错。
    roundtrip = publish_at.astimezone(UTC).astimezone(tz)
    if roundtrip.replace(tzinfo=None) != publish_at.replace(tzinfo=None):
        raise _NonexistentPublishTimeError(
            f"{cfg.timezone} 在 {publish_date.isoformat()} 的发布时刻 "
            f"{cfg.time.strftime('%H:%M')} 因夏令时不存在（该本地时间被跳过），"
            "请调整 update.time，避免发布时刻落在夏令时跳变区间"
        )
    return publish_at


def plan_for_date(cfg: UpdateConfig, publish_date: date) -> ReportPlan:
    """为指定发布日生成计划。

    - `publish_at` 是配置时区下的本地计划墙上时间（fall-back 重复时刻取 fold=0 首次出现）；
    - `start_at` 从 `publish_at` 的 UTC 瞬时回推 `run_ahead_hours` 个**实际小时**再换回配置时区；
    - 窗口是 `start_at` 的 UTC 瞬时往前 7 天/1 天（实际 168/24 小时），`window_end == start_at`；
    - 周报要求 `publish_date` 与 `cfg.weekday` 一致，否则抛 ValueError；日报任意日期均可；
    - 发布时刻在 spring-forward 被跳过时抛 ValueError（不静默挪 1h）；
    - 用于重跑/干跑或由 `latest_plan` 调用；`cfg.enabled` 不在这里判断。
    """
    if isinstance(publish_date, datetime) or not isinstance(publish_date, date):
        raise TypeError(
            f"publish_date 必须是 datetime.date（不能是 datetime），"
            f"当前为 {type(publish_date).__name__}"
        )

    window = _window_length(cfg.report_type)
    if cfg.report_type == "weekly":
        _check_weekly_weekday(cfg, publish_date)

    tz = resolve_timezone(cfg.timezone)
    publish_at = _resolve_publish_at(cfg, publish_date, tz)
    start_at_utc = publish_at.astimezone(UTC) - timedelta(hours=cfg.run_ahead_hours)
    window_start_utc = start_at_utc - window
    start_at = start_at_utc.astimezone(tz)
    return ReportPlan(
        report_type=cfg.report_type,
        publish_date=publish_date,
        publish_at=publish_at,
        start_at=start_at,
        window_start=window_start_utc.astimezone(tz),
        window_end=start_at,
        report_id=f"{cfg.report_type}:{publish_date.isoformat()}",
    )


def latest_plan(now: datetime, cfg: UpdateConfig) -> ReportPlan:
    """取最近一个 `start_at <= now` 的期次（按 UTC 瞬时比较）。

    - `now` 必须是 aware datetime；先换算到 `cfg.timezone` 以确定"最近发布日"，
      是否已开始则按 aware 瞬时比较（等价于 `publish_at <= now + ahead`，ahead 为实际小时）。
    - 提前模式（ahead>0）下，可能已进入发布点在未来的期次（开始时刻也可能落在前一自然日），
      返回的仍是该期；`window_end == start_at`，不随 now 或 publish_at 漂移。
    - DST：fall-back 重复的发布时刻按 fold=0（首次出现）；spring-forward 跳过的发布时刻
      不存在。若最近发布日（日报=今天；周报=不晚于今天的最近周报日）或需要回退到的上一期
      不存在，抛 ValueError，不静默跳过或挪动；仅当"下一期"不存在时跳过它（前一自然日
      仍正常返回当前有效的上一期）。
    - `cfg.enabled` 由调用方判断。
    """
    if not isinstance(now, datetime):
        raise TypeError(f"now 必须是 datetime，当前为 {type(now).__name__}")
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now 必须是带时区的 datetime（aware）")

    tz = resolve_timezone(cfg.timezone)
    local_now = now.astimezone(tz)
    now_utc = now.astimezone(UTC)

    if cfg.report_type == "weekly":
        if cfg.weekday is None:
            raise ValueError("周报模式必须配置 weekday")
        days_since = (local_now.weekday() - cfg.weekday) % 7
        recent_date = local_now.date() - timedelta(days=days_since)
        span = timedelta(days=7)
    elif cfg.report_type == "daily":
        recent_date = local_now.date()
        span = timedelta(days=1)
    else:
        raise ValueError(f"未知 report_type: {cfg.report_type!r}（只支持 weekly/daily）")

    # 先看下一期：ahead 可能把开始时刻推到发布日前一天（如 02:00 发布、提前 4h → 前一天
    # 22:00），甚至在 DST 切换前夜提前进入下一期。若下一期的发布时刻在 DST 中不存在，
    # 该期不成立；这一天仍应正常返回当前有效的上一期，不能让次日配置问题误伤当天。
    upcoming_date = recent_date + span
    try:
        upcoming = plan_for_date(cfg, upcoming_date)
    except _NonexistentPublishTimeError:
        upcoming = None
    if upcoming is not None and upcoming.start_at.astimezone(UTC) <= now_utc:
        return upcoming

    # 最近发布日（当前应发布日）：不存在则直接报错，不静默回退到更早的一期。
    recent = plan_for_date(cfg, recent_date)
    if recent.start_at.astimezone(UTC) <= now_utc:
        return recent

    # 今天就是发布日但尚未开始 → 回退上一期；上一期不存在同样报错。
    return plan_for_date(cfg, recent_date - span)
