"""«Отель и рынок» и «Загрузить отчёт о рынке» на «Обзоре» (spec 0100 §8, #1525): форма —
руководителю отдела номеров, файл уходит multipart, блок — с отчётом за месяц и плашкой учебного
режима; неразобранный файл — 422 с причиной, сотрудник без `settings` — 403."""

# ruff: noqa: F811

from __future__ import annotations

import pytest
from httpx import AsyncClient

from hospitality.staff_portal import sales_market_view
from hospitality.staff_portal.tests.conftest import PortalHotel, submit_login
from hospitality.staff_portal.tests.test_sales_pages import (
    ACCESS,
    API,
    SALES,
    SAME_ORIGIN,
    _hotel,
    _member,
    _post,
)
from tests.conftest import market_report  # noqa: F401  (фикстура для pytest)

FILE = (
    b"period_start,period_end,currency,hotel_occupancy,hotel_adr,hotel_revpar,"
    b"market_occupancy,market_adr,market_revpar\n"
    b"2026-11-01,2026-11-30,KZT,72.5,45000,32625,68,42000,28560\n"
)
NOVEMBER = f"{SALES}/overview?department=rooms&month=2026-11"


async def _upload(client: AsyncClient, data: bytes) -> tuple[int, dict[str, object]]:
    response = await client.post(
        f"{API}/market-report",
        files={"file": ("report.csv", data, "text/csv")},
        headers=SAME_ORIGIN,
    )
    return response.status_code, response.json()


@pytest.mark.usefixtures("market_report")
async def test_head_uploads_report_and_overview_shows_block(
    client: AsyncClient, second_client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    seller_id, seller_login = await _member(portal_hotel.tenant_id, "Продажник Номеров")
    head, seller = client, second_client
    await submit_login(head, portal_hotel.login)
    for user_id, key in ((seller_id, "rooms_member"), (portal_hotel.user_id, "rooms_head")):
        assert (await _post(head, ACCESS.format(user_id), {"access": key}))[0] == 200
    await submit_login(seller, seller_login)

    page = (await head.get(NOVEMBER)).text
    assert sales_market_view.UPLOAD in page and sales_market_view.TRAINING_UPLOAD in page
    assert sales_market_view.TITLE not in page  # отчёта нет — блока нет

    assert (await _upload(seller, FILE))[0] == 403
    status, body = await _upload(head, b"not,a\nreport,file\n")
    error = body["error"]
    assert isinstance(error, dict)
    assert status == 422 and error["code"] == "ERR-SALES-060" and error["details"]
    assert (await _upload(head, FILE)) == (200, {"ok": True})

    page = (await head.get(NOVEMBER)).text
    assert sales_market_view.TITLE in page and sales_market_view.TRAINING_BLOCK in page
    for text in (
        "72,5\u00a0%",
        "45\u202f000\u00a0₸",
        "106,6",
        "114,2",
        "1 ноября — 30 ноября 2026",
    ):
        assert text in page, text


async def test_switch_off_no_form_and_upload_404(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    await submit_login(client, portal_hotel.login)
    access = {"access": "rooms_head"}
    assert (await _post(client, ACCESS.format(portal_hotel.user_id), access))[0] == 200
    assert sales_market_view.UPLOAD not in (await client.get(NOVEMBER)).text
    status, body = await _upload(client, FILE)
    error = body["error"]
    assert isinstance(error, dict)
    assert status == 404 and error["code"] == "ERR-SALES-001"
