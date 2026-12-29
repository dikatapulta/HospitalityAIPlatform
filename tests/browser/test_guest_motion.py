"""Страницы гостя в настоящем браузере: после нажатия и в покое ничего не мигает и не прыгает.

Находки прохода с записью экрана (#1751), по тесту на каждую починку. Каждый тест краснеет
на прежнем коде: проверяет то, что видит гость, — узел на экране тот же или нет, плитки
появились вместе с приветствием или раньше него, лента стоит или уехала.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

import pytest

from hospitality.channels.web import page as chat_page
from hospitality.channels.web.menu import page as menu_page
from hospitality.channels.web.menu.schemas import MenuCatalog, MenuData
from hospitality.channels.web.table import page as table_page
from hospitality.channels.web.table.schemas import TableData
from hospitality.modules.room_service import api as room_service_api
from hospitality.modules.table_booking import api as table_booking_api
from tests.browser.chrome import Tab
from tests.browser.stub import Stub

pytestmark = pytest.mark.browser

SLUG, ROOM = "hotel", "101"
PAGE = f"/g/{SLUG}/{ROOM}"
ORDER_ID = "00000000-0000-4000-8000-000000000001"
BOOKING_ID = "00000000-0000-4000-8000-000000000002"
REQUEST_ID = "00000000-0000-4000-8000-000000000003"
NAMES = {"ru": "Терраса", "kk": "Терраса", "en": "Terrace"}
NOTE = {"ru": "2 этаж, европейская кухня", "kk": "2-қабат", "en": "2nd floor"}
NOW = "2026-12-24T09:00:00Z"
# Шесть ресторанов: лента прокручивается и с узкими шрифтами Linux раннера CI (три там влезали).
RESTAURANTS = (
    ("terrace", "Терраса"), ("dastarkhan", "Дастархан у камина"), ("roof", "Крыша"),
    ("garden", "Летний сад"), ("lobby", "Лобби-бар"), ("panorama", "Панорама на 12 этаже"),
)  # fmt: skip
# Опросы раз в 8 с тест ждёт не дольше десятых секунды: долгие таймеры страницы — 60 мс.
FAST_TIMERS = """(() => { const later = window.setTimeout.bind(window);
  window.setTimeout = (run, ms, ...rest) => later(run, ms >= 5000 ? 60 : ms, ...rest); })();"""


def _order(stage: str = "sent", percent: str = "10") -> dict[str, Any]:
    line = {"item_id": ORDER_ID, "names": {"ru": "Плов", "kk": "Палау", "en": "Plov"}}
    order = room_service_api.OrderRead.model_validate(
        {
            "id": ORDER_ID, "catalog": "restaurant", "request_id": REQUEST_ID, "number": 7,
            "stage": stage, "room_number": ROOM, "guest_language": "ru", "currency": "KZT",
            "lines": [{**line, "unit_price_minor": 420000, "quantity": 1,
                       "line_total_minor": 420000}],
            "subtotal_minor": 420000, "service_charge_percent": Decimal(percent),
            "service_charge_minor": 42000, "total_minor": 462000, "comment": None,
            "cancel_reason": None, "created_at": NOW,
            "coming_at": NOW if stage == "coming" else None,
            "paid_at": None, "paid_online": False, "closed_at": None,
        }
    )  # fmt: skip
    return order.model_dump(mode="json")


def _menu_data() -> dict[str, Any]:
    catalog = MenuCatalog(
        catalog=room_service_api.RoomServiceCatalog.RESTAURANT,
        accepting_orders=True,
        service_charge_percent=Decimal(10),
        delivery_note=None,
        sections=[],
    )
    data = MenuData(room_number=ROOM, languages=["kk", "ru", "en"], catalogs=[catalog], orders=[])
    return data.model_dump(mode="json")


def _table_data(stage: str = "waiting", days: int = 7) -> dict[str, Any]:
    today = dt.date(2026, 12, 24)
    slots = ["19:00", "19:30", "20:00"]
    restaurants = [
        {"key": key, "names": {**NAMES, "ru": name}, "note": NOTE, "max_party": 8,
         "days": [{"date": today + dt.timedelta(days=n), "slots": slots} for n in range(days)]}
        for key, name in RESTAURANTS
    ]  # fmt: skip
    booking = {
        "id": BOOKING_ID, "request_id": REQUEST_ID, "number": 4, "restaurant_key": "terrace",
        "restaurant_names": NAMES, "booking_at": "2026-12-26T14:00:00Z", "local_date": "2026-12-26",
        "local_time": "19:00", "party_size": 2, "guest_language": "ru", "room_number": ROOM,
        "stage": stage, "answer": None, "proposed_at": None, "proposed_time": None,
        "answered_at": None, "cancelled_by_guest_at": None, "cancellable": True, "created_at": NOW,
    }  # fmt: skip
    data = TableData(
        room_number=ROOM,
        today=today,
        restaurants=[table_booking_api.RestaurantOption.model_validate(r) for r in restaurants],
        bookings=[table_booking_api.BookingRead.model_validate(booking)],
    )
    return data.model_dump(mode="json")


def _open(tab: Tab, stub: Stub, path: str, ready: str) -> None:
    tab.goto(stub.base + path)
    tab.wait(ready)


def test_chat_opens_with_greeting_and_tiles_together(tab: Tab, stub: Stub) -> None:
    """Код введён: плитки приветствия появляются, когда приветствие уже в ленте.

    Раньше чат открывался, плитки вставали по центру пустой ленты, а приветствие приезжало
    после опроса истории и сдвигало их вверх — прыжок на первом же экране гостя.
    """
    signed: dict[str, bool] = {"in": False}

    def session(body: bytes) -> tuple[int, Any]:
        signed["in"] = True
        return 200, {"room_number": ROOM}

    def messages(body: bytes) -> tuple[int, Any]:
        if not signed["in"]:
            return 401, {"error": {"code": "ERR-WEB-002", "message": "Введите код"}}
        return 200, {"messages": [], "room_number": ROOM}

    html = chat_page.render(
        hotel_name="Отель", tenant_slug=SLUG, room_number=ROOM, room_service=True
    )
    stub.route(f"GET {PAGE}", (200, html))
    stub.route(f"POST {PAGE}/session", session)
    stub.route(f"GET {PAGE}/messages", messages)
    stub.delay[f"GET {PAGE}/messages"] = 0.3  # история едет по сети, как у гостя
    tab.init_script(
        """document.addEventListener("DOMContentLoaded", () => {
          const welcome = document.getElementById("welcome");
          new MutationObserver(() => {
            if (welcome.hidden || window.__shown) return;
            window.__shown = {greeting: document.querySelectorAll("#log .msg").length,
              composer: !document.getElementById("composer").hidden};
          }).observe(welcome, {attributes: true, attributeFilter: ["hidden"]});
        });"""
    )
    _open(tab, stub, PAGE, '!document.getElementById("gate").hidden')
    tab.type("#code", "123456")
    tab.tap("#enter")
    assert tab.wait("window.__shown") == {"greeting": 1, "composer": True}


def test_order_status_is_not_redrawn_while_nothing_changes(tab: Tab, stub: Stub) -> None:
    """Опрос заказа раз в 8 с: тот же заказ — экран тот же, значок не проигрывает появление.

    Сервер отдаёт сбор то «10», то «10.00» — для гостя это одно и то же. Стадия сменилась —
    экран перерисован.
    """
    replies = [_order(percent="10"), _order(percent="10.00")]
    get = f"GET {PAGE}/orders/{ORDER_ID}"
    stub.route(f"GET {PAGE}/menu", (200, menu_page.render()))
    stub.route(f"GET {PAGE}/menu/data", (200, _menu_data()))
    stub.route(get, lambda body: (200, replies[min(stub.hits[get] - 1, 1)]))
    tab.init_script(FAST_TIMERS)
    _open(tab, stub, f"{PAGE}/menu#order={ORDER_ID}", 'document.querySelector(".status-ico")')
    tab.eval('window.__icon = document.querySelector(".status-ico"); 1')
    tab.sleep(0.6)
    assert stub.hits[get] >= 4, "опрос не прошёл несколько раз"
    assert tab.eval('window.__icon === document.querySelector(".status-ico")')

    replies[1] = _order(stage="coming", percent="10.00")
    tab.wait('window.__icon !== document.querySelector(".status-ico")')
    assert tab.eval('document.querySelector(".status-head h1").textContent') != ""


def test_table_poll_keeps_the_buttons_under_the_finger(tab: Tab, stub: Stub) -> None:
    """Опрос брони раз в 8 с: стадия та же — «Отменить» и «Отправить запрос» те же узлы.

    Раньше список и полоса подменялись при каждом опросе, и касание, начатое на старой
    кнопке, пропадало. Стадия сменилась — список перерисован.
    """
    data = {"now": _table_data()}
    get = f"GET {PAGE}/table/data"
    stub.route(f"GET {PAGE}/table", (200, table_page.render()))
    stub.route(get, lambda body: (200, data["now"]))
    tab.init_script(FAST_TIMERS)
    _open(tab, stub, f"{PAGE}/table", "document.querySelector('[data-cancel]')")
    tab.eval(
        "window.__nodes = [document.querySelector('[data-cancel]'),"
        " document.querySelector('[data-act=send]')]; 1"
    )
    seen = stub.hits[get]
    tab.sleep(0.6)
    assert stub.hits[get] >= seen + 3, "опрос не прошёл несколько раз"
    assert tab.eval(
        "window.__nodes[0] === document.querySelector('[data-cancel]')"
        " && window.__nodes[1] === document.querySelector('[data-act=send]')"
    )

    data["now"] = _table_data(stage="confirmed")
    tab.wait("document.querySelector('.stage.confirmed')")


@pytest.mark.parametrize("row", ["data-date", "data-restaurant"])
def test_choice_row_stays_put_after_a_tap(tab: Tab, stub: Stub, row: str) -> None:
    """Лента дат и ресторанов: нажал крайний справа — лента стоит, выбранное в кадре.

    Раньше перерисовка формы сбрасывала ленту в начало, и выбранное уходило за край экрана.
    """
    stub.route(f"GET {PAGE}/table", (200, table_page.render()))
    stub.route(f"GET {PAGE}/table/data", (200, _table_data(stage="confirmed", days=9)))
    _open(tab, stub, f"{PAGE}/table", f"document.querySelector('[{row}]')")
    strip = f"document.querySelector('[{row}]').closest('.choice-row')"
    left = tab.eval(
        f"(() => {{ const r = {strip}; r.scrollLeft = r.scrollWidth; return r.scrollLeft; }})()"
    )
    assert left > 0, "лента должна прокручиваться — иначе тест ничего не проверяет"
    last = tab.eval(
        f"""(() => {{ const shown = [...document.querySelectorAll('[{row}]')].filter((b) => {{
          const r = b.getBoundingClientRect(); return r.left >= 0 && r.right <= innerWidth; }});
          return shown[shown.length - 1].getAttribute('{row}'); }})()"""
    )
    tab.tap(f'[{row}="{last}"]')
    tab.wait(
        f"""document.querySelector('[{row}="{last}"]').getAttribute('aria-pressed') === 'true'"""
    )
    assert tab.eval(f"{strip}.scrollLeft") == left
    assert tab.eval(
        f"""(() => {{ const r = document.querySelector('[{row}="{last}"]').getBoundingClientRect();
          return r.left >= 0 && r.right <= innerWidth; }})()"""
    )
