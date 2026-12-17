"""«Исправить день» (spec 0096 §6, #1477): строка журнала исправлений и пересчёт дня;
для карточки дня — журнал дня и отметки работника вокруг него.

`correct_day` пишет строку `timesheet_corrections` и пересчитывает дни той же транзакцией под
замком дней отеля (`days.lock_days`): отметки не трогаются, исправление входит в расчёт поверх
них (`journal.py`). Проверки по настройке отеля — ERR-TIMESHEET-003 с классом причины:
`reason` — причины нет в списке отеля; `comment` — у «Другое» нет комментария; `code` — кода
нет среди кодов отсутствия отеля; `future` — день ещё не наступил (отсутствие можно отметить
вперёд); `no_shift` — «Считать по графику» в день без смены. День закрытого месяца —
ERR-TIMESHEET-002, работника нет — ERR-TIMESHEET-001.

Комментарий — шифртекстом (в нём бывают имена и подробности о здоровье). Права (`keeper`)
проверяет вызывающий — кабинет. В логах — id, вид и число дней, без значений и комментария.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.timesheet.days import (
    hotel_config,
    load_assignments,
    lock_days,
    recalculate_in_session,
    today_local,
)
from hospitality.modules.timesheet.errors import (
    ERR_TIMESHEET_NOT_FOUND,
    bad_correction,
    month_closed,
)
from hospitality.modules.timesheet.export import absence_codes
from hospitality.modules.timesheet.journal import (
    change_text,
    closed_months,
    corrected_plans,
    load_effects,
    ordered,
)
from hospitality.modules.timesheet.models import (
    TimesheetClockId,
    TimesheetDay,
    TimesheetEmployee,
    TimesheetPunch,
)
from hospitality.modules.timesheet.month_models import CorrectionKind, TimesheetCorrection
from hospitality.modules.timesheet.month_schemas import CorrectionCreate, CorrectionRead, PunchRead
from hospitality.modules.timesheet.plan import local_midnight, plan_days
from hospitality.platform.config import TenantConfig
from hospitality.platform.field_encryption import decrypt_field, encrypt_field, field_aad
from hospitality.platform.timesheet_config import OTHER_REASON
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

_COMMENT = "comment_ciphertext"


async def correct_day(correction: CorrectionCreate, *, actor_user_id: uuid.UUID) -> CorrectionRead:
    """Записать исправление и пересчитать задетые дни; вернуть строку журнала."""
    config = await hotel_config()
    today = await today_local(config)
    _check(correction, config, today)
    row = TimesheetCorrection(
        id=uuid.uuid4(),
        tenant_id=current_tenant_id(),
        employee_id=correction.employee_id,
        date_from=correction.work_date,
        date_to=correction.last_date,
        kind=correction.kind,
        values=_values(correction, config),
        reason=correction.reason,
        created_by_id=actor_user_id,
        created_at=utc_now(),
    )
    if correction.comment is not None:
        row.comment_ciphertext = encrypt_field(correction.comment, _aad(row))
    async with session_scope() as session:
        await lock_days(session)
        if await session.get(TimesheetEmployee, correction.employee_id) is None:
            raise AppError(
                code=ERR_TIMESHEET_NOT_FOUND,
                message=f"Employee {correction.employee_id} not found",
                status_code=404,
            )
        if await closed_months(session, row.date_from, row.date_to):
            raise month_closed()
        if correction.kind is CorrectionKind.AS_SCHEDULED:
            await _require_shift(session, correction.employee_id, row.date_from, config)
        session.add(row)
        await session.flush()
        # Смена через полночь делит часы с завтрашним днём — его тоже.
        changed = await recalculate_in_session(
            session,
            [correction.employee_id],
            row.date_from,
            min(row.date_to + timedelta(days=1), today),
            config=config,
        )
    logger.info(
        "timesheet.day_corrected",
        employee_id=str(correction.employee_id),
        kind=correction.kind.value,
        days=(row.date_to - row.date_from).days + 1,
        changed=changed,
        actor_user_id=str(actor_user_id),
    )
    return _read(row, config)


async def day_punches(employee_id: uuid.UUID, work_date: date) -> list[PunchRead]:
    """Отметки работника в карточке дня: календарный день отеля, расширенный до прихода
    и ухода дня (смена через полночь), по времени."""
    zone = (await hotel_config()).tzinfo
    since = local_midnight(work_date, zone)
    until = local_midnight(work_date + timedelta(days=1), zone)
    async with session_scope() as session:
        day = await session.scalar(
            select(TimesheetDay).where(
                TimesheetDay.employee_id == employee_id, TimesheetDay.work_date == work_date
            )
        )
        if day is not None and day.first_in is not None:
            since = min(since, day.first_in)
        if day is not None and day.last_out is not None:
            until = max(until, day.last_out + timedelta(seconds=1))
        rows = await session.execute(
            select(TimesheetPunch.punched_at, TimesheetPunch.terminal_key, TimesheetPunch.direction)
            .join(TimesheetClockId, TimesheetClockId.clock_user_id == TimesheetPunch.clock_user_id)
            .where(
                TimesheetClockId.employee_id == employee_id,
                TimesheetPunch.punched_at >= since,
                TimesheetPunch.punched_at < until,
            )
            .order_by(TimesheetPunch.punched_at)
        )
        return [
            PunchRead(punched_at=moment, terminal_key=terminal, direction=direction)
            for moment, terminal, direction in rows
        ]


async def list_corrections(employee_id: uuid.UUID, work_date: date) -> list[CorrectionRead]:
    """Журнал дня работника: строки, покрывающие дату, по времени записи."""
    config = await hotel_config()
    async with session_scope() as session:
        rows = await session.scalars(
            select(TimesheetCorrection).where(
                TimesheetCorrection.employee_id == employee_id,
                TimesheetCorrection.date_from <= work_date,
                TimesheetCorrection.date_to >= work_date,
            )
        )
        return [_read(row, config) for row in ordered(rows)]


def _check(correction: CorrectionCreate, config: TenantConfig, today: date) -> None:
    rules = config.timesheet
    if correction.reason not in rules.correction_reasons:
        raise bad_correction("reason")
    if correction.reason == OTHER_REASON and correction.comment is None:
        raise bad_correction("comment")
    if correction.kind is CorrectionKind.ABSENCE:
        if correction.code not in absence_codes(rules.codes).values():
            raise bad_correction("code")
    elif correction.work_date > today:
        raise bad_correction("future")


async def _require_shift(
    session: AsyncSession, employee_id: uuid.UUID, day: date, config: TenantConfig
) -> None:
    """«Считать по графику» — только в день со сменой (после «Другой смены», если она есть)."""
    employee = await session.get(TimesheetEmployee, employee_id)
    assert employee is not None  # проверено вызывающим в той же транзакции
    plans = plan_days(
        (await load_assignments(session, [employee_id])).get(employee_id, []),
        [day],
        zone=config.tzinfo,
        holidays=frozenset(config.holidays),
        rules=config.timesheet,
        employed_from=employee.hired_on,
        employed_to=employee.dismissed_on,
    )
    effects = (await load_effects(session, [employee_id], day, day)).get(employee_id, {})
    plans, _ = corrected_plans(plans, effects, zone=config.tzinfo, rules=config.timesheet)
    if plans[day].shift is None:
        raise bad_correction("no_shift")


def _values(correction: CorrectionCreate, config: TenantConfig) -> dict[str, object]:
    match correction.kind:
        case CorrectionKind.TIME:
            assert correction.came is not None and correction.left is not None  # схема
            day = correction.work_date
            zone = config.tzinfo
            came = datetime.combine(day, correction.came, tzinfo=zone)
            left_day = day if correction.left > correction.came else day + timedelta(days=1)
            left = datetime.combine(left_day, correction.left, tzinfo=zone)
            return {
                "first_in": came.astimezone(UTC).isoformat(),
                "last_out": left.astimezone(UTC).isoformat(),
            }
        case CorrectionKind.ABSENCE:
            return {"code": correction.code}
        case CorrectionKind.OVERTIME:
            return {"minutes": correction.minutes}
        case CorrectionKind.SHIFT:
            assert correction.shift is not None  # схема
            return {"shift": correction.shift.model_dump(mode="json")}
        case CorrectionKind.AS_SCHEDULED | CorrectionKind.RESET:
            return {}


def _aad(row: TimesheetCorrection) -> str:
    return field_aad(row.tenant_id, TimesheetCorrection.__tablename__, row.id, _COMMENT)


def _read(row: TimesheetCorrection, config: TenantConfig) -> CorrectionRead:
    comment = (
        decrypt_field(row.comment_ciphertext, _aad(row))
        if row.comment_ciphertext is not None
        else None
    )
    return CorrectionRead(
        id=row.id,
        employee_id=row.employee_id,
        date_from=row.date_from,
        date_to=row.date_to,
        kind=row.kind,
        change=change_text(row, config.tzinfo),
        reason=row.reason,
        comment=comment,
        created_by_id=row.created_by_id,
        created_at=row.created_at,
    )
