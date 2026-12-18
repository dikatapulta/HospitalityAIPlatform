"""Касса передачи смены — только ручной бланк (issue #469, гостевая копия).

`ENABLE_HANDOVER_MANUAL` без демо открывает «Передачу смены» с двумя чистыми
бланками: без «Подготовить кассу», листа передачи, выдуманных сумм и пометки
«демо». Возвраты стоят нулём, у «Сходится» есть возврат наличными. Включённое
демо главнее — на staging страница остаётся демо целиком.

Правки 18.12 (#1661): банки — Jusan, Halyk, Kaspi; в строках подписи вписывается
имя; в поле суммы можно сложить, как в Excel. Разбор сложения (`handoverSum`
в `static/demo_handover.js`) исполняет настоящий node, как `test_auth_script`:
нет node — тест красный, а не пропущен.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from httpx import AsyncClient

from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.config import get_settings
from hospitality.staff_portal import demo_handover
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel, submit_login
from tests.test_staff_auth import RECEPTION, create_staff_user, unique_login

HOME = f"/staff/{HOTEL_SLUG}"
HANDOVER = f"{HOME}/handover"
NBSP = "\u00a0"
ZERO = f"0,00{NBSP}тг"
SCRIPT = Path(demo_handover.__file__).parent / "static" / "demo_handover.js"

# Страницы нет (`[data-handover]` не найден) — скрипт выходит сразу, а функция
# разбора остаётся в глобальной области. Ответ — сотые доли, null или "NaN".
_HARNESS = """
const fs = require("node:fs");
const vm = require("node:vm");
const page = { document: { querySelector: () => null } };
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), page);
const sums = JSON.parse(process.argv[2]).map(([text, integer]) => page.handoverSum(text, integer));
console.log(JSON.stringify(sums.map((v) => (Number.isNaN(v) ? "NaN" : v))));
"""


def _switches(monkeypatch: pytest.MonkeyPatch, *, demo: bool) -> Iterator[None]:
    monkeypatch.setenv("ENABLE_HANDOVER_MANUAL", "true")
    monkeypatch.setenv("ENABLE_DEMO_HANDOVER", str(demo).lower())
    get_settings.cache_clear()
    try:
        yield
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


@pytest.fixture
def manual_only(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Как на гостевой копии: ручной бланк включён, демо выключено."""
    yield from _switches(monkeypatch, demo=False)


@pytest.fixture
def manual_and_demo(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Как на staging, если там включат оба выключателя."""
    yield from _switches(monkeypatch, demo=True)


async def _sign_in_as(
    client: AsyncClient, hotel: PortalHotel, role: StaffRole, service_keys: tuple[str, ...] = ()
) -> None:
    login = unique_login()
    await create_staff_user(login, tenant_id=hotel.tenant_id, role=role, service_keys=service_keys)
    await submit_login(client, login)


def _menu_item(html: str) -> str:
    match = re.search(r'<a class="app-nav-item" href="[^"]*/handover".*?</a>', html, re.S)
    assert match is not None, "no handover item in the menu"
    return match.group(0)


async def test_manual_only_page_is_blank_sheets_without_demo(
    client: AsyncClient, portal_hotel: PortalHotel, manual_only: None
) -> None:
    await submit_login(client, portal_hotel.login)

    response = await client.get(HANDOVER)
    home = await client.get(HOME)

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    page = response.text
    assert "<title>Передача смены — " in page
    assert "Касса к передаче смены" in page
    assert "data-handover-manual-only" in page
    assert 'class="handover is-manual"' in page
    assert 'data-handover-sheet="match"' in page
    assert 'data-handover-sheet="mismatch"' in page
    assert "data-handover-print" in page
    assert "data-handover-clear" in page
    for demo_part in (
        "Подготовить кассу",
        "Ручной режим",
        "Opera — отчёт оплат",
        "data-handover-tab",
        "Хвосты смены",
        "Демо · данные условные",
        "demo_handover_board",
        f"486{NBSP}250",  # сумма примера «Сходится»
    ):
        assert demo_part not in page, demo_part
    assert "app-tag-demo" not in _menu_item(page)
    assert f'href="{HANDOVER}"' in home.text


async def test_cash_refund_on_match_and_refunds_stand_at_zero(
    client: AsyncClient, portal_hotel: PortalHotel, manual_only: None
) -> None:
    """«Сходится»: под «Наличные» — «Возврат наличными»; все четыре возврата
    (по карте и наличными на обоих бланках) — нулём, а не пустым местом."""
    await submit_login(client, portal_hotel.login)

    page = (await client.get(HANDOVER)).text

    assert "Возврат наличными" in page
    assert page.count('data-in="refund_cash"') == 2
    assert page.count("data-zero") == 4
    for name in ("refund", "refund_card", "refund_cash"):
        for field in re.findall(rf'<[^>]*data-in="{name}"[^>]*>([^<]*)<', page):
            assert field == ZERO, name


async def test_receptionist_is_allowed(
    client: AsyncClient, portal_hotel: PortalHotel, manual_only: None
) -> None:
    await _sign_in_as(client, portal_hotel, StaffRole.STAFF, RECEPTION)

    response = await client.get(HANDOVER)

    assert response.status_code == 200


async def test_staff_role_is_forbidden(
    client: AsyncClient, portal_hotel: PortalHotel, manual_only: None
) -> None:
    await _sign_in_as(client, portal_hotel, StaffRole.STAFF)

    response = await client.get(HANDOVER)
    home = await client.get(HOME)

    assert response.status_code == 403
    assert "Передача смены" not in home.text


async def test_demo_wins_when_both_switches_are_on(
    client: AsyncClient, portal_hotel: PortalHotel, manual_and_demo: None
) -> None:
    await submit_login(client, portal_hotel.login)

    page = (await client.get(HANDOVER)).text

    assert "Подготовить кассу" in page
    assert "data-handover-manual-only" not in page
    assert "app-tag-demo" in _menu_item(page)


def test_blank_sheets_carry_no_amounts() -> None:
    staff = cast(StaffContext, SimpleNamespace(display_name="", tenant_name="", tenant_slug=""))

    context = demo_handover.build_manual_handover_context(staff)

    assert context["manual_only"] is True
    assert "board" not in context
    for sheet in context["sheets"]:
        assert [bank["name"] for bank in sheet["banks"]] == list(demo_handover.BANKS)
        assert {bank["x_tg"] for bank in sheet["banks"]} == {""}
        assert sheet["card_total_tg"] == sheet["cash_total"] == sheet["count_total"] == ""
        assert set(sheet["counts"]) == set(sheet["sums"]) == {""}
        assert sheet["refund_card"] == sheet["refund_cash"] == ZERO
        assert sheet["problems"] == []


async def test_banks_go_jusan_halyk_kaspi_and_names_are_fields(
    client: AsyncClient, portal_hotel: PortalHotel, manual_only: None
) -> None:
    """#1661: на обоих бланках Jusan первым, Kaspi последним — и строки, и итог;
    в каждой из трёх строк «Смену сдал» и «Смену принял» — поле имени, а черта
    под подпись остаётся."""
    await submit_login(client, portal_hotel.login)

    page = (await client.get(HANDOVER)).text

    assert 'data-calc="jusan halyk kaspi refund"' in page
    assert 'data-calc="opera_jusan opera_halyk opera_kaspi "' in page
    for sheet in re.findall(r"<article .*?</article>", page, re.S):
        rows = re.findall(r'<th scope="row">(Jusan|Halyk|Kaspi)\b', sheet)
        assert rows == ["Jusan", "Halyk", "Kaspi"]
        for side in ("gave", "took"):
            for number in (1, 2, 3):
                assert f'data-in="{side}_{number}" data-kind="text" data-sign' in sheet
        assert sheet.count('<span class="sheet-sign-blank">') == 6
        assert sheet.count("<span>ФИО</span><span>подпись</span>") == 6


@pytest.mark.parametrize(
    ("text", "integer", "expected"),
    [
        ("100+37", True, 13_700),  # 100 купюр и ещё 37 — слово основателя
        ("100+37", False, 13_700),
        ("100 + 37 - 2", False, 13_500),
        ("1,5+2", False, 350),
        ("0.25+1,75", False, 200),
        (f"484{NBSP}667,19 тг", False, 48_466_719),  # число, уже записанное бланком
        ("", False, None),
        ("100++", False, "NaN"),
        ("100+", False, "NaN"),
        ("+100", False, "NaN"),
        ("10к+5", False, "NaN"),
        ("100*2", False, "NaN"),
        ("1,5", True, "NaN"),  # купюры — целые
        ("5-10", True, "NaN"),  # меньше нуля
        ("1,555", False, "NaN"),
    ],
)
def test_field_adds_up_like_excel(text: str, integer: bool, expected: int | str | None) -> None:
    cases = json.dumps([[text, integer]])

    done = subprocess.run(
        ["node", "-e", _HARNESS, str(SCRIPT), cases], capture_output=True, text=True, timeout=30
    )

    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == [expected]
