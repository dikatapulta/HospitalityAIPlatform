"""Карточка запроса для черновика письма от модели (spec 0098 §7, ADR-030, п. 6; #1517).

Модуль отдаёт поля карточки и решает, можно ли назвать клиенту суммы: в письмо они попадают
только тогда, когда версию предложения можно отправить (`quote_flow.send_quote`), — иначе
черновик обошёл бы утверждение цены (031), «Проверено в PMS» у группы (009) и срок версии (033).
Что из карточки уйдёт модели, решает `ai/sales/draft.py`: имена, названия и контакты здесь
отдельными полями, и `private` — всё, чего в запросе к модели быть не должно.
"""

from __future__ import annotations

import enum
import uuid
from datetime import date

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    hotel_today,
    load_inquiry,
    require_open,
    sales_config,
)
from hospitality.modules.sales.calculation import agreement_rates, uses_agreement_rate
from hospitality.modules.sales.client_models import SalesAgreement, SalesClient, SalesContact
from hospitality.modules.sales.client_schemas import AgreementRead
from hospitality.modules.sales.mail_feed import require_live_feed
from hospitality.modules.sales.models import InquiryKind, SalesInquiry
from hospitality.modules.sales.quote_models import QuoteStatus, SalesQuote
from hospitality.modules.sales.quote_rules import approval_reasons
from hospitality.modules.sales.quote_schemas import QuoteRead
from hospitality.modules.sales.quotes import build_quote_read
from hospitality.modules.sales.schemas import InquiryRead, SalesActor
from hospitality.modules.sales.service import build_read
from hospitality.platform.config import TenantConfig
from hospitality.shared.db import session_scope


class DraftPrice(enum.StrEnum):
    """Можно ли назвать клиенту суммы последней версии предложения."""

    OPEN = "open"
    # Расчёта нет или у строки нет цены.
    MISSING = "missing"
    # Версию утверждает сотрудник с правом утверждать цену, и ещё не утвердил.
    UNAPPROVED = "unapproved"
    # Группе нужна отметка «Проверено в PMS» на нынешний расчёт.
    UNCHECKED = "unchecked"
    # Срок прошёл или клиент отказался: цену подтверждают новой версией.
    EXPIRED = "expired"


class DraftCard(BaseModel):
    inquiry: InquiryRead
    quote: QuoteRead | None
    price: DraftPrice
    # День отеля, когда предложение ушло клиенту.
    offer_sent_on: date | None
    # Действующий договор заказчика — у брони и условий на период (группе — если отель разрешил).
    agreement: AgreementRead | None
    client_name: str | None
    contact_name: str | None
    contact_language: str | None
    # Имена, названия и контакты сторон сделки: текст, где они встретились, модели не уходит.
    private: tuple[str, ...]


async def get_draft_card(actor: SalesActor, inquiry_id: uuid.UUID) -> DraftCard:
    """Карточка для черновика — тому, кто ведёт отдел запроса (`work`, иначе 006), у открытого
    запроса с живой лентой: на закрытый и обезличенный письма не пишут (002)."""
    config = await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id, edit=True)
        require_open(row)
        require_live_feed(row)
        read = await build_read(session, actor, row)
        latest = await session.scalar(
            select(SalesQuote)
            .where(SalesQuote.inquiry_id == row.id)
            .order_by(SalesQuote.version.desc())
            .limit(1)
        )
        quote = await build_quote_read(session, row, latest) if latest is not None else None
        client = await session.get(SalesClient, row.client_id) if row.client_id else None
        contact = await session.get(SalesContact, row.contact_id) if row.contact_id else None
        sent_at = quote.sent_at if quote is not None else None
        return DraftCard(
            inquiry=read,
            quote=quote,
            price=await _price(session, row, read, quote, config),
            offer_sent_on=sent_at.astimezone(config.tzinfo).date() if sent_at else None,
            agreement=await _agreement(session, row, config),
            client_name=client.name if client is not None else None,
            contact_name=contact.full_name if contact is not None else None,
            contact_language=contact.language if contact is not None else None,
            private=await _private(session, row),
        )


async def _price(
    session: AsyncSession,
    row: SalesInquiry,
    read: InquiryRead,
    quote: QuoteRead | None,
    config: TenantConfig,
) -> DraftPrice:
    """Те же условия, что у «Отправить клиенту»; отправленная и принятая их уже прошла."""
    if quote is None:
        return DraftPrice.MISSING
    status = quote.status
    if status is QuoteStatus.ACCEPTED:
        return DraftPrice.OPEN
    if status not in {
        QuoteStatus.DRAFT,
        QuoteStatus.PENDING,
        QuoteStatus.APPROVED,
        QuoteStatus.SENT,
    }:
        return DraftPrice.EXPIRED
    if not quote.complete:
        return DraftPrice.MISSING
    if quote.valid_until < hotel_today(config):
        return DraftPrice.EXPIRED
    if status is QuoteStatus.SENT:
        return DraftPrice.OPEN
    if status is QuoteStatus.PENDING:
        return DraftPrice.UNAPPROVED
    if status is QuoteStatus.DRAFT:
        rates = await agreement_rates(session, row, config.sales)
        if approval_reasons(row.kind, quote.lines, config.sales, rates):
            return DraftPrice.UNAPPROVED
    checked = read.availability_check is not None and not read.availability_stale
    if row.kind is InquiryKind.GROUP and not checked:
        return DraftPrice.UNCHECKED
    return DraftPrice.OPEN


async def _agreement(
    session: AsyncSession, row: SalesInquiry, config: TenantConfig
) -> AgreementRead | None:
    """Договор заказчика, действующий на день заезда (не назван — на сегодня)."""
    if row.client_id is None or not uses_agreement_rate(row.kind, config.sales):
        return None
    on_date = row.check_in or hotel_today(config)
    found = await session.scalar(
        select(SalesAgreement)
        .where(
            SalesAgreement.client_id == row.client_id,
            SalesAgreement.valid_from <= on_date,
            SalesAgreement.valid_to >= on_date,
        )
        .order_by(SalesAgreement.valid_from.desc())
        .limit(1)
    )
    return AgreementRead.model_validate(found) if found is not None else None


async def _private(session: AsyncSession, row: SalesInquiry) -> tuple[str, ...]:
    """Заказчик, плательщик и получатель услуг и все их контактные лица."""
    roles = {
        client_id
        for client_id in (row.client_id, row.payer_client_id, row.recipient_client_id)
        if client_id is not None
    }
    if not roles:
        return ()
    names = await session.scalars(select(SalesClient.name).where(SalesClient.id.in_(roles)))
    contacts = await session.scalars(select(SalesContact).where(SalesContact.client_id.in_(roles)))
    values = [*names]
    for contact in contacts:
        values += [contact.full_name, contact.phone, contact.email]
    return tuple(value for value in values if value)
