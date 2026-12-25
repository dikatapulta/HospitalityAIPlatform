"""Карточка запроса для черновика письма от модели (spec 0098 §7, ADR-030, п. 6; #1517).

Модуль отдаёт поля карточки и решает, можно ли назвать клиенту суммы: в письмо они попадают
только тогда, когда версию предложения можно отправить (`quote_flow.send_quote`), — иначе
черновик обошёл бы утверждение цены (031), «Проверено в PMS» у группы (009) и срок версии (033).
Что из карточки уйдёт модели, решает `ai/sales/draft.py`: имена, названия и контакты здесь
отдельными полями, и `known` — всё, чего в запросе к модели быть не должно.

`get_client_letter` — последнее письмо клиента для «Ответа на письмо» (spec 0100 §10): текст
отдаётся как есть, обезличивает его `ai/sales/letter.py`. Без этого варианта письмо не
расшифровывается вовсе.
"""

from __future__ import annotations

import enum
import uuid
from datetime import date

from pydantic import BaseModel, Field
from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    hotel_today,
    load_inquiry,
    not_found,
    require_open,
    sales_config,
)
from hospitality.modules.sales.calculation import agreement_rates, uses_agreement_rate
from hospitality.modules.sales.client_models import (
    ClientKind,
    SalesAgreement,
    SalesClient,
    SalesContact,
)
from hospitality.modules.sales.client_schemas import AgreementRead
from hospitality.modules.sales.mail_feed import (
    BODY_COLUMN,
    SUBJECT_COLUMN,
    require_live_feed,
    unseal,
)
from hospitality.modules.sales.mail_models import MessageDirection, SalesMessage
from hospitality.modules.sales.models import InquiryKind, SalesInquiry
from hospitality.modules.sales.quote_models import QuoteStatus, SalesQuote
from hospitality.modules.sales.quote_rules import approval_reasons
from hospitality.modules.sales.quote_schemas import QuoteRead
from hospitality.modules.sales.quotes import build_quote_read
from hospitality.modules.sales.schemas import InquiryRead, SalesActor
from hospitality.modules.sales.service import build_read
from hospitality.platform.config import TenantConfig
from hospitality.shared.db import session_scope
from hospitality.shared.ports.text_anonymizer import KnownValues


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
    # Имена, названия и контакты сторон сделки: модели не уходят ни в карточке, ни в письме.
    known: KnownValues

    @property
    def private(self) -> tuple[str, ...]:
        """Всё известное одним списком: текст карточки, где оно встретилось, модели не уходит."""
        known = self.known
        return (*known.people, *known.organizations, *known.emails, *known.phones)


class ClientLetter(BaseModel):
    """Последнее письмо клиента в ленте запроса — открытым текстом, для обезличивателя."""

    subject: str = Field(repr=False)
    text: str = Field(repr=False)
    # Отправитель и все получатели.
    addresses: tuple[str, ...] = Field(repr=False)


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
            known=await _known(session, row),
        )


async def has_client_letter(actor: SalesActor, inquiry_id: uuid.UUID) -> bool:
    """Есть ли на что ответить: в ленте запроса лежит письмо клиента с текстом."""
    await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id, edit=True)
        return (
            await session.scalar(_last_letter(row).with_only_columns(SalesMessage.id)) is not None
        )


async def get_client_letter(actor: SalesActor, inquiry_id: uuid.UUID) -> ClientLetter:
    """Последнее письмо клиента — тому, кто ведёт отдел (`work`, иначе 006), у открытого запроса
    с живой лентой (002). Письма нет — его перенесли или обезличили — 001."""
    await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id, edit=True)
        require_open(row)
        require_live_feed(row)
        message = await session.scalar(_last_letter(row))
        text = unseal(message.body_ciphertext, message.id, BODY_COLUMN) if message else None
        if message is None or not text or not text.strip():
            raise not_found("Client letter")
        sender = (message.from_address,) if message.from_address else ()
        return ClientLetter(
            subject=unseal(message.subject_ciphertext, message.id, SUBJECT_COLUMN) or "",
            text=text,
            addresses=(*sender, *message.to_addresses, *message.cc_addresses),
        )


def _last_letter(row: SalesInquiry) -> Select[SalesMessage]:
    return (
        select(SalesMessage)
        .where(
            SalesMessage.inquiry_id == row.id,
            SalesMessage.direction == MessageDirection.IN,
            SalesMessage.body_ciphertext.is_not(None),
            SalesMessage.anonymized_at.is_(None),
        )
        .order_by(SalesMessage.occurred_at.desc(), SalesMessage.created_at.desc())
        .limit(1)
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


async def _known(session: AsyncSession, row: SalesInquiry) -> KnownValues:
    """Заказчик, плательщик и получатель услуг и все их контактные лица."""
    roles = {
        client_id
        for client_id in (row.client_id, row.payer_client_id, row.recipient_client_id)
        if client_id is not None
    }
    if not roles:
        return KnownValues()
    clients = list(await session.scalars(select(SalesClient).where(SalesClient.id.in_(roles))))
    contacts = list(
        await session.scalars(select(SalesContact).where(SalesContact.client_id.in_(roles)))
    )
    # Частный заказчик — человек: его имя ищут словами в любом порядке, а не названием целиком.
    private = [client.name for client in clients if client.kind is ClientKind.PRIVATE]
    return KnownValues(
        people=(*private, *(contact.full_name for contact in contacts)),
        organizations=tuple(c.name for c in clients if c.kind is not ClientKind.PRIVATE),
        emails=tuple(contact.email for contact in contacts if contact.email),
        phones=tuple(contact.phone for contact in contacts if contact.phone),
    )
