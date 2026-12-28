"""调度计算：根据 `UpdateConfig` 与当前时间确定最近一期报告及其时间窗。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from briefing.config import UpdateConfig, resolve_timezone

_WEEKLY_WINDOW = timedelta(days=7)
_DAILY_WINDOW = timedelta(days=1)


@dataclass(frozen=True)
class ReportPlan:
    report_type: str
    publish_date: date
    publish_at: datetime  # 带 cfg.timezone
    start_at: datetime  # publish_at - run_ahead_hours
    window_start: datetime  # start_at - 7d/1d
    window_end: datetime  # start_at
    report_id: str  # f"{type}:{publish_date.isoformat()}"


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


def plan_for_date(cfg: UpdateConfig, publish_date: date) -> ReportPlan:
    """为指定发布日生成计划。

    周报要求 `publish_date` 与 `cfg.weekday` 一致，否则抛 ValueError；日报任意日期
    均可。用于重跑/干跑或由 `latest_plan` 调用。`cfg.enabled` 不在这里判断。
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
    publish_at = datetime.combine(publish_date, cfg.time, tzinfo=tz)
    start_at = publish_at - timedelta(hours=cfg.run_ahead_hours)
    return ReportPlan(
        report_type=cfg.report_type,
        publish_date=publish_date,
        publish_at=publish_at,
        start_at=start_at,
        window_start=start_at - window,
        window_end=start_at,
        report_id=f"{cfg.report_type}:{publish_date.isoformat()}",
    )


def latest_plan(now: datetime, cfg: UpdateConfig) -> ReportPlan:
    """取最近一个 `start_at <= now` 的期次（等价于 `publish_at <= now + ahead`）。

    `now` 必须是 aware datetime；计算前先换算到 `cfg.timezone`。提前模式（ahead>0）
    下，若已进入某期的开始窗口但尚未到正式发布点，返回的仍是该期（publish_at 在
    未来），`window_end` 等于开始生成时刻而非 now 或 publish_at。
    """
    if not isinstance(now, datetime):
        raise TypeError(f"now 必须是 datetime，当前为 {type(now).__name__}")
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now 必须是带时区的 datetime（aware）")

    tz = resolve_timezone(cfg.timezone)
    local_now = now.astimezone(tz)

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

    # ahead 可能把开始时刻推到发布日前一天（如 02:00 发布、提前 4h → 前一天 22:00），
    # 所以先看下一期是否已开始；再看最近一个发布日；若今天就是发布日但尚未开始，
    # 则回退到上一期。
    for publish_date in (recent_date + span, recent_date, recent_date - span):
        plan = plan_for_date(cfg, publish_date)
        if plan.start_at <= local_now:
            return plan
    raise AssertionError("unreachable: 上一期的 start_at 必然早于 now")  # pragma: no cover
