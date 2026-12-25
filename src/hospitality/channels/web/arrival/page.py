"""Страница гостя по ссылке заезда (spec 0101 §4): одна карточка в виде экрана входа чата.

До дня заезда — «{Отель} ждёт вас {дата}», без кнопок и согласия: отправлять нечего;
включил отель анкету — она же под тем же заголовком (`form.py`, spec 0104).
Со дня заезда — страница ссылки с листка (`page.render_bind`) с полем номера комнаты;
кнопка — та же кнопка согласия, что у ввода кода (spec 0029), её надпись — часть версии
согласия. Запертая и погашенная ссылка — одна строка, куда идти. Ни номер брони, ни
введённый номер комнаты страница не показывает.
"""

from __future__ import annotations

import html
from typing import Final

from hospitality.channels.web import page
from hospitality.channels.web.arrival import form, texts
from hospitality.channels.web.styles import tight_html
from hospitality.modules.prearrival.api import ArrivalLinkState, ArrivalLinkView
from hospitality.platform.guest_chat_look import GuestChatLook

# Адрес отправки номера — подпуть ссылки: токен в нём прячет та же маска логов и Sentry.
ENTRY_PATH: Final = "/room"

# Подпись — как у поля комнаты на экране входа чата; номера из адреса здесь нет.
_ROOM_FIELD: Final = tight_html(
    """<label for="room">Бөлме нөмірі · Номер комнаты · Room number</label>
    <input id="room" autocomplete="off" autocapitalize="characters" enterkeyhint="go"
           maxlength="20">"""
)

_NOTICE: Final = tight_html(
    page._HEAD
    + """<section class="gate"><div class="card"><h1>__TITLE__</h1>
<p class="lead">__TEXT__</p></div></section></div></div></body></html>"""
)
_NOTICE_TITLE: Final = "Қонақүй чаты\nЧат с отелем\nHotel guest chat"


def render(
    view: ArrivalLinkView,
    *,
    hotel_name: str,
    tenant_slug: str,
    look: GuestChatLook | None,
    logo_url: str | None,
    reception_room_dial: str | None,
) -> str:
    """HTML по состоянию ссылки; вид — выбор отеля, как у чата и листка."""
    if view.state is ArrivalLinkState.OPEN:
        entry = (
            {"endpoint": ENTRY_PATH}
            if view.room_known
            else {"endpoint": ENTRY_PATH, "lead": texts.WELCOME, "room_field": _ROOM_FIELD}
        )
        return page.render_bind(
            hotel_name=hotel_name,
            tenant_slug=tenant_slug,
            look=look,
            logo_url=logo_url,
            reception_room_dial=reception_room_dial,
            **entry,
        )
    title, text = _NOTICE_TITLE, texts.EXPIRED
    if view.state is ArrivalLinkState.TOO_EARLY:
        title = texts.expected_on(hotel_name, view.arrival_date)
        if view.form is not None:
            return form.render(
                view.form,
                title=title,
                hotel_name=hotel_name,
                tenant_slug=tenant_slug,
                look=look,
                logo_url=logo_url,
            )
        text = texts.CHAT_AFTER_CHECK_IN
    elif view.state is ArrivalLinkState.LOCKED:
        text = texts.LOCKED
    return (
        page._shell(
            _NOTICE,
            hotel_name=hotel_name,
            subtitle="",
            langs="",
            gate_hidden=False,
            look=look,
            logo_url=logo_url,
            tenant_slug=tenant_slug,
        )
        .replace("__APP__", "")
        .replace("__TITLE__", html.escape(title))
        .replace("__TEXT__", html.escape(text))
    )
