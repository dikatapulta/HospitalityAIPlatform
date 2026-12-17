"""Отметка доступа к табелю на членстве (spec 0096 §8): `keeper` ведёт, `viewer` смотрит.

Здесь только значение отметки, без базы: его читают `staff_auth` (`StaffContext`) и
`staff_timesheet_access` (запись и проверка по базе) — канон `sales_access.py`. Отдельным
файлом, потому что `staff_timesheet_access` сам импортирует `staff_auth`.
"""

from __future__ import annotations

import enum


class TimesheetAccess(enum.StrEnum):
    """Отметка доступа к табелю на членстве (spec 0096 §8)."""

    KEEPER = "keeper"  # «ведёт табель»: правит, закрывает месяц, грузит файлы
    VIEWER = "viewer"  # «смотрит и скачивает»

    @classmethod
    def parse(cls, value: str | None) -> TimesheetAccess | None:
        """Значение колонки; незнакомое (запись нового образа после отката) — нет доступа."""
        known = {member.value: member for member in cls}
        return known.get(value) if value is not None else None
