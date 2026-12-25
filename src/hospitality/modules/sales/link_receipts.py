"""Оплата по ссылке → поступление (spec 0100 §6, spec 0107 §4, #1528) — подписчик `payments`.

Уведомление провайдера оплату вехи не подтверждает (P-9): оно создаёт поступление «Получена
информация об оплате» без автора-сотрудника, задачу по нему ставит `task_on_receipt`. Отнести к
вехе и подтвердить — действия человека; программа только подсказывает веху ссылки. Сумма не та
— поступление на пришедшую сумму: разница видна частичной оплатой или переплатой.

Ключ повтора — наш id платежа: повтор уведомления, сверка и повторная доставка события второй
строки не прибавляют (P-8). Номер провайдера — в назначении: по нему бухгалтер найдёт платёж.
"""

from __future__ import annotations

from hospitality.modules.payments import api as payments_api
from hospitality.modules.sales.access import load_config
from hospitality.modules.sales.money_models import ReceiptSource
from hospitality.modules.sales.money_schemas import ReceiptIncoming
from hospitality.modules.sales.payment_links import PURPOSE, from_minor
from hospitality.modules.sales.receipts import ingest_receipts
from hospitality.shared.db import utc_now
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_sales_payment_link

logger = get_logger(module=__name__)

RECEIPT_PURPOSE = "Оплата по ссылке, платёж {provider_id}"


async def receipt_on_link_payment(
    event: payments_api.PaymentSucceeded | payments_api.PaymentAmountDiffers,
) -> None:
    """Подписчик `payment.succeeded` и `payment.amount_differs`; чужое назначение — мимо."""
    if event.purpose is not PURPOSE:
        return
    # Раздел у отеля могли выключить после выпуска ссылки — деньги всё равно записываются.
    config = await load_config(check_flag=False)
    payment = await payments_api.get_payment(event.payment_id)
    paid_at = payment.paid_at if payment is not None and payment.paid_at else utc_now()
    provider_id = payment.provider_payment_id if payment is not None else None
    result = await ingest_receipts(
        ReceiptSource.PROVIDER,
        [
            ReceiptIncoming(
                external_id=str(event.payment_id),
                received_on=paid_at.astimezone(config.tzinfo).date(),
                amount=from_minor(event.amount_minor),
                purpose=RECEIPT_PURPOSE.format(provider_id=provider_id or "—"),
                payment_id=event.reference_id,
            )
        ],
    )
    if result.created:
        record_sales_payment_link("paid")
    logger.info(
        "sales.payment_link_paid",
        link_id=str(event.payment_id),
        payment_id=str(event.reference_id),
        created=result.created,
    )
