"""Форма жалобы без кода в настоящем браузере (spec 0119 §6, #1940).

Страница — та, что уходит гостю (`complaint/page.py`), ответы — из заглушки. Проверено то, что
решает скрипт: смена языка не стирает набранное; пустая жалоба не уходит; после сбоя повтор идёт
с тем же ключом, а поправленная жалоба — с новым; «передана» — только с номером от сервера.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from hospitality.channels.web.complaint import page, texts
from hospitality.channels.web.complaint.hotel import ComplaintForm
from hospitality.platform.complaints_config import ComplaintPlace
from hospitality.platform.config_values import LocalizedText
from tests.browser.chrome import Tab
from tests.browser.stub import Reply, Stub
from tests.test_file_content import make_png

pytestmark = pytest.mark.browser

PATH = "/c/hotel/lift"
FAILED: Reply = (503, {"error": {"code": "ERR-COMPLAINT-006", "message": "-"}})
_FIELD = re.compile(rb'name="(\w+)"(?:; filename="([^"]*)")?[^\r]*\r\n(?:[^\r]+\r\n)*\r\n([^\r]*)')


def _page(*, language: str = "ru", photos: bool = True) -> str:
    return page.render(
        ComplaintForm(
            places=(
                ComplaintPlace(key="lift", names=LocalizedText(en="Lift", ru="Лифт", kk="Лифт")),
                ComplaintPlace(key="spa", names=LocalizedText(en="Pool", ru="Бассейн")),
            ),
            room_number=None,
            place_key="lift",
            reception_phone="+7 727 000-00-00",
            reception_room_dial="0",
        ),
        language=language,
        hotel_name="Hotel",
        tenant_slug="hotel",
        look=None,
        logo_url=None,
        photos=photos,
    )


def _open(stub: Stub, tab: Tab, *replies: Reply) -> list[dict[str, str]]:
    """Страница на телефоне 360; вернуть список, куда лягут поля каждой отправки."""
    sent: list[dict[str, str]] = []

    def answer(body: bytes) -> Reply:
        sent.append({m[1].decode(): m[3].decode() for m in _FIELD.finditer(body) if not m[2]})
        sent[-1]["photos"] = str(sum(1 for m in _FIELD.finditer(body) if m[2]))
        return replies[len(sent) - 1]

    stub.route(f"GET {PATH}", (200, _page()))
    stub.route(f"POST {PATH}", answer)
    tab.send(
        "Emulation.setDeviceMetricsOverride",
        {"width": 360, "height": 780, "deviceScaleFactor": 1, "mobile": True},
    )
    tab.goto(stub.base + PATH)
    tab.wait("!document.getElementById('lang').disabled")
    return sent


def _seen(tab: Tab, selector: str) -> str:
    """Что гость видит в узле: чужие языки спрятаны стилями, буква значка отеля — не текст."""
    hide = f"document.querySelectorAll({selector + ' .ava'!r}).forEach((mark) => mark.remove())"
    return str(tab.eval(f"{hide}, document.querySelector({selector!r}).innerText")).strip()


def _send(tab: Tab, shown: str) -> None:
    tab.tap("#send")
    tab.wait(f"!document.getElementById('{shown}').hidden")


def test_language_switch_keeps_what_the_guest_typed(stub: Stub, tab: Tab) -> None:
    _open(stub, tab)
    assert _seen(tab, "label[for=where]") == texts.WHERE["ru"]
    assert tab.eval("document.documentElement.scrollWidth <= window.innerWidth")
    # Поле слов видно полем: стили строки ввода чата (`#text`) его уже раз сделали прозрачным.
    border = "getComputedStyle(document.getElementById({!r})).borderTopWidth"
    assert tab.eval(border.format("words")) == tab.eval(border.format("contact")) != "0px"
    tab.type("#words", "В лифте грязно")

    tab.tap("#lang")
    tab.tap("[data-lang=kk]")

    assert _seen(tab, "label[for=where]") == texts.WHERE["kk"]
    assert _seen(tab, "#send") == texts.SEND["kk"]
    assert tab.eval("document.getElementById('where').selectedOptions[0].text") == "Лифт"
    assert tab.eval("document.getElementById('where').options[2].text") == texts.OTHER_PLACE["kk"]
    assert tab.eval("document.getElementById('words').value") == "В лифте грязно"
    assert tab.eval("document.documentElement.scrollWidth <= window.innerWidth")


def test_empty_complaint_is_not_sent(stub: Stub, tab: Tab) -> None:
    sent = _open(stub, tab)
    tab.type("#words", "   ")
    _send(tab, "words-error")

    assert _seen(tab, "#words-error") == texts.EMPTY["ru"]
    assert tab.eval("document.activeElement.id") == "words"
    assert sent == []


def test_failure_then_same_key_then_a_new_one_for_edited_words(stub: Stub, tab: Tab) -> None:
    accepted: Reply = (200, {"number": 14, "emergency": "Позвоните на ресепшен"})
    sent = _open(stub, tab, FAILED, FAILED, accepted)
    tab.type("#words", "В лифте грязно")
    tab.type("#contact", "+7 700 111 22 33")

    _send(tab, "failed")
    failed = _seen(tab, "#failed")
    assert failed == texts.FAILED["ru"].replace("{phone}", "+7 727 000-00-00")
    assert tab.eval("document.getElementById('done').hidden")
    tab.eval("document.getElementById('failed').hidden = true")
    _send(tab, "failed")
    tab.type("#words", " и темно")
    tab.tap("#send")
    tab.wait("!document.getElementById('done').hidden")

    first, second, edited = sent
    assert first == second
    assert (first["text"], first["where"], first["website"]) == ("В лифте грязно", "lift", "")
    assert (first["language"], first["contact"]) == ("ru", "+7 700 111 22 33")
    assert edited["text"] == "В лифте грязно и темно"
    assert edited["client_key"] != first["client_key"]
    # Номер — от сервера; слов и контакта на странице больше нет.
    assert texts.ACCEPTED["ru"].replace("{number}", "14") in _seen(tab, "#done")
    assert "Позвоните на ресепшен" in _seen(tab, "#done")
    assert not tab.eval("document.getElementById('questions')")
    assert tab.eval("location.pathname + location.search") == PATH


def test_photos_are_shown_removed_and_sent_with_the_complaint(
    stub: Stub, tab: Tab, tmp_path: Path
) -> None:
    rejected: Reply = (415, {"error": {"code": "ERR-FILES-002", "message": "-"}})
    sent = _open(stub, tab, rejected, (200, {"number": 1, "emergency": None}))
    shot = tmp_path / "shot.png"
    shot.write_bytes(make_png())
    count = "document.querySelectorAll('.shot').length"
    for expected in (1, 2, 3):
        tab.upload("#photo-file", str(shot))
        tab.wait(f"{count} === {expected}")
    assert tab.eval("document.getElementById('add-photo').hidden")

    tab.tap(".shot button")
    tab.wait(f"{count} === 2")
    assert not tab.eval("document.getElementById('add-photo').hidden")
    tab.type("#words", "Смотрите сами")
    _send(tab, "bad-photo")
    assert tab.eval("document.getElementById('failed').hidden")
    tab.tap(".shot button")
    tab.tap("#send")
    tab.wait("!document.getElementById('done').hidden")

    assert [fields["photos"] for fields in sent] == ["2", "1"]
    assert tab.eval("document.getElementById('emergency').hidden")


def test_trap_is_out_of_reach_and_photos_can_be_off(stub: Stub, tab: Tab) -> None:
    stub.route(f"GET {PATH}", (200, _page(photos=False)))
    tab.goto(stub.base + PATH)
    tab.wait("!document.getElementById('lang').disabled")

    assert tab.eval("document.getElementById('website').getBoundingClientRect().right") < 0
    assert tab.eval("document.getElementById('website').tabIndex") == -1
    assert not tab.eval("document.getElementById('add-photo')")
