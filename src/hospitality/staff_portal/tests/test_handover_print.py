"""Печать передачи смены (spec 0103 §8, #1563): бланк обоих видов без полей ввода, плашки,
подвал «Редакция · код · напечатано», отметки подписей, «Исправление к передаче», пустой бланк
и лист хвостов. Помещается ли лист на страницу, проверяют снимком PDF в PR: браузера в CI нет.
Банки, суммы и имена — выдуманные."""

# ruff: noqa: F811

from __future__ import annotations

import json
import re
import subprocess
import uuid
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient

from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import StaffRole
from hospitality.shared.db import platform_session_scope
from hospitality.staff_portal.rendering import STATIC_ASSETS
from hospitality.staff_portal.tests.conftest import PortalHotel, submit_login
from hospitality.staff_portal.tests.test_handover_cash import (
    API,
    NBSP,
    PAGE,
    SHIFT,
    _configure,
    _handover_id,
    _post,
    _sign_in,
)
from hospitality.staff_portal.tests.test_handover_signatures import _desk, _sign
from hospitality.staff_portal.tests.test_memos_screens import (  # noqa: F401  (фикстура)
    shared_redis,
)
from tests.test_staff_auth import PASSWORD

SCRIPT = Path(__file__).resolve().parents[1] / "static" / "handover_print.js"
NOT_SIGNED = "не подписал(а) в программе"


async def _settings(tenant_id: uuid.UUID, **handover: Any) -> None:
    config = TenantConfig.model_validate(
        {
            "profile": HotelProfile(city="Almaty", country_code="KZ"),
            "timezone": "Asia/Almaty",
            "default_language": "ru",
            "shift_handover": {"enabled": True, "banks": ("Банк Альфа", "Банк Бета"), **handover},
        }
    )
    async with platform_session_scope() as session:
        await store_tenant_config(session, tenant_id, config)


async def _open(client: AsyncClient, values: dict[str, str]) -> tuple[str, str]:
    """Открыть смену и вписать поля; адреса действий и листа."""
    handover_id = _handover_id((await client.get(PAGE, params=SHIFT)).text)
    api = f"{API}/{handover_id}"
    for name, value in values.items():
        status, view = await _post(client, f"{api}/fields", {"name": name, "value": value})
        assert status == 200, view
    return api, f"{PAGE}/{handover_id}/print"


async def _sheet(client: AsyncClient, address: str) -> str:
    response = await client.get(address)
    assert response.status_code == 200
    return re.sub(r"\s+", " ", response.text.replace(NBSP, "~"))


async def test_mismatch_sheet_is_text_with_plate_until_frozen_and_code_after(
    client: AsyncClient, portal_hotel: PortalHotel, shared_redis: object
) -> None:
    await _configure(portal_hotel.tenant_id)
    await _sign_in(client, portal_hotel, StaffRole.STAFF)
    api, address = await _open(
        client,
        {
            "kind": "mismatch",
            "pms.Банк Альфа": "1500",
            "terminal.Банк Альфа": "1000",
            "refund_card": "400",
            "other": "100",
            "note": "Парковка — чек приложен",
            "x_cash": "1000",
            "count.500": "1",
            "coins": "0,50",
            "out.1": "Алия Сдающая",
        },
    )
    draft = await _sheet(client, address)
    assert "ЧЕРНОВИК — не подписывать" in draft and "ПРОБНЫЙ" in draft
    assert "Редакция 1 · черновик · напечатано" in draft

    await _post(client, f"{api}/freeze")
    sheet = await _sheet(client, address)
    paper = sheet[sheet.index("<article") : sheet.index("</article>")]
    assert "<input" not in paper and "<textarea" not in paper and "<select" not in paper
    assert "ЧЕРНОВИК" not in paper and "ПРОБНЫЙ" in paper
    for text in (
        "ОПЕРА И X-ОТЧЁТ",
        "1~500,00",
        "400,00~тг",
        "100,00~тг",
        "✓ сходится с учётом возврата",
        "✗ недостача −499,50~тг к X-отчёту",
        "Парковка — чек приложен",
        "Алия Сдающая",
        # Незаполненный возврат — нулём, как на ручном бланке (#469), а не пустой клеткой.
        "0,00~тг",
        "строка «Наличные»",
    ):
        assert text in paper, text
    assert '<td class="hp-count-total is-grand">500,50</td>' in paper  # тиыны не отрезаны
    assert re.search(
        r"Редакция 1 · код [0-9a-f]{8} · напечатано \d\d:\d\d \d\d\.\d\d\.\d{4}", paper
    )
    assert "в программе" not in paper  # подписей в программе у отеля нет

    page = (await client.get(PAGE, params=SHIFT)).text
    assert f'href="{address}?auto=1">Печать</a>' in page
    assert f'data-print-href="{address}?auto=1"' in page
    assert f"{PAGE}/print/blank?kind=mismatch" in page


async def test_match_sheet_marks_signatures_only_when_the_shift_is_closed(
    client: AsyncClient, portal_hotel: PortalHotel, shared_redis: object
) -> None:
    await _settings(portal_hotel.tenant_id, signatures_enabled=True, trial=False)
    out_login, out_id = await _desk(portal_hotel, "Алия Сдающая")
    in_login, in_id = await _desk(portal_hotel, "Берик Принимающий")
    _, late_id = await _desk(portal_hotel, "Вера Опоздавшая")
    await submit_login(client, out_login)
    api, address = await _open(
        client,
        {
            "terminal.Банк Бета": "268450",
            "out.1": str(out_id),
            "in.1": str(in_id),
            "in.2": str(late_id),
        },
    )
    await _post(client, f"{api}/freeze")
    # Лист печатают сразу после фиксации: подписи впереди, на бумаге — только место для них.
    sheet = await _sheet(client, address)
    assert "БЕЗНАЛИЧНЫЕ" in sheet and "268~450,00~тг" in sheet and "ОПЕРА И X-ОТЧЁТ" not in sheet
    assert "Вера Опоздавшая" in sheet and "в программе" not in sheet
    assert "ПРОБНЫЙ" not in sheet

    assert (await _sign(client, api, 1))[0] == 200
    client.cookies.clear()
    await submit_login(client, in_login)
    assert await _sign(client, api, 1, "Сейф не пересчитан") == (200, {"status": "closed"})
    closed = await _sheet(client, address)
    assert closed.count("✓ в программе") == 2 and closed.count(NOT_SIGNED) == 1
    assert "Принял(а) с замечанием — Берик Принимающий: «Сейф не пересчитан»" in closed


async def test_correction_sheet_names_what_changed_and_keeps_the_signed_blank(
    client: AsyncClient, portal_hotel: PortalHotel, shared_redis: object
) -> None:
    await _configure(portal_hotel.tenant_id)
    await submit_login(client, portal_hotel.login)  # менеджер
    api, address = await _open(client, {"terminal.Банк Бета": "10", "coins": "5"})
    await _post(client, f"{api}/freeze")
    await _post(client, f"{api}/signed-on-paper")
    intent = {"intent": {"kind": "correct", "reason": "Сумма Бета с чека другая"}}
    _, begun = await _post(client, f"{api}/begin", intent)
    answer = {**intent, "challenge_id": begun["challenge_id"], "password": PASSWORD}
    assert (await _post(client, f"{api}/complete", answer))[0] == 200
    await _post(client, f"{api}/fields", {"name": "terminal.Банк Бета", "value": "12"})
    assert "ЧЕРНОВИК — не подписывать" in await _sheet(client, address)
    await _post(client, f"{api}/freeze")

    sheet = await _sheet(client, address)
    paper = sheet[sheet.index("<article") : sheet.index("</article>")]
    assert "ИСПРАВЛЕНИЕ К ПЕРЕДАЧЕ СМЕНЫ" in paper and "Сумма Бета с чека другая" in paper
    row = '<th scope="row">{}</th><td class="num">10,00~тг</td><td class="num">12,00~тг</td>'
    assert row.format("X-отчёт терминала — Банк Бета") in paper
    assert row.format("Итого безналичные") in paper
    assert "Монеты" not in paper and "Банк Альфа" not in paper  # не изменилось — на листе нет
    assert "подтвердил(а) в программе" in paper and "на бланке редакции 1" in paper
    assert "ЧЕРНОВИК" not in paper

    # Подписанный бланк печатается и после исправления — с прежней суммой.
    signed = await _sheet(client, f"{address}?revision=1")
    assert "БЕЗНАЛИЧНЫЕ" in signed and "10,00~тг" in signed and "12,00~тг" not in signed
    assert "Исправление · редакция 2" in signed
    assert (await client.get(f"{address}?revision=3")).status_code == 404


async def test_blank_and_tail_list(
    client: AsyncClient, portal_hotel: PortalHotel, shared_redis: object
) -> None:
    await _configure(portal_hotel.tenant_id)
    await _sign_in(client, portal_hotel, StaffRole.STAFF)
    blank = await _sheet(client, f"{PAGE}/print/blank?kind=mismatch")
    paper = blank[blank.index("<article") : blank.index("</article>")]
    assert "ОПЕРА И X-ОТЧЁТ" in paper and "Банк Альфа" in paper and "20~000" in paper
    assert "0,00" not in paper and "ЧЕРНОВИК" not in paper  # клетки ждут ручки
    assert "Пустой бланк · напечатано" in paper
    assert "БЕЗНАЛИЧНЫЕ" in await _sheet(client, f"{PAGE}/print/blank")
    assert (await client.get(f"{PAGE}/print/blank?kind=other")).status_code == 422

    assert "Открытых хвостов нет." in await _sheet(client, f"{PAGE}/print/tails")
    for rooms, text in (("1201", "Оплатит утром"), ("305", "Депозит за мини-бар"), ("7", "Долг")):
        tail = {"rooms": rooms, "kind": "pay_later", "amount": "1500", "currency": "", "text": text}
        status, saved = await _post(client, f"{API}/tails", tail)
        assert status == 200, saved
    await _post(client, f"{API}/tails/{saved['id']}/close", {"outcome": "paid"})
    tails = await _sheet(client, f"{PAGE}/print/tails")
    assert tails.index("Депозит за мини-бар") < tails.index("Оплатит утром")  # 305 до 1201
    assert "Долг" not in tails  # закрытых на листе нет
    assert "Итого открыто: 3~000,00~KZT" in tails and "Лист хвостов · открытых: 2" in tails
    assert (
        f'href="{PAGE}/print/tails?auto=1"'
        in (await client.get(PAGE, params={"tab": "tails"})).text
    )


async def test_print_is_for_the_section_only(
    client: AsyncClient, portal_hotel: PortalHotel, shared_redis: object
) -> None:
    unknown = f"{PAGE}/{uuid.uuid4()}/print"
    addresses = (unknown, f"{PAGE}/print/blank", f"{PAGE}/print/tails")
    await _configure(portal_hotel.tenant_id)
    assert (await client.get(unknown)).status_code == 303  # без входа — на вход отеля
    await _sign_in(client, portal_hotel, StaffRole.STAFF, services=("housekeeping",))
    for address in addresses:
        assert (await client.get(address)).status_code == 403
    client.cookies.clear()
    await submit_login(client, portal_hotel.login)
    assert (await client.get(unknown)).status_code == 404
    await _configure(portal_hotel.tenant_id, enabled=False)
    for address in addresses:
        assert (await client.get(address)).status_code == 404


def test_print_page_is_named_and_does_not_touch_other_pages() -> None:
    """Канон листа записки: именованная страница на body, поля нулевые; глобального `@page`,
    как в стилях демо, здесь нет — оно меняло бы печать всего кабинета."""
    css = str(STATIC_ASSETS["handover_print.css"].content)
    assert "body:has(.hp-paper) { page: handover; }" in css
    assert re.findall(r"@page[^{]*\{", css) == ["@page handover {"]
    assert "@page handover { size: A4 portrait; margin: 0; }" in css
    assert "box-decoration-break: clone" in css


_HARNESS = """
const vm = require("node:vm");
const sheet = {
  offsetWidth: 420, offsetHeight: 2 * Number(process.argv[3]), style: {},
};
const out = { prints: 0, address: null };
let onload = () => {};
const window = {
  location: { href: process.argv[2] },
  history: { replaceState: (state, title, url) => { out.address = url; } },
  addEventListener: (type, run) => { onload = run; },
  print: () => { out.prints += 1; },
};
vm.runInNewContext(require("node:fs").readFileSync(process.argv[1], "utf8"), {
  window, URL, document: { querySelectorAll: () => [sheet] },
});
onload();
console.log(JSON.stringify({ ...out, zoom: sheet.style.zoom || null }));
"""


@pytest.mark.parametrize(
    ("query", "height_mm", "expected"),
    [
        (
            "?revision=1&auto=1",
            280,
            {"prints": 1, "address": "https://t/p?revision=1", "zoom": None},
        ),
        ("?revision=1", 280, {"prints": 0, "address": None, "zoom": None}),
        # Банков и номиналов больше обычного: лист длиннее страницы ужимается целиком.
        ("", 350, {"prints": 0, "address": None, "zoom": "0.820"}),
    ],
)
def test_script_prints_once_by_the_mark_and_fits_a_long_blank(
    query: str, height_mm: int, expected: dict[str, object]
) -> None:
    done = subprocess.run(
        ["node", "-e", _HARNESS, str(SCRIPT), f"https://t/p{query}", str(height_mm)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == expected
