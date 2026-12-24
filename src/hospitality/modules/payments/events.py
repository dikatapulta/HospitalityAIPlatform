"""События модуля payments (spec 0112 §4, P-6) — по канону `platform/events.py`."""

from __future__ import annotations

import uuid
from typing import ClassVar

from hospitality.modules.payments.models import PaymentPurpose
from hospitality.shared.events import DomainEvent


class PaymentSucceeded(DomainEvent):
    """Провайдер подтвердил оплату на сумму платежа — подписчик потребителя ставит «Оплачено».

    Публикуется одной транзакцией с событием `paid` журнала и только при совпавшей сумме;
    повтор доставки подписчик обязан пережить (P-8).
    """

    event_name: ClassVar[str] = "payment.succeeded"

    payment_id: uuid.UUID
    purpose: PaymentPurpose
    reference_id: uuid.UUID
    amount_minor: int
    currency: str
