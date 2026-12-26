"""Страница Fake-провайдера «Тестовая оплата» для staging (spec 0112 §2, §6).

Заменяет страницу настоящего провайдера, на которую уходит гость по ссылке: сумма,
назначение и две кнопки. «Оплатить» и «Отказаться» меняют платёж в Fake и доставляют
подписанное уведомление тем же путём, что вебхук провайдера (`deliver` кладёт composition
root — адаптер модулей не знает), затем возвращают гостя на `return_url` платежа.
Монтируется только при Fake: на контуре без онлайн-оплаты маршрутов нет.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from html import escape

from fastapi import APIRouter, HTTPException, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from hospitality.integrations.payments.fake import (
    FAKE_PAGE_PREFIX,
    FakePayment,
    FakePaymentAdapter,
    SignedNotification,
)
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.payments import (
    PaymentNotFoundError,
    PaymentRejectedError,
    ProviderPaymentStatus,
)

logger = get_logger(module=__name__)

# Уведомление на адрес вебхука платежа: (notification_url, тело, заголовки).
NotificationDelivery = Callable[[str, bytes, dict[str, str]], Awaitable[None]]

_PAGE = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex"><title>Тестовая оплата</title>
<style>body{{font:16px/1.5 system-ui,sans-serif;max-width:28rem;margin:2rem auto;padding:0 1rem}}
.sum{{font-size:2rem;font-weight:600}}button{{font:inherit;padding:.75rem 1.25rem;margin:.25rem 0;
width:100%;border-radius:.75rem;border:1px solid #888;background:#fff}}
.pay{{background:#111;color:#fff}}</style></head><body>
<h1>Тестовая оплата</h1>
<p>Это тестовый провайдер staging: деньги не списываются.</p>
<p>{description}</p><p class="sum">{amount}</p>{actions}
</body></html>"""

_ACTIONS = """<form method="post" action="{base}/pay"><button class="pay">Оплатить</button></form>
<form method="post" action="{base}/decline"><button>Отказаться</button></form>"""


def build_fake_payment_router(
    adapter: FakePaymentAdapter, deliver: NotificationDelivery
) -> APIRouter:
    """Маршруты страницы под `/payments/fake/{provider_payment_id}`."""
    router = APIRouter(prefix=FAKE_PAGE_PREFIX, tags=["payments-fake"], include_in_schema=False)

    @router.get("/{provider_payment_id}", response_class=HTMLResponse)
    async def fake_payment_page(provider_payment_id: str) -> Response:
        payment = _payment_or_404(adapter, provider_payment_id)
        is_pending = payment.status is ProviderPaymentStatus.PENDING
        actions = (
            _ACTIONS.format(base=f"{FAKE_PAGE_PREFIX}/{escape(provider_payment_id)}")
            if is_pending
            else f"<p>Платёж: {escape(payment.status.value)}.</p>"
        )
        return HTMLResponse(
            _PAGE.format(
                description=escape(payment.request.description),
                amount=escape(_money(payment.request.amount_minor)),
                actions=actions,
            )
        )

    @router.post("/{provider_payment_id}/pay")
    async def fake_payment_pay(provider_payment_id: str) -> Response:
        return await _act(adapter, deliver, provider_payment_id, adapter.pay)

    @router.post("/{provider_payment_id}/decline")
    async def fake_payment_decline(provider_payment_id: str) -> Response:
        return await _act(adapter, deliver, provider_payment_id, adapter.decline)

    return router


async def _act(
    adapter: FakePaymentAdapter,
    deliver: NotificationDelivery,
    provider_payment_id: str,
    action: Callable[[str], SignedNotification],
) -> Response:
    payment = _payment_or_404(adapter, provider_payment_id)
    try:
        notification = action(provider_payment_id)
    except PaymentRejectedError:
        # Уже оплачен, отклонён или истёк — повторное нажатие просто возвращает гостя.
        return RedirectResponse(payment.request.return_url, status_code=303)
    await deliver(payment.request.notification_url, notification.body, notification.headers)
    logger.info("payment_fake_page_acted", status=payment.status.value)
    return RedirectResponse(payment.request.return_url, status_code=303)


def _payment_or_404(adapter: FakePaymentAdapter, provider_payment_id: str) -> FakePayment:
    try:
        return adapter.payment(provider_payment_id)
    except PaymentNotFoundError as error:
        raise HTTPException(status_code=404) from error


def _money(amount_minor: int) -> str:
    tenge, tiyn = divmod(amount_minor, 100)
    whole = f"{tenge:,}".replace(",", "\u00a0")
    return f"{whole}\u00a0₸" if tiyn == 0 else f"{whole},{tiyn:02d}\u00a0₸"
