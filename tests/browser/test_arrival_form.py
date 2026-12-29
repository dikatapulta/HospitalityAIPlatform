"""Анкета до заезда в настоящем браузере (spec 0104 §3, #1554).

Страница — та, что уходит гостю (`arrival/form.py`), ответы — из заглушки: ответы едут
JSON-телом, а не адресом; половина блока документа не уходит вовсе; после отправки со
страницы исчезают и анкета, и данные документа.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

import pytest

from hospitality.channels.web import page as chat_page
from hospitality.channels.web.arrival import page, texts
from hospitality.modules.prearrival.api import (
    DOCUMENT_FIELDS,
    ArrivalLinkState,
    ArrivalLinkView,
    PrearrivalField,
    PrearrivalForm,
    PrearrivalRequestOption,
)
from hospitality.platform.config_values import LocalizedText
from tests.browser.chrome import Tab
from tests.browser.stub import Reply, Stub

pytestmark = pytest.mark.browser

PAGE = "/w/hotel/b/token"
ERROR = "document.getElementById('form-error')"


def _page(*, document: bool) -> str:
    fields = [PrearrivalField.ARRIVAL_TIME, PrearrivalField.REQUESTS]
    return page.render(
        ArrivalLinkView(
            state=ArrivalLinkState.TOO_EARLY,
            arrival_date=dt.date(2026, 12, 26),
            form=PrearrivalForm(
                fields=(*fields, *(DOCUMENT_FIELDS if document else ())),
                request_options=(
                    PrearrivalRequestOption(key="cot", text=LocalizedText(en="Baby cot")),
                    PrearrivalRequestOption(key="early", text=LocalizedText(en="Early check-in")),
                ),
            ),
        ),
        hotel_name="Hotel",
        tenant_slug="hotel",
        look=None,
        logo_url=None,
        reception_room_dial=None,
    )


def _fill(tab: Tab, **values: str) -> None:
    for field, value in values.items():
        tab.eval(f"document.getElementById({field!r}).value = {value!r}")


def test_answers_go_in_the_body_and_the_page_thanks(stub: Stub, tab: Tab) -> None:
    sent: list[Any] = []

    def accept(body: bytes) -> Reply:
        sent.append(json.loads(body))
        return 204, ""

    stub.route(f"GET {PAGE}", (200, _page(document=False)))
    stub.route(f"POST {PAGE}/form", accept)
    tab.goto(stub.base + PAGE)

    tab.tap("[value=after_22]")
    tab.tap("[value=cot]")
    tab.tap("#send")

    assert (
        tab.wait(
            "!document.getElementById('sent').hidden && document.getElementById('sent').textContent"
        )
        == texts.FORM_SENT
    )
    assert tab.eval("document.getElementById('questions').hidden")
    assert sent == [{"arrival_time": "after_22", "requests": ["cot"]}]
    assert tab.eval("location.pathname + location.search") == PAGE


def test_document_block_is_all_or_nothing(stub: Stub, tab: Tab) -> None:
    sent: list[Any] = []
    replies: list[Reply] = [
        (409, {"error": {"code": "ERR-WEB-008", "message": texts.FORM_DAY_HAS_COME}}),
        (404, {"error": {"code": "ERR-PREARRIVAL-010", "message": "not enabled"}}),
        (503, {"error": {"code": "ERR-FILES-005", "message": "-"}}),
        (204, ""),
    ]

    def answer(body: bytes) -> Reply:
        sent.append(json.loads(body))
        return replies[len(sent) - 1]

    stub.route(f"GET {PAGE}", (200, _page(document=True)))
    stub.route(f"POST {PAGE}/form", answer)
    tab.goto(stub.base + PAGE)

    # Названия стран — от браузера, код — в значении.
    assert tab.eval("document.getElementById('citizenship').options.length") == 250
    assert tab.eval("document.querySelector('[value=KZ]').textContent") not in ("", "KZ")

    _fill(tab, last_name="O’Brien ")
    tab.tap("#send")
    assert tab.wait(f"!{ERROR}.hidden && {ERROR}.textContent") == texts.FORM_INCOMPLETE
    assert tab.eval("document.activeElement.id") == "first_name"

    _fill(
        tab,
        first_name="Иван",
        citizenship="KZ",
        birth_date="1987-03-14",
        document_kind="passport",
        document_number="N 9182-7364",
    )
    tab.tap("#send")
    assert tab.wait(f"{ERROR}.textContent") == texts.FORM_INVALID
    assert tab.eval("document.querySelectorAll('[aria-invalid]').length") == 1
    assert sent == []  # до сервера негодное не дошло

    _fill(tab, first_name="Ivan")
    for expected in (texts.FORM_DAY_HAS_COME, texts.FORM_CHANGED, chat_page._GATE_ERROR):
        tab.tap("#send")
        assert tab.wait(
            f"!document.getElementById('send').disabled && {ERROR}.textContent === "
            f"{json.dumps(expected)}"
        )
    tab.tap("#send")
    assert tab.wait("!document.getElementById('sent').hidden")
    assert sent[-1]["document"] == {
        "last_name": "O'Brien",
        "first_name": "Ivan",
        "citizenship": "KZ",
        "birth_date": "1987-03-14",
        "document_kind": "passport",
        "document_number": "N 9182-7364",
    }
    # Данные документа на странице не остаются: телефон мог быть не один на семью.
    assert tab.eval(
        "[...document.querySelectorAll('#document input, #document select')]"
        ".every((field) => field.value === '')"
    )
