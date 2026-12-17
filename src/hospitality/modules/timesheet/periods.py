"""Месяц табеля: закрытие с подтверждением и повторное открытие с причиной (spec 0096 §6).

Закрыть можно кончившийся месяц (по поясу отеля), в котором нет дней, ждущих решения.
Подтверждение — канон `platform/staff_confirm.py`: `begin_close` проверяет месяц и открывает
окно подтверждения (предмет — отель и месяц, как у архива записок), `complete_close` принимает
ключ устройства или пароль, пересчитывает месяц последний раз отдельной транзакцией и под
замком дней проверяет снова: не закрыт ли уже (ERR-TIMESHEET-002), нет ли ждущих дней
(ERR-TIMESHEET-004). Строка журнала месяца хранит доказательство шифртекстом. Закрытый месяц
пересчёт не трогает (`days.recalculate_in_session`), исправить его день нельзя.

`reopen_month` — строка `open` с причиной шифртекстом и пересчёт месяца той же транзакцией:
отметки, пришедшие, пока месяц был закрыт, входят в дни. Права (`keeper`) проверяет кабинет.
В логах — месяц, id и счётчики, без причины.
"""

from __future__ import annotations

import calendar
import uuid
from datetime import date
from typing import TYPE_CHECKING, Final

from sqlalchemy import func, select

from hospitality.modules.timesheet.days import (
    hotel_config,
    lock_days,
    recalculate_in_session,
    today_local,
)
from hospitality.modules.timesheet.errors import bad_correction, days_pending, month_closed
from hospitality.modules.timesheet.journal import closed_months, latest_periods, month_of
from hospitality.modules.timesheet.models import TimesheetDay
from hospitality.modules.timesheet.month_models import PeriodStatus, TimesheetPeriod
from hospitality.modules.timesheet.month_schemas import (
    MonthState,
    PasskeyAnswer,
    PasswordAnswer,
    PeriodEntry,
)
from hospitality.platform.field_encryption import decrypt_field, encrypt_field, field_aad
from hospitality.platform.staff_confirm import (
    ConfirmationProof,
    ConfirmationRequest,
    ConfirmationSubject,
    begin_confirmation,
    confirm_with_passkey,
    confirm_with_password,
    content_sha256,
)
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

ACTION_CLOSE: Final = "timesheet_close"


def month_last(month: date) -> date:
    first = month_of(month)
    return first.replace(day=calendar.monthrange(first.year, first.month)[1])


def close_subject(tenant_id: uuid.UUID, month: date) -> ConfirmationSubject:
    """Что подтверждает закрытие: отель и месяц. Своей записи до закрытия нет — её место
    занимает отель (как у архива записок)."""
    return ConfirmationSubject(
        tenant_id=tenant_id,
        record_id=tenant_id,
        action=ACTION_CLOSE,
        content_sha256=content_sha256(month_of(month).isoformat()),
    )


async def month_state(month: date) -> MonthState:
    first, last = month_of(month), month_last(month)
    today = await today_local()
    async with session_scope() as session:
        period = (await latest_periods(session, first, first)).get(first)
        pending = await _pending(session, first, last)
    return MonthState(
        month=first,
        closed=period is not None and period.status is PeriodStatus.CLOSED,
        ended=last < today,
        pending_days=pending,
        changed_at=period.created_at if period is not None else None,
        changed_by_id=period.actor_user_id if period is not None else None,
    )


async def month_journal(month: date) -> list[PeriodEntry]:
    """Журнал месяца по времени: кто и когда закрывал и открывал заново, с какой причиной."""
    first = month_of(month)
    async with session_scope() as session:
        rows = await session.scalars(
            select(TimesheetPeriod)
            .where(TimesheetPeriod.month == first)
            .order_by(TimesheetPeriod.created_at, TimesheetPeriod.id)
        )
        return [
            PeriodEntry(
                status=row.status,
                actor_user_id=row.actor_user_id,
                at=row.created_at,
                reason=(
                    decrypt_field(row.reason_ciphertext, _aad(row, "reason_ciphertext"))
                    if row.reason_ciphertext is not None
                    else None
                ),
            )
            for row in rows
        ]


async def begin_close(staff: StaffContext, month: date) -> ConfirmationRequest:
    """Окно подтверждения закрытия; месяц не кончился — ERR-TIMESHEET-003 (`not_ended`),
    уже закрыт — 002, есть ждущие дни — 004."""
    state = await month_state(month)
    if not state.ended:
        raise bad_correction("not_ended")
    if state.closed:
        raise month_closed()
    if state.pending_days:
        raise days_pending(state.pending_days)
    return await begin_confirmation(staff, close_subject(staff.tenant_id, state.month))


async def complete_close(
    staff: StaffContext, month: date, answer: PasskeyAnswer | PasswordAnswer
) -> MonthState:
    """Принять подтверждение и закрыть месяц. Отказ подтверждения — ERR-AUTH-017
    (бюджет пароля — ERR-AUTH-006); месяц за это время закрыли или появились ждущие дни —
    002 или 004, подтверждение при этом израсходовано."""
    first, last = month_of(month), month_last(month)
    config = await hotel_config()
    if last >= await today_local(config):
        raise bad_correction("not_ended")
    proof = await _confirm(staff, close_subject(staff.tenant_id, first), answer)
    # Последний пересчёт — своей транзакцией: отказ ниже его не откатывает, и экран
    # «Требует внимания» покажет те самые ждущие дни.
    async with session_scope() as session:
        await recalculate_in_session(session, None, first, last, config=config)
    async with session_scope() as session:
        await lock_days(session)
        if await closed_months(session, first, last):
            raise month_closed()
        pending = await _pending(session, first, last)
        if pending:
            raise days_pending(pending)
        row = TimesheetPeriod(
            id=uuid.uuid4(),
            tenant_id=current_tenant_id(),
            month=first,
            status=PeriodStatus.CLOSED,
            actor_user_id=staff.user_id,
            created_at=utc_now(),
        )
        row.proof_ciphertext = encrypt_field(proof.model_dump_json(), _aad(row, "proof_ciphertext"))
        session.add(row)
    logger.info(
        "timesheet.month_closed",
        month=first.isoformat(),
        method=proof.method.value,
        actor_user_id=str(staff.user_id),
    )
    return await month_state(first)


async def reopen_month(month: date, reason: str, *, actor_user_id: uuid.UUID) -> MonthState:
    """«Открыть месяц заново» с причиной; месяц не закрыт — ERR-TIMESHEET-003 (`not_closed`)."""
    first, last = month_of(month), month_last(month)
    config = await hotel_config()
    today = await today_local(config)
    async with session_scope() as session:
        await lock_days(session)
        if not await closed_months(session, first, last):
            raise bad_correction("not_closed")
        row = TimesheetPeriod(
            id=uuid.uuid4(),
            tenant_id=current_tenant_id(),
            month=first,
            status=PeriodStatus.OPEN,
            actor_user_id=actor_user_id,
            created_at=utc_now(),
        )
        row.reason_ciphertext = encrypt_field(reason, _aad(row, "reason_ciphertext"))
        session.add(row)
        await session.flush()
        changed = await recalculate_in_session(
            session, None, first, min(last, today), config=config
        )
    logger.info(
        "timesheet.month_reopened",
        month=first.isoformat(),
        changed=changed,
        actor_user_id=str(actor_user_id),
    )
    return await month_state(first)


async def _pending(session: AsyncSession, first: date, last: date) -> int:
    count = await session.scalar(
        select(func.count())
        .select_from(TimesheetDay)
        .where(TimesheetDay.work_date.between(first, last), TimesheetDay.needs_decision)
    )
    return int(count or 0)


async def _confirm(
    staff: StaffContext, subject: ConfirmationSubject, answer: PasskeyAnswer | PasswordAnswer
) -> ConfirmationProof:
    if isinstance(answer, PasskeyAnswer):
        return await confirm_with_passkey(
            staff, subject, challenge_id=answer.challenge_id, credential_json=answer.credential_json
        )
    return await confirm_with_password(
        staff,
        subject,
        challenge_id=answer.challenge_id,
        password=answer.password,
        client_ip=answer.client_ip,
        device_token=answer.device_token,
    )


def _aad(row: TimesheetPeriod, column: str) -> str:
    return field_aad(row.tenant_id, TimesheetPeriod.__tablename__, row.id, column)
