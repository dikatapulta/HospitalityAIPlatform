"""Окна «Кто подписывает» и «На ознакомление» черновика записки (#1786) против `live`.

Счёт людей, шаг «Назад» и раскладку над клавиатурой делает только скрипт страницы: тест
сервера их не видит. Клавиатуру подменяет `visualViewport`, как в `test_staff_keyboard.py`.
"""

from __future__ import annotations

import uuid

import pytest

from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import mutate_tenant_config
from hospitality.platform.models import StaffRole
from hospitality.shared.db import platform_session_scope
from tests.browser.chrome import Tab
from tests.browser.live import Live
from tests.browser.test_staff_keyboard import (
    OFFSET,
    VISIBLE,
    _assert_above_keyboard,
    _box,
    _phone,
)
from tests.test_staff_auth import create_staff_user, unique_login

pytestmark = pytest.mark.browser

OPEN = '[data-pick-open][aria-controls="memo-acks"]'
WINDOW = "#memo-acks"
DONE = f"{WINDOW} [data-pick-done]"
SEARCH = f"{WINDOW} [data-people-search-input]"


def _text(tab: Tab, selector: str) -> str:
    found: str = tab.eval(
        f"document.querySelector('{selector}').textContent.replace(/\\s+/g, ' ').trim()"
    )
    return found


def _chips(tab: Tab) -> list[str]:
    found: list[str] = tab.eval(
        '[...document.querySelectorAll("#memo-acks-chips .chip")].map((c) => c.firstChild.data)'
    )
    return found


def _tap_in_form(tab: Tab, selector: str) -> None:
    """Сначала — на середину экрана: у края кнопку накрывает нижняя панель разделов."""
    tab.eval(f"document.querySelector('{selector}').scrollIntoView({{block: 'center'}}); 1")
    tab.tap(selector)


def _open(tab: Tab) -> None:
    _tap_in_form(tab, OPEN)
    tab.wait(f"!document.querySelector('{WINDOW}').hidden")


def _tick(tab: Tab, value: str | uuid.UUID) -> None:
    tab.tap(f'{WINDOW} label:has(input[value="{value}"])')


def _people(live: Live) -> tuple[list[str], uuid.UUID]:
    """Две службы, в которых есть общий человек, и кладовщик без службы; раздел включён."""

    async def prepare() -> tuple[list[str], uuid.UUID]:
        async with platform_session_scope() as session:
            await mutate_tenant_config(
                session,
                live.tenant_id,
                lambda config: config.model_copy(update={"memo_acknowledgements_enabled": True}),
            )
        both = [category.key for category in await requests_api.list_categories()][:2]
        for name, keys in (("Гульнара", both), ("Дана", both[:1]), ("Сауле Склад", [])):
            clerk = await create_staff_user(
                unique_login(),
                tenant_id=live.tenant_id,
                role=StaffRole.STAFF,
                display_name=name,
                service_keys=tuple(keys),
            )
        return both, clerk

    return live.check(prepare)


def _new_memo(tab: Tab, live: Live) -> None:
    """Приложение видит новую настройку отеля не сразу — кэш конфига другого процесса."""
    for _ in range(8):
        tab.goto(f"{live.base}/staff/{live.slug}/memos/new")
        if tab.eval(f"Boolean(document.querySelector('{OPEN}'))"):
            break
        tab.sleep(1)
    tab.type("#memo-title", "Замена графика уборки")
    tab.type("#memo-body", "Прошу согласовать новый график.")


def test_acknowledgers_are_picked_in_a_window(tab: Tab, live: Live) -> None:
    """Кнопка → окно → службы и человек поиском → «Назад» → счёт без повторов → черновик помнит."""
    services, clerk = _people(live)
    _phone(tab, live)
    _new_memo(tab, live)
    assert _text(tab, OPEN) == "Добавить на ознакомление +"
    assert tab.eval(f"document.querySelector('{WINDOW}').hidden"), "список виден без нажатия"

    _open(tab)
    assert _text(tab, DONE) == "Готово"
    assert not tab.eval('document.activeElement.matches("input")'), "клавиатура открылась сама"
    for key in services:
        _tick(tab, key)
    members = tab.eval(
        f'[...document.querySelectorAll("{WINDOW} [data-ack-service]:checked")]'
        '.map((box) => box.dataset.members.split(" "))'
    )
    signers = tab.eval(
        '[...document.querySelectorAll("[data-recipient]:checked")].map((box) => box.value)'
    )
    everyone = {one for service in members for one in service} - set(signers)
    assert len(everyone) < sum(map(len, members)), "общего человека нет — счёт ничего не говорит"
    assert _text(tab, DONE).startswith(f"Готово · {len(everyone)} человек")

    # Поиск — по службам и людям разом, хотя открыты «Службы»; поле и «Готово» над клавиатурой.
    tab.type(SEARCH, "склад")
    tab.eval(f"__keyboard({VISIBLE}, {OFFSET})")
    _assert_above_keyboard(tab, f"{WINDOW}-title", SEARCH, DONE)
    _tick(tab, clerk)
    tab.eval("__keyboard()")
    total = len(everyone) + 1

    # «Назад» телефона закрывает окно, а не уходит с черновика; выбор остаётся.
    tab.eval("history.back()")
    tab.wait(f"document.querySelector('{WINDOW}').hidden && history.state === null")
    assert tab.eval('location.pathname.endsWith("/memos/new")')
    assert _text(tab, OPEN).startswith(f"{total} человек") and "Изменить" in _text(tab, OPEN)
    chips = _chips(tab)
    assert len(chips) == 3 and "Сауле Склад" in chips

    # Черновик сохранился при открытом окне — после «Готово» адрес страницы уже его.
    _open(tab)
    assert tab.eval(f"document.querySelector('{SEARCH}').value") == "", "прежний поиск остался"
    tab.eval("window.NecturnMemoDraft.save().then(() => { window.__saved = 1; }); 1")
    tab.wait("window.__saved === 1")
    tab.tap(DONE)
    tab.wait('history.state === null && location.pathname.endsWith("/edit")')
    tab.goto(tab.eval("location.href"))
    assert _chips(tab) == chips
    assert _text(tab, OPEN).startswith(f"{total} человек")

    # Крестик плашки снимает и счёт.
    _tap_in_form(tab, "#memo-acks-chips .chip:last-child button")
    assert _text(tab, OPEN).startswith(f"{total - 1} человек")


def test_window_keeps_its_height(tab: Tab, live: Live) -> None:
    """Пустой поиск и вкладка с двумя строками окно не сжимают: «Готово» не прыгает под пальцем."""
    _people(live)
    _phone(tab, live)
    _new_memo(tab, live)
    _open(tab)
    dialog = f"{WINDOW} .app-dialog"
    before = _box(tab, dialog)
    tab.tap(f'{WINDOW} [data-pick-tab="people"]')
    assert _box(tab, dialog) == before
    tab.type(SEARCH, "щщщ")
    tab.wait(f"!document.querySelector('{WINDOW} [data-people-search-empty]').hidden")
    assert _box(tab, dialog) == before


def test_signer_drops_out_of_acknowledgement(tab: Tab, live: Live) -> None:
    """Человек в обоих окнах — подписант: «На ознакомление» его не считает (spec 0077 §13.1)."""
    _people(live)
    _phone(tab, live)
    _new_memo(tab, live)
    signer = live.staff[1]["user_id"]
    _open(tab)
    tab.tap(f'{WINDOW} [data-pick-tab="people"]')
    _tick(tab, signer)
    tab.tap(DONE)
    tab.wait("history.state === null")
    assert _text(tab, OPEN) == "1 человек Изменить"
    assert _text(tab, "[data-draft-send]") == "Отправить на ознакомление"

    _tap_in_form(tab, '[aria-controls="memo-signers"]')
    tab.tap(f'#memo-signers label:has(input[value="{signer}"])')
    tab.tap("#memo-signers [data-pick-done]")
    tab.wait("history.state === null")
    assert _text(tab, '[aria-controls="memo-signers"]') == "1 человек Изменить"
    assert _text(tab, OPEN) == "0 человек Изменить"
    assert _text(tab, "[data-draft-send]") == "Отправить на подпись"
