"""Ввод номера комнаты по ссылке заезда в настоящем браузере (spec 0101 §4, #1552).

Страница — та, что уходит гостю (`arrival/page.py`), ответы — из заглушки: номер едет
в теле POST на подпуть ссылки, отказ виден под кнопкой, верный номер открывает чат, а
погасшая сессия «своего» браузера открывает страницу заново — уже с полем.
"""

from __future__ import annotations

import datetime as dt
import json

import pytest

from hospitality.channels.web.arrival import page, texts
from hospitality.modules.prearrival.api import ArrivalLinkState, ArrivalLinkView
from tests.browser.chrome import Tab
from tests.browser.stub import Reply, Stub

pytestmark = pytest.mark.browser

PAGE = "/w/hotel/b/token"
ERROR = "document.getElementById('bind-error')"


def _page(*, room_known: bool = False) -> str:
    return page.render(
        ArrivalLinkView(
            state=ArrivalLinkState.OPEN, arrival_date=dt.date(2026, 12, 25), room_known=room_known
        ),
        hotel_name="Hotel",
        tenant_slug="hotel",
        look=None,
        logo_url=None,
        reception_room_dial=None,
    )


def test_room_goes_in_the_body_refusal_is_shown_and_right_room_opens_chat(
    stub: Stub, tab: Tab
) -> None:
    sent: list[object] = []

    def enter(body: bytes) -> Reply:
        sent.append(json.loads(body))
        if sent[-1] != {"room_number": "305"}:
            return 403, {"error": {"code": "ERR-WEB-008", "message": texts.WRONG_ROOM}}
        return 200, {"room_number": "305", "chat_url": "/g/hotel/305"}

    stub.route(f"GET {PAGE}", (200, _page()))
    stub.route(f"POST {PAGE}/room", enter)
    stub.route("GET /g/hotel/305", (200, "<p id='chat'>chat</p>"))
    tab.goto(stub.base + PAGE)

    tab.tap("#enter")  # пустое поле — фокус, а не запрос
    assert tab.wait("document.activeElement.id === 'room'")
    tab.type("#room", "404")
    tab.tap("#enter")
    assert tab.wait(f"!{ERROR}.hidden && {ERROR}.textContent") == texts.WRONG_ROOM

    tab.eval("document.getElementById('room').value = ''")
    tab.type("#room", " 305 ")
    tab.tap("#enter")
    tab.wait("document.getElementById('chat')")
    assert sent == [{"room_number": "404"}, {"room_number": "305"}]


def test_lost_session_reopens_the_page_with_the_room_field(stub: Stub, tab: Tab) -> None:
    pages = iter([_page(room_known=True), _page()])
    stub.route(f"GET {PAGE}", lambda body: (200, next(pages)))
    stub.route(f"POST {PAGE}/room", (401, {"error": {"code": "ERR-WEB-002", "message": "-"}}))
    tab.goto(stub.base + PAGE)
    assert not tab.eval("!!document.getElementById('room')")

    tab.tap("#enter")

    assert tab.wait("!!document.getElementById('room')")
