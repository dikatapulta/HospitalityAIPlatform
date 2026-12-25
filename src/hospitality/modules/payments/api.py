"""Публичный интерфейс модуля payments (spec 0112) — единственная точка входа извне.

Начать онлайн-оплату (`start_payment`, confirm-guest), прочитать платежи сущности
(`list_payments`), принять уведомление (вебхук `router`), сверить (`reconcile_pending_payments`,
воркер), вернуть деньги (`refund_payment`, confirm-staff). Потребитель подписывается на
`PaymentSucceeded` и ставит свою отметку сам — модуль о потребителях не знает.
"""

from __future__ import annotations

from hospitality.modules.payments.events import PaymentSucceeded
from hospitality.modules.payments.models import PaymentPurpose
from hospitality.modules.payments.notifications import reconcile_pending_payments
from hospitality.modules.payments.refunds import refund_payment
from hospitality.modules.payments.router import deliver_to_notification_url, router
from hospitality.modules.payments.schemas import (
    PaymentLinkRead,
    PaymentRead,
    PaymentStart,
    PaymentStatus,
    RefundRead,
)
from hospitality.modules.payments.service import (
    ERR_PAYMENTS_ALREADY_PAID,
    ERR_PAYMENTS_BAD_SIGNATURE,
    ERR_PAYMENTS_DISABLED,
    ERR_PAYMENTS_NOT_APPLIED,
    ERR_PAYMENTS_NOT_FOUND,
    ERR_PAYMENTS_PROVIDER_UNAVAILABLE,
    ERR_PAYMENTS_RECONCILE_FAILED,
    ERR_PAYMENTS_REFUND_REJECTED,
    list_payments,
    online_payments_enabled,
    start_payment,
)

__all__ = [
    "ERR_PAYMENTS_ALREADY_PAID",
    "ERR_PAYMENTS_BAD_SIGNATURE",
    "ERR_PAYMENTS_DISABLED",
    "ERR_PAYMENTS_NOT_APPLIED",
    "ERR_PAYMENTS_NOT_FOUND",
    "ERR_PAYMENTS_PROVIDER_UNAVAILABLE",
    "ERR_PAYMENTS_RECONCILE_FAILED",
    "ERR_PAYMENTS_REFUND_REJECTED",
    "PaymentLinkRead",
    "PaymentPurpose",
    "PaymentRead",
    "PaymentStart",
    "PaymentStatus",
    "PaymentSucceeded",
    "RefundRead",
    "deliver_to_notification_url",
    "list_payments",
    "online_payments_enabled",
    "reconcile_pending_payments",
    "refund_payment",
    "router",
    "start_payment",
]
