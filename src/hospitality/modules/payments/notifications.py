"""Уведомление провайдера и сверка статусов (spec 0112 §4, ADR-037 п. 4, 6).

Оба пути сходятся в `apply_provider_status`: событие журнала и, при оплате на сумму
платежа, `payment.succeeded` (на другую сумму — `payment.amount_differs`) — одной
транзакцией. Повтор события провайдера (тот же
`event_id`) и вторая оплата того же платежа строк не добавляют (уникальные индексы).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Final

from sqlalchemy import exists, func, select
from sqlalchemy.orm import aliased

from hospitality.modules.payments.events import PaymentAmountDiffers, PaymentSucceeded
from hospitality.modules.payments.models import (
    Payment,
    PaymentEvent,
    PaymentEventKind,
    PaymentEventSource,
)
from hospitality.modules.payments.schemas import PaymentStatus
from hospitality.modules.payments.service import (
    CLOSING_KINDS,
    ERR_PAYMENTS_BAD_SIGNATURE,
    ERR_PAYMENTS_NOT_APPLIED,
    ERR_PAYMENTS_NOT_FOUND,
    ERR_PAYMENTS_RECONCILE_FAILED,
    online_payments_enabled,
    payment_port,
    payment_status,
    record_event,
)
from hospitality.platform.config import list_configured_tenant_ids
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.events import publish
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.payments import (
    NotificationSignatureError,
    PaymentNotFoundError,
    PaymentProviderUnavailableError,
    ProviderPaymentStatus,
)
from hospitality.shared.tenancy import tenant_context

logger = get_logger(module=__name__)

RECONCILE_AFTER: Final = timedelta(minutes=10)
RECONCILE_WITHIN: Final = timedelta(days=2)
RECONCILE_BATCH: Final = 100

_KIND_BY_STATUS: Final = {
    ProviderPaymentStatus.PAID: PaymentEventKind.PAID,
    ProviderPaymentStatus.DECLINED: PaymentEventKind.DECLINED,
    ProviderPaymentStatus.EXPIRED: PaymentEventKind.EXPIRED,
    ProviderPaymentStatus.CANCELLED: PaymentEventKind.CANCELLED,
}


async def accept_notification(body: bytes, headers: Mapping[str, str]) -> bool:
    """Уведомление провайдера в контексте тенанта из пути; `False` — повтор, ничего не записано.

    Подпись не сошлась — 403 ERR-PAYMENTS-004 (тело не разбирается); платежа нет — 404
    ERR-PAYMENTS-005.
    """
    port = payment_port()
    try:
        notification = port.parse_notification(body, headers)
    except NotificationSignatureError as error:
        logger.warning("payment_notification_rejected", error_code=ERR_PAYMENTS_BAD_SIGNATURE)
        raise AppError(
            code=ERR_PAYMENTS_BAD_SIGNATURE,
            message="Payment notification signature check failed",
            status_code=403,
        ) from error
    return await apply_provider_status(
        notification.payment_id,
        status=notification.status,
        provider_payment_id=notification.provider_payment_id,
        amount_minor=notification.amount_minor,
        provider_event_id=notification.event_id,
        occurred_at=notification.occurred_at,
        source=PaymentEventSource.PROVIDER_NOTIFICATION,
    )


async def apply_provider_status(
    payment_id: uuid.UUID,
    *,
    status: ProviderPaymentStatus,
    provider_payment_id: str,
    amount_minor: int,
    provider_event_id: str,
    occurred_at: datetime,
    source: PaymentEventSource,
) -> bool:
    """Записать итог провайдера; оплата — ещё и `payment.succeeded`, а на другую сумму —
    ERROR ERR-PAYMENTS-006 и `payment.amount_differs`."""
    kind = _KIND_BY_STATUS.get(status)
    async with session_scope() as session:
        payment = await session.get(Payment, payment_id)
        if payment is None:
            logger.warning(
                "payment_notification_unknown_payment", error_code=ERR_PAYMENTS_NOT_FOUND
            )
            raise AppError(
                code=ERR_PAYMENTS_NOT_FOUND, message="Payment not found", status_code=404
            )
        if kind is None:
            return False
        written = await record_event(
            payment.id,
            kind=kind,
            source=source,
            session=session,
            provider_payment_id=provider_payment_id,
            provider_event_id=provider_event_id,
            amount_minor=amount_minor,
            occurred_at=occurred_at,
        )
        if not written:
            logger.info("payment_event_duplicate", payment_id=str(payment.id), kind=kind.value)
            return False
        if kind is PaymentEventKind.PAID:
            if amount_minor != payment.amount_minor:
                logger.error(
                    "payment_amount_mismatch",
                    error_code=ERR_PAYMENTS_NOT_APPLIED,
                    payment_id=str(payment.id),
                    expected_minor=payment.amount_minor,
                    paid_minor=amount_minor,
                )
                await publish(
                    session,
                    PaymentAmountDiffers(
                        payment_id=payment.id,
                        purpose=payment.purpose,
                        reference_id=payment.reference_id,
                        amount_minor=amount_minor,
                        expected_minor=payment.amount_minor,
                        currency=payment.currency,
                    ),
                )
            else:
                await publish(
                    session,
                    PaymentSucceeded(
                        payment_id=payment.id,
                        purpose=payment.purpose,
                        reference_id=payment.reference_id,
                        amount_minor=amount_minor,
                        currency=payment.currency,
                    ),
                )
    logger.info(
        "payment_provider_status_recorded",
        payment_id=str(payment_id),
        kind=kind.value,
        source=source.value,
    )
    return True


async def reconcile_pending_payments() -> int:
    """Сверка всех отелей: сколько расхождений записано (spec 0112 §4, ADR-037 п. 6).

    Отель, у которого сверка упала, не мешает остальным: ERROR ERR-PAYMENTS-008 и дальше.
    Онлайн-оплаты на контуре нет — сверять нечего.
    """
    if not online_payments_enabled():
        return 0
    async with platform_session_scope() as session:
        tenant_ids = await list_configured_tenant_ids(session)
    recorded = 0
    for tenant_id in tenant_ids:
        try:
            with tenant_context(tenant_id):
                recorded += await _reconcile_tenant()
        except Exception:
            logger.exception(
                "payment_reconcile_failed",
                error_code=ERR_PAYMENTS_RECONCILE_FAILED,
                tenant_id=str(tenant_id),
            )
    if recorded:
        logger.info("payment_reconcile_recorded", recorded=recorded)
    return recorded


async def _reconcile_tenant() -> int:
    port = payment_port()
    now = utc_now()
    async with session_scope() as session:
        # «Ждёт» — в самом запросе: иначе пачку займут уже закрытые платежи, и потерянное
        # уведомление у отеля с сотней оплат за двое суток не сверится до конца окна.
        closed = aliased(PaymentEvent)
        links = list(
            await session.scalars(
                select(PaymentEvent)
                .where(
                    PaymentEvent.kind == PaymentEventKind.LINK_ISSUED,
                    PaymentEvent.recorded_at <= now - RECONCILE_AFTER,
                    PaymentEvent.expires_at > now - RECONCILE_WITHIN,
                    ~exists().where(
                        closed.payment_id == PaymentEvent.payment_id,
                        closed.kind.in_(CLOSING_KINDS),
                    ),
                )
                # Ссылка продаж живёт до срока вехи — недели: по порядку выпуска сотня
                # старых ждущих заняла бы пачку навсегда, случайный доходит до каждой.
                .order_by(func.random())
                .limit(RECONCILE_BATCH)
            )
        )
        events = list(
            await session.scalars(
                select(PaymentEvent).where(
                    PaymentEvent.payment_id.in_([link.payment_id for link in links])
                )
            )
        )
    recorded = 0
    for link in links:
        own = [event for event in events if event.payment_id == link.payment_id]
        if payment_status(own) is not PaymentStatus.PENDING or link.provider_payment_id is None:
            continue
        try:
            state = await port.get_payment(link.provider_payment_id)
        except (PaymentNotFoundError, PaymentProviderUnavailableError) as error:
            logger.info("payment_reconcile_skipped", reason=type(error).__name__)
            continue
        if state.status is ProviderPaymentStatus.PENDING:
            continue
        if await apply_provider_status(
            link.payment_id,
            status=state.status,
            provider_payment_id=state.provider_payment_id,
            amount_minor=state.amount_minor,
            provider_event_id=f"status:{state.provider_payment_id}:{state.status.value}",
            occurred_at=state.updated_at,
            source=PaymentEventSource.PROVIDER_STATUS,
        ):
            recorded += 1
    return recorded
