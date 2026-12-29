"""Вехи оплаты запроса (spec 0107 §3–§4): предоплата, остаток, возврат — сумма и срок.

Веха — сколько клиент должен и к какому сроку; отметки «оплачено» нет: сколько оплачено, считают
подтверждённые распределения поступлений (`money.py`, `allocations.py`). Веху к получению ставит
и правит менеджер (`work`); она помнит версию предложения, принятую на этот момент, — принята
новая, и строка денег показывает разницу (§3). Срок раньше сегодняшнего дня отеля не ставится
(ERR-SALES-007): веха сразу была бы просрочена.

**Возврат** — сколько и к какому сроку вернуть — создаёт сотрудник с `confirm_payment` окном
подтверждения (`platform/staff_confirm`), и только когда деньги по запросу получены (044).
Депозит банкета — через записку (spec 0095), веха хранит её номер.

**«Продолжить без полной оплаты»** — `approve_price`, причина обязательна: шаги, которым нужна
оплата, открываются без полной суммы (§4).
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import TYPE_CHECKING, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    ERR_SALES_DUE_DATE_PAST,
    ERR_SALES_REFUND_WITHOUT_MONEY,
    acting,
    hotel_today,
    invalid_transition,
    load_inquiry,
    money_conflict,
    not_found,
    require,
    require_open,
    sales_config,
)
from hospitality.modules.sales.allocations import confirm_answer
from hospitality.modules.sales.models import InquiryStatus, PaymentKind, SalesInquiry, SalesPayment
from hospitality.modules.sales.money import money_of, payment_reads, sync_money_steps
from hospitality.modules.sales.money_schemas import (
    PasskeyAnswer,
    PasswordAnswer,
    PaymentCreate,
    PaymentRead,
    PaymentUpdate,
    PaymentWaiver,
    RefundCreate,
)
from hospitality.modules.sales.payment_links import revoke_links_of
from hospitality.modules.sales.quote_models import QuoteStatus, SalesQuote
from hospitality.modules.sales.schemas import SalesActor
from hospitality.modules.sales.substitution import load_sales_actor
from hospitality.platform.config import TenantConfig
from hospitality.platform.sales_access import SalesPermission
from hospitality.platform.staff_confirm import (
    ConfirmationRequest,
    ConfirmationSubject,
    begin_confirmation,
    content_sha256,
)
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

if TYPE_CHECKING:
    from datetime import date

    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

ACTION_REFUND: Final = "sales_refund_create"


def _check_due(config: TenantConfig, due_date: date) -> None:
    if due_date < hotel_today(config):
        raise AppError(
            code=ERR_SALES_DUE_DATE_PAST, message="Due date is in the past", status_code=422
        )


async def _read(session: AsyncSession, payment: SalesPayment) -> PaymentRead:
    return next(p for p in await payment_reads(session, [payment.inquiry_id]) if p.id == payment.id)


async def accepted_quote(session: AsyncSession, inquiry_id: uuid.UUID) -> uuid.UUID | None:
    return await session.scalar(
        select(SalesQuote.id).where(
            SalesQuote.inquiry_id == inquiry_id, SalesQuote.status == QuoteStatus.ACCEPTED
        )
    )


async def add_payment(actor: SalesActor, inquiry_id: uuid.UUID, data: PaymentCreate) -> PaymentRead:
    """Веха к получению открытому запросу; срок — не раньше сегодня по поясу отеля."""
    config = await sales_config(actor)
    _check_due(config, data.due_date)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id, edit=True)
        require_open(row)
        payment = SalesPayment(
            inquiry_id=row.id,
            kind=data.kind,
            amount=data.amount,
            due_date=data.due_date,
            invoice_number=data.invoice_number,
            quote_id=await accepted_quote(session, row.id),
            created_by_user_id=actor.user_id,
        )
        session.add(payment)
        await session.flush()
        read = await _read(session, payment)
    logger.info(
        "sales.payment_added",
        inquiry_id=str(inquiry_id),
        payment_id=str(read.id),
        kind=read.kind.value,
        **acting(actor, row.department),
    )
    return read


async def _payment_for_edit(
    session: AsyncSession, actor: SalesActor, payment_id: uuid.UUID
) -> tuple[SalesPayment, SalesInquiry]:
    payment = await session.get(
        SalesPayment, payment_id, with_for_update=True, populate_existing=True
    )
    if payment is None:
        raise not_found("Payment")
    row = await load_inquiry(session, actor, payment.inquiry_id)
    return payment, row


async def update_payment(
    actor: SalesActor, payment_id: uuid.UUID, data: PaymentUpdate
) -> PaymentRead:
    """Поправить веху к получению: сумма, срок, номер счёта 1С. Подтверждённое не трогается:
    сумма меньше подтверждённого — излишек становится переплатой (§3). Сумма или срок
    изменились — ссылка на оплату вехи отзывается. Возврат так не правится — новой вехой
    возврата (002)."""
    config = await sales_config(actor)
    if data.due_date is not None:
        _check_due(config, data.due_date)
    async with session_scope() as session:
        payment, row = await _payment_for_edit(session, actor, payment_id)
        require(actor, SalesPermission.WORK, row.department)
        require_open(row)
        if payment.kind is PaymentKind.REFUND:
            raise invalid_transition("Refund is changed by a new refund")
        changes = data.model_dump(exclude_unset=True)
        before = (payment.amount, payment.due_date)
        for field, value in changes.items():
            setattr(payment, field, value)
        payment.quote_id = await accepted_quote(session, row.id)
        await session.flush()
        # Сумма до подтверждённого закрывает веху — шаг денег ставится сразу, а не при
        # следующем подтверждении.
        await sync_money_steps(session, actor, row)
        read = await _read(session, payment)
    if (read.amount, read.due_date) != before:
        await revoke_links_of(actor, [payment_id], reason="payment_updated")
    logger.info(
        "sales.payment_updated",
        payment_id=str(payment_id),
        fields=sorted(changes),
        actor_user_id=str(actor.user_id),
    )
    return read


def refund_subject(inquiry_id: uuid.UUID, data: RefundCreate) -> ConfirmationSubject:
    return ConfirmationSubject(
        tenant_id=current_tenant_id(),
        record_id=inquiry_id,
        action=ACTION_REFUND,
        content_sha256=content_sha256(
            str(data.amount), data.due_date.isoformat(), data.memo_number or ""
        ),
    )


async def refundable(
    session: AsyncSession,
    actor: SalesActor,
    inquiry_id: uuid.UUID,
    amount: Decimal | None,
    *,
    closed_too: bool = False,
) -> tuple[SalesInquiry, uuid.UUID | None]:
    """Запрос, по которому сотрудник вправе создать возврат: `confirm_payment`, запрос открыт
    или в «Отказе» (`closed_too` — в любом статусе: оплата по ссылке пришла после закрытия), и
    полученного (за вычетом уже назначенных возвратов) хватает — иначе 044. Без суммы (повтор
    возврата, который уже назначен) — только право и статус."""
    row = await load_inquiry(session, actor, inquiry_id)
    on_behalf_of = require(actor, SalesPermission.CONFIRM_PAYMENT, row.department)
    if row.status is not InquiryStatus.LOST and not closed_too:
        require_open(row)
    if amount is None:
        return row, on_behalf_of
    money = await money_of(session, actor, row)
    pending = sum(
        (
            max(p.amount - p.allocated, Decimal(0))
            for p in money.payments
            if p.kind is PaymentKind.REFUND
        ),
        Decimal(0),
    )
    if amount > money.received - pending:
        raise money_conflict(ERR_SALES_REFUND_WITHOUT_MONEY, "Refund exceeds money received")
    return row, on_behalf_of


async def begin_add_refund(
    staff: StaffContext, inquiry_id: uuid.UUID, data: RefundCreate
) -> ConfirmationRequest:
    """Окно подтверждения возврата: сумма, срок и номер записки."""
    actor = await load_sales_actor(staff)
    config = await sales_config(actor)
    _check_due(config, data.due_date)
    async with session_scope() as session:
        await refundable(session, actor, inquiry_id, data.amount)
    return await begin_confirmation(staff, refund_subject(inquiry_id, data))


async def add_refund(
    staff: StaffContext,
    inquiry_id: uuid.UUID,
    data: RefundCreate,
    answer: PasskeyAnswer | PasswordAnswer,
) -> PaymentRead:
    """Принять подтверждение и записать веху возврата; деньги за это время ушли — 044."""
    actor = await load_sales_actor(staff)
    config = await sales_config(actor)
    _check_due(config, data.due_date)
    async with session_scope() as session:
        await refundable(session, actor, inquiry_id, data.amount)
    proof = await confirm_answer(staff, refund_subject(inquiry_id, data), answer)
    async with session_scope() as session:
        locked = await session.get(
            SalesInquiry, inquiry_id, with_for_update=True, populate_existing=True
        )
        if locked is None:
            raise not_found()
        row, on_behalf_of = await refundable(session, actor, inquiry_id, data.amount)
        payment = SalesPayment(
            inquiry_id=row.id,
            kind=PaymentKind.REFUND,
            amount=data.amount,
            due_date=data.due_date,
            memo_number=data.memo_number,
            quote_id=await accepted_quote(session, row.id),
            on_behalf_of_user_id=on_behalf_of,
            proof=proof.model_dump(mode="json"),
            created_by_user_id=actor.user_id,
        )
        session.add(payment)
        await session.flush()
        read = await _read(session, payment)
    logger.info(
        "sales.refund_added",
        inquiry_id=str(inquiry_id),
        payment_id=str(read.id),
        method=proof.method.value,
        actor_user_id=str(actor.user_id),
        on_behalf_of_user_id=str(on_behalf_of) if on_behalf_of else None,
    )
    return read


async def continue_without_full_payment(
    actor: SalesActor, payment_id: uuid.UUID, data: PaymentWaiver
) -> PaymentRead:
    """«Продолжить без полной оплаты» по вехе к получению (`approve_price`, причина): шаги,
    которым нужна эта оплата, открываются. Веха уже закрыта или решение есть — 002."""
    await sales_config(actor)
    async with session_scope() as session:
        payment, row = await _payment_for_edit(session, actor, payment_id)
        on_behalf_of = require(actor, SalesPermission.APPROVE_PRICE, row.department)
        require_open(row)
        if payment.kind is PaymentKind.REFUND:
            raise invalid_transition("Refund has nothing to continue without")
        current = await _read(session, payment)
        if current.closed:
            raise invalid_transition("Payment is already closed")
        payment.waived_at = utc_now()
        payment.waived_by_user_id = actor.user_id
        payment.waive_reason = data.reason
        payment.on_behalf_of_user_id = on_behalf_of
        await session.flush()
        await sync_money_steps(session, actor, row)
        read = await _read(session, payment)
    logger.info(
        "sales.payment_waived",
        payment_id=str(payment_id),
        inquiry_id=str(read.inquiry_id),
        actor_user_id=str(actor.user_id),
        on_behalf_of_user_id=str(on_behalf_of) if on_behalf_of else None,
    )
    return read


async def list_payments(actor: SalesActor, inquiry_id: uuid.UUID) -> list[PaymentRead]:
    await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id)
        return await payment_reads(session, [row.id])
