"""Страница, на которую провайдер возвращает плательщика без своей страницы у нас (spec 0112 §4).

Гость заказа в номер возвращается к заказу; клиенту отдела продаж (spec 0100 §6) возвращаться
некуда — здесь одна статичная страница на трёх языках. Итога оплаты она не знает и не
утверждает: провайдер ведёт сюда и после отказа, а правду об оплате несёт его уведомление.
Данных на странице нет, параметры адреса не читаются.
"""

from __future__ import annotations

from html import escape
from typing import Final

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from hospitality.modules.payments.service import payment_port
from hospitality.shared.errors import ErrorResponse

RETURN_TEXTS: Final[tuple[tuple[str, str, str], ...]] = (
    (
        "ru",
        "Спасибо!",
        "Если вы оплатили, отель получит уведомление, и менеджер вам ответит. Если оплата не "
        "прошла, попросите у менеджера новую ссылку. Страницу можно закрыть.",
    ),
    (
        "kk",
        "Рақмет!",
        "Төлеген болсаңыз, қонақүй хабарлама алады, менеджер сізге жауап береді. Төлем өтпесе, "
        "менеджерден жаңа сілтеме сұраңыз. Бұл бетті жабуға болады.",
    ),
    (
        "en",
        "Thank you!",
        "If you have paid, the hotel will be notified and your manager will get back to you. If "
        "the payment did not go through, ask your manager for a new link. You can close this page.",
    ),
)

_BLOCK: Final = '<section lang="{lang}"><h1>{title}</h1><p>{text}</p></section>'
_PAGE: Final = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex"><title>Оплата</title>
<style>body{{font:16px/1.5 system-ui,sans-serif;max-width:32rem;margin:2rem auto;padding:0 1rem}}
h1{{font-size:1.25rem;margin:1.5rem 0 .25rem}}p{{margin:0}}</style></head><body>
{blocks}
</body></html>"""

router = APIRouter(prefix="/payments/return", tags=["payments"])


@router.get(
    "",
    summary="Страница «Спасибо» после страницы провайдера (без итога оплаты)",
    response_class=HTMLResponse,
    responses={404: {"model": ErrorResponse, "description": "Онлайн-оплаты нет (001)"}},
)
async def payment_return_page() -> HTMLResponse:
    payment_port()
    blocks = "\n".join(
        _BLOCK.format(lang=lang, title=escape(title), text=escape(text))
        for lang, title, text in RETURN_TEXTS
    )
    return HTMLResponse(_PAGE.format(blocks=blocks))
