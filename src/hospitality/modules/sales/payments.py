"""Вехи оплаты запроса (spec 0098 §3): предоплата, остаток, возврат — сумма, срок, отметка.

Сама оплата живёт в 1С: здесь срок, по которому напомнят (#1514), и отметка «оплачено» — кто,
когда, по какому основанию; ставит её сотрудник с полномочием `confirm_payment` (spec 0108 §3:
сотрудник отдела и бухгалтер; поступления и распределение вместо отметки — spec 0107, Н-3).
Срок раньше сегодняшнего дня отеля не ставится (ERR-SALES-007): веха с прошедшим сроком сразу
была бы просрочена. Подтверждение ключом (`staff_confirm`) —
кабинет (#1513).
"""

from __future__ import annotations

import uuid

from sqlalchemy import select

from hospitality.modules.sales.access import (
    ERR_SALES_DUE_DATE_PAST,
    acting,
    hotel_today,
    invalid_transition,
    load_inquiry,
    not_found,
    require,
    require_open,
    sales_config,
)
from hospitality.modules.sales.models import InquiryStatus, PaymentKind, SalesPayment
from hospitality.modules.sales.schemas import PaymentCreate, PaymentRead, SalesActor
from hospitality.platform.sales_access import SalesPermission
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


async def add_payment(actor: SalesActor, inquiry_id: uuid.UUID, data: PaymentCreate) -> PaymentRead:
    """Добавить веху оплаты открытому запросу (возврат — и отказанному); срок — не раньше
    сегодня по поясу отеля."""
    config = await sales_config(actor)
    if data.due_date < hotel_today(config):
        raise AppError(
            code=ERR_SALES_DUE_DATE_PAST, message="Due date is in the past", status_code=422
        )
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id, edit=True)
        # Возврат бывает и после отказа: группа отменилась, предоплата уходит назад.
        if data.kind is not PaymentKind.REFUND or row.status is not InquiryStatus.LOST:
            require_open(row)
        payment = SalesPayment(
            inquiry_id=row.id,
            kind=data.kind,
            amount=data.amount,
            due_date=data.due_date,
            created_by_user_id=actor.user_id,
        )
        session.add(payment)
        await session.flush()
        read = PaymentRead.model_validate(payment)
    logger.info(
        "sales.payment_added",
        inquiry_id=str(inquiry_id),
        payment_id=str(read.id),
        kind=read.kind.value,
        **acting(actor, row.department),
    )
    return read


async def mark_payment_paid(actor: SalesActor, payment_id: uuid.UUID, *, basis: str) -> PaymentRead:
    """Отметить веху оплаченной: основание — номер платёжки или выписки. Повторная отметка —
    002: вторая отметка затёрла бы, кто и когда видел деньги первым."""
    await sales_config(actor)
    basis = basis.strip()
    if not basis or len(basis) > 255:
        raise AppError(
            code=VALIDATION_ERROR_CODE, message="Basis is 1..255 characters", status_code=422
        )
    async with session_scope() as session:
        payment = await session.get(SalesPayment, payment_id)
        if payment is None:
            raise not_found("Payment")
        row = await load_inquiry(session, actor, payment.inquiry_id)
        on_behalf_of = require(actor, SalesPermission.CONFIRM_PAYMENT, row.department)
        if payment.paid_at is not None:
            raise invalid_transition("Payment is already marked as paid")
        payment.paid_at = utc_now()
        payment.paid_by_user_id = actor.user_id
        payment.basis = basis
        await session.flush()
        read = PaymentRead.model_validate(payment)
    logger.info(
        "sales.payment_marked_paid",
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
        payments = await session.scalars(
            select(SalesPayment)
            .where(SalesPayment.inquiry_id == row.id)
            .order_by(SalesPayment.due_date, SalesPayment.created_at)
        )
        return [PaymentRead.model_validate(payment) for payment in payments]
