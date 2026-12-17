"""Коды каталога ошибок модуля timesheet (docs/runbooks/errors.md, R-8; spec 0096 §8)."""

from __future__ import annotations

from typing import Final

from hospitality.shared.errors import AppError

ERR_TIMESHEET_NOT_FOUND: Final = "ERR-TIMESHEET-001"
ERR_TIMESHEET_MONTH_CLOSED: Final = "ERR-TIMESHEET-002"
ERR_TIMESHEET_BAD_CORRECTION: Final = "ERR-TIMESHEET-003"
ERR_TIMESHEET_DAYS_PENDING: Final = "ERR-TIMESHEET-004"
ERR_TIMESHEET_FILE_UNREADABLE: Final = "ERR-TIMESHEET-005"
ERR_TIMESHEET_NUMBER_TAKEN: Final = "ERR-TIMESHEET-006"


def month_closed() -> AppError:
    """День закрытого месяца не исправляется, закрытый не закрывается повторно (409)."""
    return AppError(
        code=ERR_TIMESHEET_MONTH_CLOSED, message="Timesheet month is closed", status_code=409
    )


def bad_correction(problem: str) -> AppError:
    """Действие не подходит к дню, месяцу или настройке отеля; `problem` — класс причины (422)."""
    return AppError(
        code=ERR_TIMESHEET_BAD_CORRECTION,
        message=f"Timesheet action rejected: {problem}",
        status_code=422,
        details=[{"problem": problem}],
    )


def days_pending(count: int) -> AppError:
    """В месяце есть дни, ждущие решения: закрыть нельзя (409); число — в `details`."""
    return AppError(
        code=ERR_TIMESHEET_DAYS_PENDING,
        message=f"{count} timesheet day(s) need a decision",
        status_code=409,
        details=[{"pending_days": count}],
    )
