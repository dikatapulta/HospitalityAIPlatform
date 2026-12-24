"""Возврат денег гостю (spec 0112 §4, ADR-037 п. 2, 5) — действие сотрудника (confirm-staff).

Функция требует личность сотрудника: возврат без человека невозможен по построению (P-9,
NG-4). Журнал — только вставка: `refund_requested` до провайдера, затем `refunded` или
`refund_failed`; повтор с тем же `refund_id` возвращает записанный итог и провайдера второй
раз не зовёт. Кнопка в кабинете — вместе с настоящим адаптером (ADR-037, «Последствия»).
"""

from __future__ import annotations

import uuid
from typing import NoReturn

from sqlalchemy import select

from hospitality.modules.payments.models import (
    Payment,
    PaymentEvent,
    PaymentEventKind,
    PaymentEventSource,
)
from hospitality.modules.payments.schemas import PaymentStatus, RefundRead
from hospitality.modules.payments.service import (
    ERR_PAYMENTS_NOT_FOUND,
    ERR_PAYMENTS_PROVIDER_UNAVAILABLE,
    ERR_PAYMENTS_REFUND_REJECTED,
    payment_port,
    payment_read,
    record_event,
)
from hospitality.platform.staff_actions import StaffActor
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.payments import (
    PaymentNotFoundError,
    PaymentProviderUnavailableError,
    PaymentRejectedError,
    RefundCreate,
)

logger = get_logger(module=__name__)


async def refund_payment(
    payment_id: uuid.UUID, *, amount_minor: int, refund_id: uuid.UUID, acting_user: StaffActor
) -> RefundRead:
    """Вернуть `amount_minor` по оплаченному платежу; отказ — 409 ERR-PAYMENTS-007."""
    port = payment_port()
    async with session_scope() as session:
        payment = await session.get(Payment, payment_id)
        if payment is None:
            raise AppError(
                code=ERR_PAYMENTS_NOT_FOUND, message="Payment not found", status_code=404
            )
        events = list(
            await session.scalars(select(PaymentEvent).where(PaymentEvent.payment_id == payment.id))
        )
    done = [e for e in events if e.kind is PaymentEventKind.REFUNDED and e.refund_id == refund_id]
    state = payment_read(payment, events)
    if done:
        return RefundRead(
            payment_id=payment.id,
            refund_id=refund_id,
            amount_minor=done[0].amount_minor or 0,
            refunded_minor=state.refunded_minor,
        )
    if (
        state.status is not PaymentStatus.PAID
        or amount_minor <= 0
        or state.refunded_minor + amount_minor > state.paid_minor
        or state.provider_payment_id is None
    ):
        _reject(payment.id, "refund is not applicable to this payment")
    provider_payment_id = state.provider_payment_id
    await record_event(
        payment.id,
        kind=PaymentEventKind.REFUND_REQUESTED,
        source=PaymentEventSource.STAFF,
        refund_id=refund_id,
        amount_minor=amount_minor,
        actor_user_id=acting_user.user_id,
    )
    try:
        result = await port.refund(
            RefundCreate(
                provider_payment_id=provider_payment_id,
                refund_id=refund_id,
                amount_minor=amount_minor,
            )
        )
    except (PaymentRejectedError, PaymentNotFoundError, PaymentProviderUnavailableError) as error:
        await record_event(
            payment.id,
            kind=PaymentEventKind.REFUND_FAILED,
            source=PaymentEventSource.STAFF,
            refund_id=refund_id,
            amount_minor=amount_minor,
            actor_user_id=acting_user.user_id,
            detail=type(error).__name__,
        )
        if isinstance(error, PaymentProviderUnavailableError):
            raise AppError(
                code=ERR_PAYMENTS_PROVIDER_UNAVAILABLE,
                message="Payment provider is unavailable right now",
                status_code=503,
            ) from error
        _reject(payment.id, type(error).__name__)
    await record_event(
        payment.id,
        kind=PaymentEventKind.REFUNDED,
        source=PaymentEventSource.STAFF,
        refund_id=refund_id,
        amount_minor=result.amount_minor,
        provider_event_id=f"refund:{result.provider_refund_id}",
        actor_user_id=acting_user.user_id,
    )
    logger.info("payment_refunded", payment_id=str(payment.id), amount_minor=result.amount_minor)
    return RefundRead(
        payment_id=payment.id,
        refund_id=refund_id,
        amount_minor=result.amount_minor,
        refunded_minor=state.refunded_minor + result.amount_minor,
    )


def _reject(payment_id: uuid.UUID, reason: str) -> NoReturn:
    logger.warning(
        "payment_refund_rejected",
        error_code=ERR_PAYMENTS_REFUND_REJECTED,
        payment_id=str(payment_id),
        reason=reason,
    )
    raise AppError(
        code=ERR_PAYMENTS_REFUND_REJECTED,
        message="The refund cannot be made for this payment",
        status_code=409,
    )
