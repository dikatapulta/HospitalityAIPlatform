"""Отзыв неоплаченной ссылки у провайдера (spec 0112 §4, spec 0100 §6).

Ссылка продаж живёт до срока вехи, а запрос за это время закрывают или меняют цену: платить по
прежней ссылке уже не за что. Отзывает потребитель; провайдер, который не умеет или не ответил,
записывается событием `cancel_failed` — по такой ссылке ещё можно заплатить, и карточка об этом
говорит. Оплата, успевшая раньше отзыва, не теряется: провайдер отвечает `paid`, и она
записывается тем же путём, что уведомление.
"""

from __future__ import annotations

import uuid

from hospitality.modules.payments.models import PaymentEventKind, PaymentEventSource
from hospitality.modules.payments.notifications import apply_provider_status
from hospitality.modules.payments.schemas import PaymentRead, PaymentStatus
from hospitality.modules.payments.service import (
    ERR_PAYMENTS_NOT_FOUND,
    get_payment,
    payment_port,
    record_event,
)
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.payments import (
    PaymentCapability,
    PaymentNotFoundError,
    PaymentPort,
    PaymentProviderUnavailableError,
    PaymentRejectedError,
    PaymentState,
    ProviderPaymentStatus,
)

logger = get_logger(module=__name__)


async def cancel_payment(
    payment_id: uuid.UUID, *, actor_user_id: uuid.UUID | None = None
) -> PaymentRead:
    """Отозвать ссылку ждущего платежа и вернуть его состояние после попытки.

    Уже закрытый платёж и платёж без ссылки — без изменений. Не вышло — `cancel_failed` в
    журнале, `status` остаётся `pending`, а `cancel_failed_at` говорит когда: ошибкой это не
    бывает, потребитель отзывает ссылку попутно со своим действием.
    """
    port = payment_port()
    payment = await _read(payment_id)
    provider_payment_id = payment.provider_payment_id
    if payment.status is not PaymentStatus.PENDING or provider_payment_id is None:
        return payment
    source = PaymentEventSource.STAFF if actor_user_id else PaymentEventSource.PLATFORM
    state, refusal = await _ask_provider(port, provider_payment_id)
    if state is None:
        await record_event(
            payment_id,
            kind=PaymentEventKind.CANCEL_FAILED,
            source=source,
            actor_user_id=actor_user_id,
            detail=refusal,
        )
        logger.warning("payment_cancel_failed", payment_id=str(payment_id), reason=refusal)
    elif state.status is ProviderPaymentStatus.CANCELLED:
        await record_event(
            payment_id,
            kind=PaymentEventKind.CANCELLED,
            source=source,
            actor_user_id=actor_user_id,
            provider_payment_id=provider_payment_id,
            provider_event_id=f"cancel:{provider_payment_id}",
        )
        logger.info("payment_cancelled", payment_id=str(payment_id))
    else:
        await apply_provider_status(
            payment_id,
            status=state.status,
            provider_payment_id=provider_payment_id,
            amount_minor=state.amount_minor,
            # Ключ сверки: она спросит тот же платёж и второй строки не добавит.
            provider_event_id=f"status:{provider_payment_id}:{state.status.value}",
            occurred_at=state.updated_at,
            source=PaymentEventSource.PROVIDER_STATUS,
        )
    return await _read(payment_id)


async def _ask_provider(
    port: PaymentPort, provider_payment_id: str
) -> tuple[PaymentState | None, str | None]:
    """Состояние после отзыва либо None и причина: ссылка осталась живой."""
    if PaymentCapability.CANCEL not in port.capabilities:
        return None, "unsupported"
    try:
        state = await port.cancel_payment(provider_payment_id)
    except (PaymentNotFoundError, PaymentProviderUnavailableError, PaymentRejectedError) as error:
        return None, type(error).__name__
    if state.status is ProviderPaymentStatus.PENDING:
        return None, "still_pending"
    return state, None


async def _read(payment_id: uuid.UUID) -> PaymentRead:
    payment = await get_payment(payment_id)
    if payment is None:
        raise AppError(code=ERR_PAYMENTS_NOT_FOUND, message="Payment not found", status_code=404)
    return payment
