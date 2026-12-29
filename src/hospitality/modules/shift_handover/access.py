"""Кто работает с кассой смены и какая смена сейчас (spec 0103 §9, §3).

Раздел — служба ресепшена любого уровня и менеджер; остальным и при выключенном флаге отеля
(`TenantConfig.shift_handover.enabled`) — ERR-HANDOVER-001, как несуществующему разделу.
Исправление после закрытия, «Передана на бумаге» и список прошлых смен — старший ресепшена
(уровень `senior` со службой ресепшена) и менеджер: ERR-HANDOVER-005. Новой роли нет.

Смена — по поясу отеля: текущая — последняя начавшаяся сегодня, а до начала первой — последняя
вчерашняя; смена через полночь получает дату своего начала.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from hospitality.modules.shift_handover.errors import bad_value, not_found, senior_only
from hospitality.platform.config import load_tenant_config
from hospitality.platform.models import StaffRole
from hospitality.platform.shift_handover_config import HandoverShift, ShiftHandoverConfig
from hospitality.shared.db import platform_session_scope
from hospitality.shared.tenancy import current_tenant_id

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext


@dataclass(frozen=True)
class Desk:
    """Настройка раздела отеля и права сотрудника на момент действия."""

    config: ShiftHandoverConfig
    tzinfo: ZoneInfo
    senior: bool
    # Отель читает Opera (`pms_source = opera_report`): хвост связан с проживанием (#1562).
    reads_opera: bool = False

    def require_senior(self) -> None:
        if not self.senior:
            raise senior_only()

    def shift(self, key: str) -> HandoverShift:
        for shift in self.config.shifts:
            if shift.key == key:
                return shift
        raise bad_value("shift")


async def load_desk(staff: StaffContext) -> Desk:
    async with platform_session_scope() as session:
        tenant_config = await load_tenant_config(session, current_tenant_id())
    config = tenant_config.shift_handover
    manager = staff.role_key is StaffRole.MANAGER
    if not config.enabled or not (staff.is_reception or manager):
        raise not_found()
    return Desk(
        config=config,
        tzinfo=tenant_config.tzinfo,
        senior=manager or staff.role_key is StaffRole.SENIOR,
        reads_opera=tenant_config.pms_source == "opera_report",
    )


def _start(shift: HandoverShift) -> time:
    return time.fromisoformat(shift.starts_at)


def shift_at(config: ShiftHandoverConfig, local: datetime) -> tuple[date, HandoverShift]:
    """Смена, идущая в местное время `local`: дата её начала и смена конфига."""
    started = [shift for shift in config.shifts if _start(shift) <= local.time()]
    if started:
        return local.date(), started[-1]
    return local.date() - timedelta(days=1), config.shifts[-1]


def previous_shift(
    config: ShiftHandoverConfig, shift_date: date, shift_key: str, now: datetime
) -> tuple[date, HandoverShift] | None:
    """Смена перед идущей в местное время `now`; у бланка не идущей смены — None: по одной
    ссылке назад дальше прошлой смены не уходят и черновики давних смен не плодятся."""
    current_date, current = shift_at(config, now)
    if (shift_date, shift_key) != (current_date, current.key):
        return None
    index = config.shifts.index(current)
    if index > 0:
        return current_date, config.shifts[index - 1]
    return current_date - timedelta(days=1), config.shifts[-1]


def is_future(
    config: ShiftHandoverConfig, shift_date: date, shift: HandoverShift, now: datetime
) -> bool:
    """Смена ещё не началась — её передачу не открывают и не отмечают."""
    current_date, current = shift_at(config, now)
    return (shift_date, _start(shift)) > (current_date, _start(current))
