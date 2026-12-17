"""Коммерческое предложение (spec 0106 §2–§4): черновик, «Изменить», список версий, отметки шагов.

Правится только черновик (`save_quote_draft`); вне черновика версия не меняется никогда — «Изменить»
(`revise_quote`) создаёт следующую версию копией, прежняя «живая» становится `replaced`, принятая
остаётся в силе до принятия новой. Каждое действие с версиями берёт строку запроса `FOR UPDATE`:
две вкладки не создадут две версии с одним номером. Переходы статусов — `quote_flow.py`.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Collection, Sequence
from datetime import timedelta
from typing import Final

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    ERR_SALES_QUOTE_EXPIRED,
    ERR_SALES_QUOTE_NOT_DRAFT,
    acting,
    hotel_today,
    invalid_transition,
    load_inquiry,
    not_found,
    require_open,
    sales_config,
)
from hospitality.modules.sales.availability import refresh_availability
from hospitality.modules.sales.events import SalesMilestoneMarked, SalesQuoteStatusChanged
from hospitality.modules.sales.models import SalesInquiry, SalesMilestone
from hospitality.modules.sales.quote_models import (
    LIVE_STATUSES,
    QuoteStatus,
    SalesQuote,
    SalesQuoteLine,
)
from hospitality.modules.sales.quote_rules import (
    diff_quotes,
    is_complete,
    line_amounts,
    room_months,
    total_of,
)
from hospitality.modules.sales.quote_schemas import (
    EventLineInput,
    QuoteDraftInput,
    QuoteLineRead,
    QuoteRead,
    RoomLineInput,
)
from hospitality.modules.sales.schemas import SalesActor
from hospitality.modules.sales.steps import QUOTE_STEPS, STEPS_BY_KIND, MilestoneKey
from hospitality.platform.config import TenantConfig
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.events import publish
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_sales_quote_transition

logger = get_logger(module=__name__)

# Значения отметки «Цена утверждена» без руководителя (§4) — видны в карточке и обзоре отдела.
NO_APPROVAL_NEEDED: Final = "утверждения не требует"
APPROVED_BY_AUTHOR: Final = "утверждено автором"


def not_draft(message: str) -> AppError:
    return AppError(code=ERR_SALES_QUOTE_NOT_DRAFT, message=message, status_code=409)


def quote_expired(message: str) -> AppError:
    return AppError(code=ERR_SALES_QUOTE_EXPIRED, message=message, status_code=409)


async def lock_inquiry(
    session: AsyncSession, actor: SalesActor, inquiry_id: uuid.UUID
) -> SalesInquiry:
    """Запрос, который сотрудник правит, под `FOR UPDATE` — версии меняются по одной."""
    await session.scalar(
        select(SalesInquiry).where(SalesInquiry.id == inquiry_id).with_for_update()
    )
    row = await load_inquiry(session, actor, inquiry_id, edit=True)
    require_open(row)
    return row


async def lock_quote(
    session: AsyncSession, actor: SalesActor, quote_id: uuid.UUID
) -> tuple[SalesInquiry, SalesQuote]:
    """Версия и её запрос под блокировкой запроса; чужое и несуществующее — 001."""
    found = await session.get(SalesQuote, quote_id)
    if found is None:
        raise not_found("Quote")
    row = await lock_inquiry(session, actor, found.inquiry_id)
    await session.refresh(found)
    return row, found


async def quote_lines(session: AsyncSession, quote_id: uuid.UUID) -> list[QuoteLineRead]:
    return (await _lines_of(session, [quote_id]))[quote_id]


async def _lines_of(
    session: AsyncSession, quote_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, list[QuoteLineRead]]:
    rows = await session.scalars(
        select(SalesQuoteLine)
        .where(SalesQuoteLine.quote_id.in_(quote_ids))
        .order_by(SalesQuoteLine.quote_id, SalesQuoteLine.position)
    )
    by_quote: dict[uuid.UUID, list[QuoteLineRead]] = defaultdict(list)
    for line in rows:
        by_quote[line.quote_id].append(QuoteLineRead.model_validate(line))
    return by_quote


async def _versions(session: AsyncSession, inquiry_id: uuid.UUID) -> list[SalesQuote]:
    """Версии запроса, последняя первой."""
    rows = await session.scalars(
        select(SalesQuote)
        .where(SalesQuote.inquiry_id == inquiry_id)
        .order_by(SalesQuote.version.desc())
    )
    return list(rows)


# Поля `QuoteRead`, которых нет в строке версии: их собирает `to_read`.
_COMPUTED: Final = frozenset({"inquiry_number", "lines", "complete", "by_month", "changes"})


def _snapshot(row: SalesInquiry, quote: SalesQuote, lines: Sequence[QuoteLineRead]) -> QuoteRead:
    columns = {
        name: getattr(quote, name) for name in QuoteRead.model_fields if name not in _COMPUTED
    }
    return QuoteRead(
        inquiry_number=row.number,
        lines=list(lines),
        complete=is_complete(lines),
        by_month=room_months(lines, [line.amount for line in lines]),
        **columns,
    )


def to_read(
    row: SalesInquiry,
    quote: SalesQuote,
    lines: Sequence[QuoteLineRead],
    previous: tuple[SalesQuote, Sequence[QuoteLineRead]] | None = None,
) -> QuoteRead:
    """Версия для экрана; с `previous` — и «Что изменилось против версии {v−1}»."""
    read = _snapshot(row, quote, lines)
    if previous is None:
        return read
    old = _snapshot(row, *previous)
    return read.model_copy(update={"changes": diff_quotes(old, old.lines, read, read.lines)})


async def build_quote_read(
    session: AsyncSession, row: SalesInquiry, quote: SalesQuote
) -> QuoteRead:
    """Версия с «Что изменилось» против предыдущей."""
    await session.flush()
    previous = await session.scalar(
        select(SalesQuote).where(
            SalesQuote.inquiry_id == row.id, SalesQuote.version == quote.version - 1
        )
    )
    lines = await _lines_of(session, [quote.id] + ([previous.id] if previous else []))
    before = (previous, lines[previous.id]) if previous is not None else None
    return to_read(row, quote, lines[quote.id], before)


def _line_read(position: int, line: RoomLineInput | EventLineInput) -> QuoteLineRead:
    values = line.model_dump()
    if isinstance(line, RoomLineInput):
        values.update(event_kind=None, title=None, quantity=None)
    else:
        values.update(
            room_type=None,
            rooms=None,
            comp_rooms=None,
            check_in=None,
            check_out=None,
            included=None,
        )
    return QuoteLineRead(position=position, amount=None, **values)


async def write_lines(
    session: AsyncSession, quote: SalesQuote, lines: Sequence[QuoteLineRead]
) -> None:
    """Строки версии целиком, с суммами по §6; итог — в версию."""
    amounts = line_amounts(lines)
    await session.execute(delete(SalesQuoteLine).where(SalesQuoteLine.quote_id == quote.id))
    for line, amount in zip(lines, amounts, strict=True):
        values = line.model_dump(exclude={"amount"})
        session.add(SalesQuoteLine(quote_id=quote.id, amount=amount, **values))
    quote.total = total_of(amounts)
    await session.flush()


def transition(
    quote: SalesQuote, status: QuoteStatus, *, replaced_by: int | None = None
) -> SalesQuoteStatusChanged:
    """Сменить статус версии: событие для публикации и метрика."""
    previous = quote.status
    quote.status = status
    quote.replaced_by_version = replaced_by
    record_sales_quote_transition(status.value)
    logger.info(
        "sales.quote_status_changed",
        quote_id=str(quote.id),
        inquiry_id=str(quote.inquiry_id),
        version=quote.version,
        from_status=previous.value,
        to_status=status.value,
    )
    return SalesQuoteStatusChanged(
        quote_id=quote.id,
        inquiry_id=quote.inquiry_id,
        version=quote.version,
        from_status=previous,
        to_status=status,
    )


async def save_quote_draft(
    actor: SalesActor, inquiry_id: uuid.UUID, data: QuoteDraftInput
) -> QuoteRead:
    """Записать черновик версии: первой — создать, иначе заменить строки текущего черновика.
    Последняя версия вне черновика — 030: изменить её можно только новой версией."""
    config = await sales_config(actor)
    today = hotel_today(config)
    if data.valid_until is not None and data.valid_until < today:
        raise quote_expired("Quote validity date is in the past")
    async with session_scope() as session:
        row = await lock_inquiry(session, actor, inquiry_id)
        versions = await _versions(session, row.id)
        created = not versions
        if created:
            quote = _new_version(row, 1, config, actor)
            session.add(quote)
            await session.flush()
        elif versions[0].status is QuoteStatus.DRAFT:
            quote = versions[0]
        else:
            raise not_draft(f"Quote version {versions[0].version} is not a draft")
        for field in ("valid_until", "payment_terms", "cancellation_terms"):
            if field in data.model_fields_set and (field != "valid_until" or data.valid_until):
                setattr(quote, field, getattr(data, field))
        quote.prices_include_vat = config.sales.prices_include_vat
        quote.edited_by_user_id = actor.user_id
        await write_lines(
            session, quote, [_line_read(n, line) for n, line in enumerate(data.lines, start=1)]
        )
        await refresh_availability(session, row)
        if created:
            record_sales_quote_transition(QuoteStatus.DRAFT.value)
            await publish(
                session,
                SalesQuoteStatusChanged(
                    quote_id=quote.id,
                    inquiry_id=row.id,
                    version=1,
                    from_status=None,
                    to_status=QuoteStatus.DRAFT,
                ),
            )
        read = await build_quote_read(session, row, quote)
    logger.info(
        "sales.quote_draft_saved",
        quote_id=str(read.id),
        inquiry_id=str(inquiry_id),
        version=read.version,
        lines=len(read.lines),
        complete=read.complete,
        **acting(actor, row.department),
    )
    return read


def _new_version(
    row: SalesInquiry, version: int, config: TenantConfig, actor: SalesActor
) -> SalesQuote:
    rules = config.sales
    return SalesQuote(
        inquiry_id=row.id,
        version=version,
        status=QuoteStatus.DRAFT,
        valid_until=hotel_today(config) + timedelta(days=rules.quote_valid_days),
        payment_terms=rules.quote_terms.payment,
        cancellation_terms=rules.quote_terms.cancellation,
        prices_include_vat=rules.prices_include_vat,
        total=0,
        created_by_user_id=actor.user_id,
        edited_by_user_id=actor.user_id,
    )


async def revise_quote(actor: SalesActor, quote_id: uuid.UUID) -> QuoteRead:
    """«Изменить» и «Продлить»: следующая версия-черновик копией последней (§4). Прежняя
    «живая» — `replaced`, принятая остаётся в силе. Последняя уже черновик — она же (P-8)."""
    config = await sales_config(actor)
    async with session_scope() as session:
        row, quote = await lock_quote(session, actor, quote_id)
        versions = await _versions(session, row.id)
        if versions[0].id != quote.id:
            raise invalid_transition("Only the latest quote version can be revised")
        if quote.status is QuoteStatus.DRAFT:
            return await build_quote_read(session, row, quote)
        new = _new_version(row, quote.version + 1, config, actor)
        new.payment_terms, new.cancellation_terms = quote.payment_terms, quote.cancellation_terms
        events = [
            transition(old, QuoteStatus.REPLACED, replaced_by=new.version)
            for old in versions
            if old.status in LIVE_STATUSES
        ]
        await session.flush()  # «живая» освобождает место до вставки новой (uq_sales_quotes_live)
        session.add(new)
        await session.flush()
        events.append(
            SalesQuoteStatusChanged(
                quote_id=new.id,
                inquiry_id=row.id,
                version=new.version,
                from_status=None,
                to_status=QuoteStatus.DRAFT,
            )
        )
        record_sales_quote_transition(QuoteStatus.DRAFT.value)
        await write_lines(session, new, await quote_lines(session, quote.id))
        for event in events:
            await publish(session, event)
        await sync_marks(session, row)
        read = await build_quote_read(session, row, new)
    logger.info(
        "sales.quote_revised",
        quote_id=str(read.id),
        inquiry_id=str(row.id),
        version=read.version,
        **acting(actor, row.department),
    )
    return read


async def list_quotes(actor: SalesActor, inquiry_id: uuid.UUID) -> list[QuoteRead]:
    """Версии запроса, последняя первой, с «Что изменилось». Отдел запроса и «смотрит» видят
    суммы; другой отдел по связанному запросу — нет (карточка связи, spec 0108 §3): 001."""
    await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id)
        versions = await _versions(session, row.id)
        lines = await _lines_of(session, [quote.id for quote in versions])
        return [
            to_read(
                row,
                quote,
                lines[quote.id],
                (versions[n + 1], lines[versions[n + 1].id]) if n + 1 < len(versions) else None,
            )
            for n, quote in enumerate(versions)
        ]


async def sync_marks(session: AsyncSession, row: SalesInquiry) -> None:
    """Отметки «Цена утверждена», «Предложение отправлено», «Клиент принял предложение» —
    по текущей версии: «живой», а без неё — принятой (§4). Кто отметил — из версии."""
    versions = await _versions(session, row.id)
    live = next((q for q in versions if q.status in LIVE_STATUSES), None)
    accepted = next((q for q in versions if q.status is QuoteStatus.ACCEPTED), None)
    current = live or accepted
    wanted: dict[MilestoneKey, tuple[uuid.UUID | None, str | None]] = {}
    if current is not None:
        sent = current.status in (QuoteStatus.SENT, QuoteStatus.ACCEPTED)
        label = f"КП П-{row.number}/{current.version}"
        if current.approved_at is not None and current.status is not QuoteStatus.PENDING:
            note = APPROVED_BY_AUTHOR if current.approved_by_author else None
            wanted[MilestoneKey.PRICE_APPROVED] = (current.approved_by_user_id, note)
        elif sent and not current.needs_approval:
            wanted[MilestoneKey.PRICE_APPROVED] = (current.sent_by_user_id, NO_APPROVAL_NEEDED)
        if sent:
            wanted[MilestoneKey.OFFER_SENT] = (current.sent_by_user_id, label)
    if accepted is not None:
        label = f"КП П-{row.number}/{accepted.version}"
        wanted[MilestoneKey.OFFER_ACCEPTED] = (accepted.answered_by_user_id, label)
    marks = {
        mark.key: mark
        for mark in await session.scalars(
            select(SalesMilestone).where(SalesMilestone.inquiry_id == row.id)
        )
    }
    for key in QUOTE_STEPS & set(STEPS_BY_KIND[row.kind]):
        existing = marks.get(key.value)
        if key not in wanted:
            if existing is not None:
                await session.delete(existing)
            continue
        user_id, value = wanted[key]
        if existing is not None and existing.value == value:
            continue
        if existing is not None:
            await session.delete(existing)
            await session.flush()
        session.add(
            SalesMilestone(inquiry_id=row.id, key=key.value, value=value, marked_by_user_id=user_id)
        )
        await session.flush()
        await publish(session, SalesMilestoneMarked(inquiry_id=row.id, key=key.value))
    await session.flush()
