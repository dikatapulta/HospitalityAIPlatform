"""Месяц отеля и коды ошибок модуля billing (spec 0097 §2.1, §3).

Месяц — `date` первого числа. Его окно — полночь 1-го числа и полночь 1-го числа следующего
месяца по поясу отеля, переведённые в UTC (FOUNDATION §9, канон
`day_summary._local_midnight_utc`): границы считаются от полуночей, а не «плюс 30 дней».
Пояс берётся из конфига отеля; отель без конфига — UTC (канон `day_summary._tenant_config`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.platform.config import TENANT_NOT_CONFIGURED_ERROR_CODE, load_tenant_config
from hospitality.shared.config import get_settings
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import current_tenant_id

# Каталог — docs/runbooks/errors.md (R-8).
ERR_BILLING_NO_PLAN: Final = "ERR-BILLING-001"
ERR_BILLING_MONTH_REFUSED: Final = "ERR-BILLING-002"
ERR_BILLING_STATEMENT_REFUSED: Final = "ERR-BILLING-003"


@dataclass(frozen=True)
class MonthWindow:
    """UTC-окно месяца отеля `[start, end)` и сегодняшняя дата отеля."""

    month: date
    start: datetime
    end: datetime
    hotel_today: date


def month_start(day: date) -> date:
    return day.replace(day=1)


def next_month(month: date) -> date:
    return (month.replace(day=28) + timedelta(days=4)).replace(day=1)


def refuse_month(message: str) -> AppError:
    return AppError(code=ERR_BILLING_MONTH_REFUSED, message=message, status_code=409)


async def month_window(month: date) -> MonthWindow:
    """Окно месяца текущего тенанта (внутри `tenant_context`)."""
    async with session_scope() as session:
        return await window_in(session, month)


async def window_in(session: AsyncSession, month: date) -> MonthWindow:
    if month.day != 1:
        raise ValueError("месяц ведомости — первое число месяца")
    zone = await _hotel_zone(session)
    return MonthWindow(
        month=month,
        start=_local_midnight_utc(month, zone),
        end=_local_midnight_utc(next_month(month), zone),
        hotel_today=utc_now().astimezone(zone).date(),
    )


def ensure_month_countable(window: MonthWindow) -> None:
    """Ведомость — за законченный месяц, чьи сообщения и проживания ещё хранятся (§2.1)."""
    if window.month >= month_start(window.hotel_today):
        raise refuse_month(
            f"Месяц {window.month:%Y-%m} ещё не закончился по времени отеля — "
            "ведомость составляют после его конца."
        )
    # Срок хранения отсчитывается от начала месяца: его первые сообщения удаляются раньше
    # последних, и неполный месяц дал бы ложно малые счётчики без единого признака.
    retention_days = get_settings().messages_retention_days
    if window.start < utc_now() - timedelta(days=retention_days):
        raise refuse_month(
            f"Месяц {window.month:%Y-%m} начался больше {retention_days} дней назад: "
            "сообщения и проживания его начала уже удалены сроком хранения, счётчики были бы "
            "ложно малы."
        )


async def _hotel_zone(session: AsyncSession) -> tzinfo:
    try:
        config = await load_tenant_config(session, current_tenant_id())
    except AppError as error:
        if error.code != TENANT_NOT_CONFIGURED_ERROR_CODE:
            raise
        return UTC
    return config.tzinfo


def _local_midnight_utc(day: date, zone: tzinfo) -> datetime:
    return datetime.combine(day, time.min, tzinfo=zone).astimezone(UTC)
