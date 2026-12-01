"""Невзятая срочная заявка на главной кабинета — раньше всего (#1223).

Проверяется: ЧП меняет строку-итог и подпись «Просрочено» (до неё главная
говорила «Хорошая смена»), открывает вкладку, где его видно, и стоит первой
строкой при восьми старых; взятое — обычная строка; чужой службе не видно
(граница `scope.allowed_category_ids` прежняя).
"""

from __future__ import annotations

import re
import subprocess
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from httpx import AsyncClient

from hospitality.modules.requests import api as requests_api
from hospitality.platform.models import StaffRole
from hospitality.shared.db import utc_now
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import home
from hospitality.staff_portal.tests.conftest import PortalHotel, store_hotel_config, submit_login
from hospitality.staff_portal.tests.test_home import (
    HOME,
    _login_as,
    _make_request,
    _metric,
    _rows,
    _tab_count,
)

SCRIPT = Path(home.__file__).parent / "static" / "home.js"
# Страница-заглушка: запомнена вкладка «Просроченные», признак срочной — аргументом.
_HARNESS = """
const fs = require("node:fs");
const vm = require("node:vm");
const urgent = process.argv[2] === "urgent";
const tabs = ["late", "new"].map((key) => ({
  dataset: { homeTab: key }, pressed: String(key === "new"),
  setAttribute(name, value) { this.pressed = value; },
}));
const panel = {
  dataset: {}, addEventListener() {},
  hasAttribute: (name) => name === "data-home-urgent" && urgent,
  querySelector: () => tabs[0],
  querySelectorAll: (selector) => (selector === ".home-tab" ? tabs : []),
};
const saved = { "staff-home-tab": "late" };
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), {
  document: { querySelector: () => panel, addEventListener() {} }, window: {},
  sessionStorage: {
    getItem: (key) => saved[key] || null, removeItem: (key) => { delete saved[key]; },
  },
});
console.log(tabs.find((tab) => tab.pressed === "true").dataset.homeTab);
"""

PRAISE = ("Хорошая смена", "укладываются в срок")


async def _make_emergency(
    tenant_id: uuid.UUID, summary: str, room: str | None = "101"
) -> requests_api.ServiceRequestRead:
    """Карточка ЧП, как её заводит ход гостя: срочная, в службе эскалаций отеля."""
    with tenant_context(tenant_id):
        categories = {category.key: category for category in await requests_api.list_categories()}
        category = categories.get("reception") or await requests_api.create_category(
            requests_api.RequestCategoryCreate(key="reception", name="Ресепшен")
        )
        return await requests_api.create_request(
            requests_api.ServiceRequestCreate(
                category_id=category.id,
                origin=requests_api.ServiceRequestOrigin.ESCALATION,
                summary=summary,
                room_number=room,
                is_urgent=True,
            )
        )


def _summary(html: str) -> tuple[str, str]:
    """Строка-итог: (тон, текст)."""
    match = re.search(r'data-summary="(\w+)">.*?<span>([^<]+)</span></p>', html, re.S)
    assert match is not None, "no summary line"
    return match.group(1), match.group(2)


def _late_foot(html: str) -> str:
    match = re.search(r'data-kpi="late".*?data-kpi-foot>([^<]+)<', html, re.S)
    assert match is not None, "no overdue card"
    return match.group(1)


def _shift_now(monkeypatch: pytest.MonkeyPatch, minutes: int) -> None:
    monkeypatch.setattr(home, "utc_now", lambda: utc_now() + timedelta(minutes=minutes))


async def test_unclaimed_emergency_replaces_the_all_good_line(
    client: AsyncClient, portal_hotel: PortalHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """До срока напоминания ЧП ещё не просрочено, но «всё в срок» — неправда."""
    await store_hotel_config(portal_hotel.tenant_id, reminder_after_minutes=30)
    await _make_request(portal_hotel.tenant_id, "полотенца", room="305")
    await _make_emergency(portal_hotel.tenant_id, "ЧП — пожар в номере")
    await submit_login(client, portal_hotel.login)

    fresh = (await client.get(HOME)).text
    assert _summary(fresh) == ("urgent", "Срочная заявка ждёт: комната 101, меньше минуты.")

    _shift_now(monkeypatch, 9)
    page = (await client.get(HOME)).text
    assert _summary(page) == ("urgent", "Срочная заявка ждёт: комната 101, 9 мин.")
    assert _metric(page, "late") == 0
    assert _late_foot(page) == "Срочных не взято: 1"
    for phrase in PRAISE:
        assert phrase not in page
    assert _rows(page) == [
        ("new all", "ЧП — пожар в номере", "new", "Новая"),
        ("new all", "полотенца", "new", "Новая"),
    ]


async def test_several_emergencies_name_the_oldest_one(
    client: AsyncClient, portal_hotel: PortalHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Сколько их и где ждут дольше всех; комнату гость мог не назвать; у отеля
    без срока ответа (карточки «Просрочено» нет) красная строка та же."""
    await store_hotel_config(portal_hotel.tenant_id, reminder_after_minutes=None)
    await _make_emergency(portal_hotel.tenant_id, "первое", room=None)
    await _make_emergency(portal_hotel.tenant_id, "второе", room="412")
    await submit_login(client, portal_hotel.login)
    _shift_now(monkeypatch, 5)
    page = (await client.get(HOME)).text
    assert _summary(page) == (
        "urgent",
        "2 срочные заявки ждут. Дольше всех — комната не указана, 5 мин.",
    )
    assert 'data-kpi="late"' not in page


async def test_fresh_emergency_is_the_first_row_among_eight_overdue(
    client: AsyncClient, portal_hotel: PortalHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Восемь просроченных занимали все строки, а открывались «Просроченные»:
    пожара, которому срок ещё не вышел, на странице не было вовсе. Срок у служб
    разный, поэтому через 9 минут уборка просрочена, а ЧП ресепшена — ещё нет."""
    await store_hotel_config(
        portal_hotel.tenant_id,
        reminder_after_minutes=30,
        reminder_minutes_by_category={"housekeeping": 5},
    )
    for index in range(home.ATTENTION_ROWS):
        await _make_request(portal_hotel.tenant_id, f"старая {index}", room=str(200 + index))
    await submit_login(client, portal_hotel.login)
    _shift_now(monkeypatch, 9)
    before = (await client.get(HOME)).text
    assert 'data-home-tab="late" aria-pressed="true"' in before
    assert "data-home-urgent" not in before

    await _make_emergency(portal_hotel.tenant_id, "ЧП — пожар в номере")
    page = (await client.get(HOME)).text
    assert _metric(page, "late") == home.ATTENTION_ROWS
    assert _summary(page) == ("urgent", "Срочная заявка ждёт: комната 101, 9 мин.")
    assert _late_foot(page) == "Дольше всех ждёт №200: 9 мин"
    # Открыта вкладка «Новые»: в ней и ЧП, и просроченные (они тоже невзятые).
    assert 'data-home-tab="new" aria-pressed="true"' in page
    assert 'data-home-tab="late" aria-pressed="false"' in page
    assert _tab_count(page, "new") == home.ATTENTION_ROWS + 1
    rows = _rows(page)
    assert rows[0] == ("new all", "ЧП — пожар в номере", "new", "Новая")
    assert rows[1] == ("late new all", "старая 0", "overdue", "Просрочена")
    # home.js по этому признаку не возвращает запомненную вкладку.
    assert "data-home-urgent" in page


async def test_claimed_emergency_is_an_ordinary_row(
    client: AsyncClient, portal_hotel: PortalHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Взяли — ждать некому: итог прежний, порядок — по времени, вкладка — по счёту."""
    await store_hotel_config(portal_hotel.tenant_id, reminder_after_minutes=30)
    await _make_request(portal_hotel.tenant_id, "полотенца", room="305")
    emergency = await _make_emergency(portal_hotel.tenant_id, "ЧП — пожар в номере")
    with tenant_context(portal_hotel.tenant_id):
        await requests_api.change_request_status(
            emergency.id, requests_api.RequestStatus.IN_PROGRESS
        )
    await submit_login(client, portal_hotel.login)
    _shift_now(monkeypatch, 9)
    page = (await client.get(HOME)).text
    assert _summary(page) == ("ok", "Просроченных заявок нет.")
    assert _late_foot(page) == "Все заявки укладываются в срок"
    assert [summary for _, summary, _, _ in _rows(page)] == ["полотенца", "ЧП — пожар в номере"]
    assert "data-home-urgent" not in page

    _shift_now(monkeypatch, 31)
    late = (await client.get(HOME)).text
    assert _summary(late) == ("warn", "1 просроченная заявка. Начните с неё.")
    assert 'data-home-tab="late" aria-pressed="true"' in late


async def test_another_service_does_not_see_the_emergency(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Граница служб прежняя: ЧП ресепшена не меняет главную хаускипинга."""
    await store_hotel_config(portal_hotel.tenant_id)
    await _make_request(portal_hotel.tenant_id, "полотенца")
    await _make_emergency(portal_hotel.tenant_id, "ЧП — пожар в номере")
    await _login_as(client, portal_hotel, StaffRole.STAFF, ("housekeeping",))
    page = (await client.get(HOME)).text
    assert _summary(page) == ("ok", "Просроченных заявок нет.")
    assert "пожар" not in page
    assert [summary for _, summary, _, _ in _rows(page)] == ["полотенца"]


@pytest.mark.parametrize(("state", "open_tab"), [("urgent", "new"), ("calm", "late")])
def test_remembered_tab_never_hides_a_waiting_emergency(state: str, open_tab: str) -> None:
    """«Взять себе» возвращает запомненную вкладку (`static/home.js`), а на
    «Просроченных» свежего ЧП нет — пока оно ждёт, открыта вкладка сервера."""
    run = subprocess.run(  # noqa: S603 — своя заглушка и свой скрипт
        ["node", "-e", _HARNESS, str(SCRIPT), state],  # noqa: S607 — node из PATH, как js_check
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert run.stdout.strip() == open_tab
