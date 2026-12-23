"""Онлайн-оплата заказа в номер ссылкой провайдера (spec 0112 §5, ADR-037).

Первый потребитель модуля `payments`: гость начинает платёж на свой заказ
(`start_online_payment`, confirm-guest), подписчик `payment.succeeded` ставит «Оплачено»
без руки сотрудника (`on_payment_succeeded`). Оплата у двери остаётся всегда: провайдер
не ответил — гость платит сотруднику (FOUNDATION §8, правило 2). Деньги, которые легли
не на тот заказ (оплачен у двери, отменён, вторая оплата), отметку не ставят: ERROR
ERR-PAYMENTS-006 — их возвращает сотрудник.
"""

from __future__ import annotations

import uuid
from typing import Final

from sqlalchemy import select

from hospitality.modules.payments import api as payments_api
from hospitality.modules.requests import api as requests_api
from hospitality.modules.room_service.models import RoomServiceOrder
from hospitality.modules.room_service.order_tracking import get_order_for_stay
from hospitality.modules.room_service.schemas import OrderStage
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_room_service_order

logger = get_logger(module=__name__)

ERR_ROOMSERVICE_NOT_PAYABLE_ONLINE: Final = "ERR-ROOMSERVICE-010"
_PAYABLE: Final = frozenset({OrderStage.SENT, OrderStage.COMING})
_PURPOSE: Final = payments_api.PaymentPurpose.ROOM_SERVICE_ORDER


async def start_online_payment(
    order_id: uuid.UUID, stay_id: uuid.UUID, *, description: str, return_url: str
) -> payments_api.PaymentLinkRead:
    """Ссылка на оплату заказа этого проживания на его итог (сумму считает сервер).

    Чужой заказ — 008; оплачен, отменён или доставлен — 409 ERR-ROOMSERVICE-010; онлайн-
    оплаты нет — 404 ERR-PAYMENTS-001; провайдер не ответил — 503 ERR-PAYMENTS-002.
    """
    order = await get_order_for_stay(order_id, stay_id)
    if order.stage not in _PAYABLE:
        raise AppError(
            code=ERR_ROOMSERVICE_NOT_PAYABLE_ONLINE,
            message="This order cannot be paid online: it is paid, cancelled or delivered",
            status_code=409,
        )
    link = await payments_api.start_payment(
        payments_api.PaymentStart(
            purpose=_PURPOSE,
            reference_id=order.id,
            amount_minor=order.total_minor,
            currency=order.currency,
            description=description,
            return_url=return_url,
        )
    )
    logger.info("room_service_online_payment_started", order_id=str(order.id), reused=link.reused)
    return link


async def on_payment_succeeded(event: payments_api.PaymentSucceeded) -> None:
    """Подписчик `payment.succeeded`: «Оплачено» заказа; повтор доставки безопасен (P-8)."""
    if event.purpose is not _PURPOSE:
        return
    async with session_scope() as session:
        order = await session.scalar(
            select(RoomServiceOrder).where(RoomServiceOrder.id == event.reference_id)
        )
    if order is None or not order.request_created:
        _not_applied(event, "order_missing")
        return
    if order.total_minor != event.amount_minor:
        _not_applied(event, "amount_differs_from_order_total")
        return
    # Отметку ставит оплата, записанная первой; любая другая — деньги взяты дважды. Порядок
    # создания ссылок не годится: гость может оплатить новую ссылку раньше старой.
    paid = sorted(
        (
            payment
            for payment in await payments_api.list_payments(_PURPOSE, order.id)
            if payment.status is payments_api.PaymentStatus.PAID
        ),
        key=lambda payment: (payment.paid_at or payment.created_at, payment.created_at),
    )
    if paid and paid[0].id != event.payment_id:
        _not_applied(event, "second_online_payment")
        return
    outcome = await requests_api.mark_request_paid_online(order.request_id)
    if outcome is requests_api.OnlinePaymentOutcome.NOT_APPLICABLE:
        _not_applied(event, "order_closed_or_paid_at_door")
        return
    if outcome is requests_api.OnlinePaymentOutcome.MARKED:
        record_room_service_order(order.catalog.value, "paid_online")
    logger.info("room_service_order_paid_online", order_id=str(order.id), outcome=outcome.value)


def _not_applied(event: payments_api.PaymentSucceeded, reason: str) -> None:
    """Деньги пришли, а отметки нет — алерт: возврат делает сотрудник (spec 0112 §5)."""
    logger.error(
        "room_service_online_payment_not_applied",
        error_code=payments_api.ERR_PAYMENTS_NOT_APPLIED,
        payment_id=str(event.payment_id),
        order_id=str(event.reference_id),
        reason=reason,
    )
