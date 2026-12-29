"""«Не присылать такие письма» — отказ от писем до заезда (spec 0101 §4, §6; #1553).

Адрес — хвост ссылки заезда из письма: `/w/{slug}/b/{token}/letters`. Он же стоит в письме
заголовком `List-Unsubscribe`: почтовая программа шлёт сюда POST без участия гостя
(одношаговая отписка), а открывший адрес в браузере видит страницу с кнопкой. Меняет
что-либо только POST: почтовые сканеры и предпросмотр ходят по ссылкам GET'ом.

Анонимно и по токену (ADR-033 п. 4): сессии, cookie и модели нет, тело не читается —
подделать запрос без токена нельзя. Лимит частоты — по адресу клиента (тратит его только
неизвестная ссылка: почтовые службы шлют отписки многих гостей с одного адреса) и по самой
ссылке. Токен в логи не попадает — маска `/w/…/b/***`; страница не отдаёт свой адрес дальше
и не индексируется. Язык получателя неизвестен — тексты на трёх, как у экрана входа.
"""

from __future__ import annotations

import html
import uuid
from typing import Final

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from hospitality.channels.web import look, page, service
from hospitality.channels.web.router import BindToken
from hospitality.channels.web.styles import tight_html
from hospitality.modules.prearrival import api as prearrival_api
from hospitality.modules.prearrival.api import LetterOptout
from hospitality.shared.clientip import client_ip
from hospitality.shared.config import get_settings
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_guest_rate_limited
from hospitality.shared.ratelimit import consume_rate_limit, peek_rate_limit
from hospitality.shared.tenancy import tenant_context

logger = get_logger(module=__name__)

router = APIRouter(prefix="/w", tags=["web-chat"])

PATH: Final = "/{tenant_slug}/b/{token}" + prearrival_api.OPTOUT_PATH
_HEADERS: Final = {
    "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex, nofollow",
    "Cache-Control": "no-store",
}
# Ступени лимита: ключ Redis и метка `guest_rate_limited_total`; числа — как у входа по листку.
_IP_SCOPE: Final = "arrival_letter_optout_ip"
_LINK_SCOPE: Final = "arrival_letter_optout_link"

# Надписи — единственный владелец; «Не присылать такие письма» показана основателю 16.12.2026.
_TITLE: Final = "Келу алдындағы хаттар\nПисьма до заезда\nLetters before arrival"
_BUTTON: Final = "Мұндай хаттарды жібермеу · Не присылать такие письма · Stop these letters"
_ASK: Final = (
    "Қонақүй келу алдында бір хат жібереді. Түймені басыңыз — осы мекенжайға мұндай хаттар "
    "енді келмейді.\n"
    "Отель присылает одно письмо перед заездом. Нажмите кнопку — и на этот адрес такие письма "
    "больше не придут.\n"
    "The hotel sends one letter before arrival. Press the button and such letters will no "
    "longer come to this address."
)
_DONE: Final = (
    "Дайын. Бұл мекенжайға келу алдындағы хаттар енді келмейді. Хаттағы сілтеме бұрынғыдай "
    "жұмыс істейді.\n"
    "Готово. Писем перед заездом на этот адрес больше не будет. Ссылка из письма работает "
    "как прежде.\n"
    "Done. No more letters before arrival to this address. The link in the letter still works."
)
_UNKNOWN: Final = (
    "Бұл сілтеме енді жарамсыз. Хат алғыңыз келмесе, ресепшенге айтыңыз.\n"
    "Эта ссылка больше не действует. Не хотите получать письма — скажите на ресепшене.\n"
    "This link is no longer valid. If you do not want letters, please tell the reception."
)
_TOO_MANY: Final = (
    "Тым көп әрекет жасалды. Кейінірек қайталап көріңіз.\n"
    "Слишком много попыток. Попробуйте позже.\n"
    "Too many attempts. Please try again later."
)

_CARD: Final = """<section class="gate"><div class="card">
<h1>__TITLE__</h1>
<p class="lead" role="status">__TEXT__</p>
__FORM__
</div></section></div></div></body></html>"""
_FORM: Final = f'<form method="post"><button class="cta">{html.escape(_BUTTON)}</button></form>'


@router.get(
    PATH,
    response_class=HTMLResponse,
    summary="Страница отказа от писем до заезда: кнопка, ничего не меняет",
)
async def letter_optout_page(tenant_slug: str, token: BindToken, request: Request) -> HTMLResponse:
    tenant_id, hotel_name = await service.resolve_hotel(tenant_slug)
    with tenant_context(tenant_id):
        if not await _ip_has_budget(client_ip(request)):
            return await _page(tenant_slug, hotel_name, _TOO_MANY, status_code=429)
        status = await prearrival_api.letter_optout_status(token)
        return await _status_page(tenant_slug, hotel_name, status, request)


@router.post(
    PATH,
    response_class=HTMLResponse,
    summary="Отказ от писем до заезда: кнопка страницы и одношаговая отписка почты",
)
async def letter_optout(tenant_slug: str, token: BindToken, request: Request) -> HTMLResponse:
    tenant_id, hotel_name = await service.resolve_hotel(tenant_slug)
    with tenant_context(tenant_id):
        if not (
            await _ip_has_budget(client_ip(request)) and await _link_has_budget(tenant_id, token)
        ):
            return await _page(tenant_slug, hotel_name, _TOO_MANY, status_code=429)
        status = await prearrival_api.opt_out_of_letters(token)
        return await _status_page(tenant_slug, hotel_name, status, request)


async def _status_page(
    tenant_slug: str, hotel_name: str, status: LetterOptout, request: Request
) -> HTMLResponse:
    if status is LetterOptout.UNKNOWN:
        await _spend_ip_budget(client_ip(request))
        return await _page(tenant_slug, hotel_name, _UNKNOWN, status_code=404)
    if status is LetterOptout.DONE:
        return await _page(tenant_slug, hotel_name, _DONE)
    return await _page(tenant_slug, hotel_name, _ASK, form=_FORM)


async def _page(
    tenant_slug: str, hotel_name: str, text: str, *, form: str = "", status_code: int = 200
) -> HTMLResponse:
    chat_look = await look.hotel_look()
    body = page.render_card(
        tight_html(_CARD)
        .replace("__TITLE__", html.escape(_TITLE))
        .replace("__TEXT__", html.escape(text))
        .replace("__FORM__", form),
        hotel_name=hotel_name,
        look=chat_look,
        logo_url=look.logo_url(tenant_slug, chat_look),
    )
    return HTMLResponse(body, status_code=status_code, headers=_HEADERS)


def _limit() -> tuple[int, int]:
    settings = get_settings()
    return (
        settings.guest_bind_link_consume_rate_limit_attempts,
        settings.guest_bind_link_consume_rate_limit_window_seconds,
    )


async def _ip_has_budget(ip: str) -> bool:
    limit, window_seconds = _limit()
    if limit <= 0:
        return True
    decision = await peek_rate_limit(_IP_SCOPE, ip, limit=limit, window_seconds=window_seconds)
    return _allowed(decision.available, decision.allowed, _IP_SCOPE)


async def _spend_ip_budget(ip: str) -> None:
    limit, window_seconds = _limit()
    if limit > 0:
        await consume_rate_limit(_IP_SCOPE, ip, limit=limit, window_seconds=window_seconds)


async def _link_has_budget(tenant_id: uuid.UUID, token: str) -> bool:
    limit, window_seconds = _limit()
    if limit <= 0:
        return True
    decision = await consume_rate_limit(
        _LINK_SCOPE,
        f"{tenant_id}:{prearrival_api.hash_arrival_token(token)}",
        limit=limit,
        window_seconds=window_seconds,
    )
    return _allowed(decision.available, decision.allowed, _LINK_SCOPE)


def _allowed(available: bool, allowed: bool, scope: str) -> bool:
    """Redis недоступен — пускаем (канон 0023); отказ — в счётчик и лог, без адреса и токена."""
    if not available or allowed:
        return True
    logger.warning("arrival_letter_optout_rate_limited", scope=scope)
    record_guest_rate_limited(scope)
    return False
