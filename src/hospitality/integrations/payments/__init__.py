"""Адаптеры платёжного провайдера (spec 0112 §2, ADR-037) и выбор адаптера."""

from __future__ import annotations

from hospitality.integrations.payments.fake import FakePaymentAdapter, SignedNotification
from hospitality.shared.config import Settings
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.payments import PaymentPort

__all__ = ["FakePaymentAdapter", "SignedNotification", "build_payments"]

logger = get_logger(module=__name__)

# Контур копии отеля (`SENTRY_ENVIRONMENT`, pilot-copy.md «Метка контура»).
PILOT_ENVIRONMENT = "pilot"
ERR_PAYMENTS_DISABLED = "ERR-PAYMENTS-001"


def build_payments(settings: Settings) -> PaymentPort | None:
    """Адаптер по `PAYMENT_BACKEND` — зовёт только composition root.

    `None` — онлайн-оплаты на контуре нет: выключатель снят или это копия отеля, где Fake
    «принял» бы оплату без денег. Настоящий адаптер (Kaspi) добавится сюда строкой.
    """
    if not settings.enable_online_payments:
        return None
    match settings.payment_backend:
        case "fake":
            if settings.sentry_environment == PILOT_ENVIRONMENT:
                logger.error(
                    "payment_fake_refused_on_pilot",
                    error_code=ERR_PAYMENTS_DISABLED,
                    reason="fake payment provider never runs on the hotel copy",
                )
                return None
            return FakePaymentAdapter(base_url=settings.public_base_url)
