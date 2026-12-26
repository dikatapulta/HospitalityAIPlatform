"""Сквозные пути гостя в браузере против настоящего приложения и базы (#1751).

Приложение — `live` (`tests/browser/live.py`): боевое `create_app()`, демо-отель, модель-заглушка.
В каждом пути — итог в базе (канон модуля внутри контекста отеля) и проверка на мелькание:
узел, по которому только что нажали или который гость видит, после ответа сервера тот же,
а не нарисован заново.
"""

from __future__ import annotations

import datetime as dt
import uuid
from pathlib import Path

import pytest

from hospitality.modules.documents import api as documents_api
from hospitality.modules.requests import api as requests_api
from hospitality.modules.room_service import api as room_service_api
from hospitality.modules.table_booking import api as table_booking_api
from hospitality.shared.db import utc_now
from tests.browser.chrome import Tab
from tests.browser.live import Live

pytestmark = pytest.mark.browser

# Опросы раз в 5–8 с тест ждёт десятые доли секунды: долгие таймеры страницы — 60 мс.
FAST_TIMERS = """(() => { const later = window.setTimeout.bind(window);
  window.setTimeout = (run, ms, ...rest) => later(run, ms >= 5000 ? 60 : ms, ...rest); })();"""
BILL_TO = "ТОО «Ромашка», БИН 000000000000"
# Самый маленький PDF, который принимает приём файла (тот же, что у нагрузочного стенда).
PDF = (
    b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>endobj\n"
    b"xref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n0000000052 00000 n \n"
    b"0000000101 00000 n \ntrailer<</Size 4/Root 1 0 R>>\nstartxref\n170\n%%EOF\n"
)


def enter_chat(tab: Tab, live: Live, guest: dict[str, str]) -> None:
    """Гость открыл QR своей комнаты и ввёл код заселения."""
    tab.forget(live.base)
    tab.goto(f"{live.base}/g/{live.slug}/{guest['room']}")
    tab.wait('!document.getElementById("gate").hidden')
    tab.type("#code", guest["code"])
    tab.tap("#enter")
    tab.wait('!document.getElementById("composer").hidden && document.querySelector("#log .msg")')


def say(tab: Tab, text: str) -> None:
    """Сообщение из строки ввода; ждать, пока ход ответит (кнопка снова доступна)."""
    replies = tab.eval('document.querySelectorAll("#log .msg.outbound").length')
    tab.type("#text", text)
    tab.tap("#send")
    tab.wait(
        f'document.querySelectorAll("#log .msg.outbound").length > {replies}'
        ' && !document.getElementById("send").disabled'
    )


def test_chat_request_reaches_the_staff_queue(tab: Tab, live: Live) -> None:
    """Вход по коду → просьба в чат → «да» на вопрос подтверждения → заявка в базе.

    Своё сообщение гостя остаётся тем же пузырём после ответа и опроса: не дублируется
    и не перерисовывается.
    """
    guest = live.guests[0]
    enter_chat(tab, live, guest)
    say(tab, "ЗАЯВКА нужны два полотенца")
    tab.eval('window.__mine = [...document.querySelectorAll("#log .msg.inbound")].at(-1); 1')
    assert "Оформить заявку?" in tab.eval('document.getElementById("log").textContent')
    say(tab, "да")
    tab.sleep(0.5)  # опрос после хода успел прийти
    assert tab.eval(
        '[...document.querySelectorAll("#log .msg.inbound")].filter((m) =>'
        ' m.textContent.includes("нужны два полотенца")).length === 1'
        " && window.__mine.isConnected"
    )

    page = live.check(lambda: requests_api.list_requests(limit=50, offset=0))
    mine = [r for r in page.items if r.stay_id is not None and str(r.stay_id) == guest["stay_id"]]
    assert [r.summary for r in mine] == ["нужны два полотенца"]
    assert mine[0].room_number == guest["room"]


def test_room_service_order_from_the_menu(tab: Tab, live: Live) -> None:
    """Чат → «Заказать в номер» → «+» → корзина → «Далее» → «Оформить» дважды → один заказ.

    После «+» фото блюда — тот же узел: меню не перерисовывается целиком (#1747).
    """
    guest = live.guests[1]
    enter_chat(tab, live, guest)
    tab.tap('#welcome [data-path="menu"]')
    item = tab.wait('document.querySelector(".add-btn")?.dataset.add')
    dish = f"document.querySelector('[data-item=\"{item}\"] .photo')"
    tab.eval(f"window.__photo = {dish}; 1")
    tab.tap(f'.add-btn[data-add="{item}"]')
    tab.wait("document.querySelector('[data-act=\"cart\"]')")
    assert tab.eval(f"window.__photo === {dish}"), "после «+» фото блюда нарисовано заново"

    tab.tap('[data-act="cart"]')
    tab.tap('[data-act="next"]')
    tab.wait("document.querySelector('[data-act=\"place\"]')")
    tab.tap('[data-act="place"]', times=2)  # второе нажатие — пока первое в пути
    tab.wait('document.querySelector(".status-ico")')

    stay = uuid_of(guest)
    orders = live.check(lambda: room_service_api.list_active_orders_for_stay(stay))
    assert len(orders) == 1, "двойное «Оформить» — два заказа"
    assert [str(line.item_id) for line in orders[0].lines] == [item]
    assert orders[0].room_number == guest["room"]


def test_table_booking_request(tab: Tab, live: Live) -> None:
    """Чат → «Забронировать столик» → дата, время → «Отправить запрос» → бронь в базе.

    Карточка брони в «Ваши брони» — тот же узел и после нескольких опросов.
    """
    guest = live.guests[2]
    tab.init_script(FAST_TIMERS)
    enter_chat(tab, live, guest)
    tab.tap("#table-link")
    tab.wait("document.querySelector('[data-date]')")
    day = tab.eval("[...document.querySelectorAll('[data-date]')].at(-1).dataset.date")
    tab.tap(f'[data-date="{day}"]')
    slot = tab.wait("document.querySelector('[data-time]')?.dataset.time")
    tab.tap(f'[data-time="{slot}"]')
    tab.wait("!document.querySelector('[data-act=send]').disabled")
    tab.tap("[data-act=send]")
    tab.wait("document.querySelector('#bookings [data-cancel]')")
    tab.eval("window.__card = document.querySelector('#bookings [data-cancel]'); 1")
    tab.sleep(0.6)
    assert tab.eval("window.__card === document.querySelector('#bookings [data-cancel]')")

    stay = uuid_of(guest)
    bookings = live.check(lambda: table_booking_api.list_bookings_for_stay(stay))
    assert [(str(b.local_date), b.local_time) for b in bookings] == [(day, slot)]


def test_documents_for_the_act(tab: Tab, live: Live, tmp_path: Path) -> None:
    """Чат → скрепка → «Кому выставить» и файл → «Отправить» → запрос документов в базе."""
    guest = live.guests[3]
    enter_chat(tab, live, guest)
    tab.tap("#clip")
    tab.wait('document.getElementById("bill-to")')
    tab.type("#bill-to", BILL_TO)
    card = tmp_path / "card.pdf"
    card.write_bytes(PDF)
    tab.upload("#file", str(card))
    tab.wait('document.querySelector(".chip")')
    # Файл добавлен — форма нарисована заново, но набранное гостем на месте.
    assert tab.eval('document.getElementById("bill-to").value') == BILL_TO
    tab.tap('[data-act="submit"]')
    tab.wait('document.querySelector(".status-ico")')

    now = utc_now()
    rows = live.check(
        lambda: documents_api.list_act_requests(
            created_from=now - dt.timedelta(hours=1), created_before=now + dt.timedelta(hours=1)
        )
    )
    mine = [r for r in rows if r.room_number == guest["room"]]
    assert [r.bill_to for r in mine] == [BILL_TO]


def uuid_of(guest: dict[str, str]) -> uuid.UUID:
    return uuid.UUID(guest["stay_id"])
