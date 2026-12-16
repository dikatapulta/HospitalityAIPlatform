"""Публичный интерфейс модуля housekeeping (spec 0046, FOUNDATION §5.2, R-5) —
копия канона `modules/requests/api.py`.

Единственная точка входа в модуль снаружи: кабинет персонала и джоба ретеншна
импортируют ТОЛЬКО отсюда — остальные файлы модуля приватны (контракт 5
import-linter). Здесь нет логики, только контракт.
"""

from __future__ import annotations

from hospitality.modules.housekeeping.erased_staff import clear_erased_staff_names
from hospitality.modules.housekeeping.events import (
    RoomTurnoverReported,
    RoomTurnoverStatusChanged,
)
from hospitality.modules.housekeeping.floors import (
    floor_of_room,
    list_floor_assignments,
    replace_floor_assignments,
)
from hospitality.modules.housekeeping.models import FLOOR_MAX, FLOOR_MIN, TurnoverStatus
from hospitality.modules.housekeeping.schemas import (
    ActingUser,
    CleanedByStaff,
    FloorAssignmentRead,
    RoomTurnoverRead,
    TurnoverReport,
)
from hospitality.modules.housekeeping.service import (
    DUPLICATE_REPORT_WINDOW,
    ERR_HOUSEKEEPING_DEADLINE_PASSED,
    ERR_HOUSEKEEPING_INVALID_TRANSITION,
    ERR_HOUSEKEEPING_TURNOVER_NOT_FOUND,
    OPEN_TURNOVER_STATUSES,
    TURNOVER_TRANSITIONS,
    change_turnover_status,
    clear_expired_inspection_notes,
    count_cleaned_since,
    get_turnover,
    list_open_turnovers,
    list_turnovers_ready_since,
    report_checkout,
    set_turnover_deadline,
)

__all__ = [
    "DUPLICATE_REPORT_WINDOW",
    "ERR_HOUSEKEEPING_DEADLINE_PASSED",
    "ERR_HOUSEKEEPING_INVALID_TRANSITION",
    "ERR_HOUSEKEEPING_TURNOVER_NOT_FOUND",
    "FLOOR_MAX",
    "FLOOR_MIN",
    "OPEN_TURNOVER_STATUSES",
    "TURNOVER_TRANSITIONS",
    "ActingUser",
    "CleanedByStaff",
    "FloorAssignmentRead",
    "RoomTurnoverRead",
    "RoomTurnoverReported",
    "RoomTurnoverStatusChanged",
    "TurnoverReport",
    "TurnoverStatus",
    "change_turnover_status",
    "clear_erased_staff_names",
    "clear_expired_inspection_notes",
    "count_cleaned_since",
    "floor_of_room",
    "get_turnover",
    "list_floor_assignments",
    "list_open_turnovers",
    "list_turnovers_ready_since",
    "replace_floor_assignments",
    "report_checkout",
    "set_turnover_deadline",
]
