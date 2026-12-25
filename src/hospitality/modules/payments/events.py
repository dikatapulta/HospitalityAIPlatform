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


class PaymentAmountDiffers(DomainEvent):
    """Провайдер подтвердил оплату, а сумма не та, что в платеже.

    Отметку «Оплачено» по ней ставить нельзя, поэтому это не `payment.succeeded`. Потребитель,
    у которого оплата — лишь сведение для человека (поступление продаж, spec 0107), записывает
    пришедшую сумму; остальные не подписываются — о расхождении кричит ERR-PAYMENTS-006.
    """

    event_name: ClassVar[str] = "payment.amount_differs"

    payment_id: uuid.UUID
    purpose: PaymentPurpose
    reference_id: uuid.UUID
    amount_minor: int
    expected_minor: int
    currency: str
