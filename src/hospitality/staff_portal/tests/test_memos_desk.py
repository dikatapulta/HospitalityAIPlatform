"""Записки двумя половинами (#1683): список рядом с карточкой помнит вкладку и поиск, путь
подписей шагами, плавающая панель — только тому, кто может действовать. Сам список записку
не открывает: открытие пишет строку «Просмотров».
"""

from __future__ import annotations

import re

from httpx import AsyncClient

from hospitality.platform.models import StaffRole
from hospitality.staff_portal import memos_path
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.tests.conftest import PortalHotel
from hospitality.staff_portal.tests.test_memos_screens import (
    MEMOS,
    TITLE,
    _confirmed,
    _draft,
    _hotel,
    _member,
    app,
    shared_redis,
    stand,
)

__all__ = ["app", "shared_redis", "stand"]


def _steps(html: str) -> list[tuple[str, str, str]]:
    """Шаги пути: (вид, имя, ответ)."""
    return re.findall(
        r'class="memo-step" data-state="(\w+)"(?: data-focus)?>.*?<b>([^<]+)</b>\s*'
        r'<span class="memo-step-state">([^<]*)</span>',
        html,
        re.S,
    )


def _focus(html: str) -> list[str]:
    """Шаги, которые телефон подписывает словами."""
    return re.findall(r'data-state="\w+" data-focus>.*?<b>([^<]+)</b>', html, re.S)


def _back(html: str) -> str:
    match = re.search(r'class="page-back" href="([^"]+)"', html)
    assert match is not None
    return match.group(1)


def _tab(html: str) -> str:
    match = re.search(r'data-hint="memos-tab-(\w+)" aria-current="page"', html)
    assert match is not None
    return match.group(1)


async def test_card_keeps_the_list_it_was_opened_from(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    author, signer, boss = stand["author"], stand["signer"], stand["boss"]
    await _member(author, portal_hotel, "Айгуль Автор")
    signer_id = await _member(signer, portal_hotel, "Дана Подписант")
    boss_id = await _member(boss, portal_hotel, "Ерлан Старший", StaffRole.SENIOR)
    memo_id = await _draft(author, boss_id, [signer_id])

    draft = (await author.get(f"{MEMOS}/{memo_id}?tab=mine")).text
    assert "Отправить на подпись" in draft.partition('class="memo-dock')[2]
    assert [step[0] for step in _steps(draft)] == ["next", "next"]  # автор ещё не отправил
    assert _focus(draft) == ["Дана Подписант"]
    await _confirmed(author, memo_id, {"kind": "send"})

    # Строка списка несёт вкладку и поиск; карточка показывает тот же список и ведёт в него.
    found = (await author.get(f"{MEMOS}/mine?q=полотенец")).text
    assert texts.PICK_TITLE in found and "memo-dock" not in found
    row = re.search(rf'href="({MEMOS}/{memo_id}[^"]*)"', found)
    assert row is not None
    href = row.group(1).replace("&amp;", "&")
    card = (await author.get(href)).text
    assert _tab(card) == "mine"
    assert re.search(rf'href="{MEMOS}/{memo_id}[^"]*" aria-current="true"', card)
    assert 'name="q" value="полотенец"' in card
    assert _back(card).startswith(f"{MEMOS}/mine?q=")
    missed = (await author.get(f"{MEMOS}/{memo_id}?tab=mine&q=кондиционер")).text
    assert texts.SEARCH_EMPTY in missed and TITLE in missed  # список пуст, лист открыт

    # Со ссылки уведомления вкладки в адресе нет: своя очередь — «Ждут меня», иначе «Все».
    # Чужое имя вкладки — как без неё; адрес из параметра в страницу не попадает.
    waiting = (await signer.get(f"{MEMOS}/{memo_id}")).text
    assert _tab(waiting) == "waiting" and _back(waiting) == f"{MEMOS}/waiting"
    assert _tab((await author.get(f"{MEMOS}/{memo_id}?tab=//evil.example")).text) == "all"


async def test_path_and_dock_follow_the_turn(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    author, signer, boss = stand["author"], stand["signer"], stand["boss"]
    await _member(author, portal_hotel, "Айгуль Автор")
    signer_id = await _member(signer, portal_hotel, "Дана Подписант")
    boss_id = await _member(boss, portal_hotel, "Ерлан Старший", StaffRole.SENIOR)
    memo_id = await _draft(author, boss_id, [signer_id])
    await _confirmed(author, memo_id, {"kind": "send"})
    page = f"{MEMOS}/{memo_id}"

    # Список сам записку не открывает — в «Просмотрах» подписанта нет, пока не открыл сам.
    assert TITLE in (await signer.get(f"{MEMOS}/waiting")).text
    sent = (await author.get(page)).text
    assert "<li>Дана Подписант — " not in sent
    assert _steps(sent) == [
        ("done", "Айгуль Автор", texts.SENT),
        ("now", "Дана Подписант", texts.WAITING),
        ("next", "Ерлан Старший", texts.NOT_YET),
    ]
    assert _focus(sent) == ["Дана Подписант"]
    # Автору на подписи делать нечего: панели нет, «Отозвать» — на листе.
    assert "memo-dock" not in sent and 'data-path="/withdraw"' in sent

    turn = (await signer.get(page)).text
    assert _steps(turn)[1] == ("now", "Дана Подписант", texts.WAITING_YOU)
    dock = turn.partition('class="memo-dock')[2]
    assert "data-memo-act-form" in dock and "data-memo-status" in dock
    assert texts.DECISION_HINT_TITLE in dock and texts.DECISION_HINT in dock

    assert "<li>Дана Подписант — " in (await author.get(page)).text

    await _confirmed(signer, memo_id, {"kind": "sign"})
    signed = (await signer.get(page)).text
    assert [step[0] for step in _steps(signed)] == ["done", "done", "now"]
    assert _focus(signed) == ["Ерлан Старший"]
    assert "memo-dock" not in signed
    await _confirmed(boss, memo_id, {"kind": "reject", "comment": "Дорого"})
    closed = (await author.get(page)).text
    assert _steps(closed)[2] == ("bad", "Ерлан Старший", texts.REJECTED)


def test_initials() -> None:
    assert memos_path.initials("Данияр Ахметов") == "ДА"
    assert memos_path.initials("аружан") == "А"
    assert memos_path.initials("  ") == "·"
