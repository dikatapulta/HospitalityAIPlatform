"""Отметка «Проверено в PMS» (spec 0098 §5): человек подтверждает наличие на нынешний расчёт.

Отчёт PMS по категориям ещё не подключён, поэтому наличие подтверждает сотрудник отдела: кто,
когда и на какой расчёт. Расчёт — отпечаток строк номеров «живой» версии предложения (тип,
номеров, даты; тариф наличия не меняет; spec 0106 §2), а пока строк нет — шапки запроса (даты и
число номеров). Изменились даты или номера — отметка снята (`cleared_at`), и карточка просит
проверить заново. Версию предложения группе без действующей отметки не отправить
(ERR-SALES-009, `quote_flow.send_quote`). Модель о наличии не говорит.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    invalid_transition,
    load_inquiry,
    lock_row,
    require_open,
    sales_config,
)
from hospitality.modules.sales.models import SalesAvailabilityCheck, SalesInquiry
from hospitality.modules.sales.quote_models import (
    LIVE_STATUSES,
    QuoteLineKind,
    SalesQuote,
    SalesQuoteLine,
)
from hospitality.modules.sales.schemas import InquiryRead, SalesActor
from hospitality.modules.sales.service import build_read
from hospitality.platform.sales_access import SalesDepartment, SalesPermission
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


def fingerprint(row: SalesInquiry, lines: Sequence[SalesQuoteLine]) -> str | None:
    """Отпечаток расчёта для наличия по строкам номеров; нечего проверять (ни строк, ни дат с
    номерами) — None."""
    if lines:
        parts = sorted(
            f"{(line.room_type or '').strip().casefold()}|{line.rooms}|{line.check_in}"
            f"|{line.check_out}"
            for line in lines
        )
    elif row.check_in is not None and row.check_out is not None and row.rooms_count is not None:
        parts = [f"*|{row.rooms_count}|{row.check_in}|{row.check_out}"]
    else:
        return None
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()


async def live_room_lines(session: AsyncSession, inquiry_id: uuid.UUID) -> list[SalesQuoteLine]:
    """Строки номеров «живой» версии (она одна на запрос — `uq_sales_quotes_live`)."""
    lines = await session.scalars(
        select(SalesQuoteLine)
        .join(SalesQuote, SalesQuote.id == SalesQuoteLine.quote_id)
        .where(
            SalesQuote.inquiry_id == inquiry_id,
            SalesQuote.status.in_(LIVE_STATUSES),
            SalesQuoteLine.kind == QuoteLineKind.ROOM,
        )
        .order_by(SalesQuoteLine.position)
    )
    return list(lines)


async def _current_fingerprint(session: AsyncSession, row: SalesInquiry) -> str | None:
    return fingerprint(row, await live_room_lines(session, row.id))


async def _check(session: AsyncSession, inquiry_id: uuid.UUID) -> SalesAvailabilityCheck | None:
    return await session.scalar(
        select(SalesAvailabilityCheck).where(SalesAvailabilityCheck.inquiry_id == inquiry_id)
    )


async def refresh_availability(session: AsyncSession, row: SalesInquiry) -> None:
    """После правки дат и номеров запроса или строк черновика версии: расчёт другой — отметка
    снята."""
    check = await _check(session, row.id)
    if check is None or check.cleared_at is not None:
        return
    if await _current_fingerprint(session, row) != check.fingerprint:
        check.cleared_at = utc_now()
        logger.info("sales.availability_check_cleared", inquiry_id=str(row.id))


async def availability_current(session: AsyncSession, row: SalesInquiry) -> bool:
    """Действующая отметка на нынешний расчёт (отпечаток сверяется заново, а не только флаг)."""
    check = await _check(session, row.id)
    if check is None or check.cleared_at is not None:
        return False
    return check.fingerprint == await _current_fingerprint(session, row)


async def mark_availability_checked(actor: SalesActor, inquiry_id: uuid.UUID) -> InquiryRead:
    """«Проверено в PMS» на нынешний расчёт открытого запроса отдела номеров. Повтор на тот же
    расчёт — без изменений (P-8); нечего проверять — 002."""
    await sales_config(actor)
    async with session_scope() as session:
        await lock_row(session, SalesInquiry.id, inquiry_id)
        row = await load_inquiry(session, actor, inquiry_id, edit=True)
        require_open(row)
        if row.department is not SalesDepartment.ROOMS:
            raise invalid_transition("Room availability is checked for room inquiries")
        current = await _current_fingerprint(session, row)
        if current is None:
            raise invalid_transition("Nothing to check: no dates and rooms yet")
        check = await _check(session, row.id)
        if check is not None and check.cleared_at is None and check.fingerprint == current:
            return await build_read(session, actor, row)
        if check is None:
            check = SalesAvailabilityCheck(inquiry_id=row.id)
            session.add(check)
        check.fingerprint = current
        check.checked_at = utc_now()
        check.checked_by_user_id = actor.user_id
        check.cleared_at = None
        await session.flush()
        read = await build_read(session, actor, row)
    logger.info(
        "sales.availability_checked",
        inquiry_id=str(inquiry_id),
        actor_user_id=str(actor.user_id),
        on_behalf_of_user_id=_str(actor.on_behalf_of(SalesPermission.WORK, row.department)),
    )
    return read


def _str(value: uuid.UUID | None) -> str | None:
    return None if value is None else str(value)
