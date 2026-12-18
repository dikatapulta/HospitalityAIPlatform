"""Группа «Продаж» в кабинете (spec 0098 §6, #1515): сроки, «Загрузить список» с версиями,
отметки PMS по строкам, «Отправить службам», «Листы для служб» с «Принято» и пушем.

Путь: менеджер продаж ставит срок рукой, загружает список (CSV — тот же разбор, что .xlsx),
отмечает строку «PMS не приняла» и грузит вторую версию — карточка говорит, что изменилось.
Лист уходит хаускипингу и ресепшену: пуш на телефон хаускипинга, у хаускипинга — числа без
имён гостей, у ресепшена — список; «Принято» видно в карточке. Шаблон «Скачать шаблон»
читается тем же разбором, что загрузка.
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from hospitality.app import create_app
from hospitality.modules.sales import api as sales_api
from hospitality.platform.cabinet_sections import CabinetSection, open_sections
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.file_table import read_table
from hospitality.platform.models import StaffRole
from hospitality.platform.sales_config import SalesConfig
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.humanize import month_day_ru
from hospitality.staff_portal import sales_group, sales_sheets
from hospitality.staff_portal.tests.conftest import PortalHotel, submit_login
from hospitality.staff_portal.tests.test_memos_screens import (  # noqa: F401  (фикстура)
    RecordingPush,
    _phone,
    _pushes,
    fake_push,
)
from hospitality.staff_portal.tests.test_sales_pages import (  # noqa: F401  (фикстура)
    ACCESS,
    API,
    HOME,
    SAME_ORIGIN,
    _member,
    _post,
    third_client,
)
from tests.test_staff_auth import create_staff_user, unique_login

SHEETS = f"{HOME}/sales-sheets"
SERVICES = ("reception", "housekeeping")


@pytest.fixture
async def fourth_client() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="https://test") as c:
        yield c


async def _hotel(tenant_id: uuid.UUID) -> None:
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                sales_enabled=True,
                sales=SalesConfig(group_sheet_services=SERVICES),
            ),
        )


async def _service(tenant_id: uuid.UUID, key: str) -> tuple[uuid.UUID, str]:
    login = unique_login()
    user_id = await create_staff_user(
        login, tenant_id=tenant_id, role=StaffRole.STAFF, display_name=key, service_keys=(key,)
    )
    return user_id, login


def _csv(*rows: str) -> bytes:
    header = "Фамилия;Имя;Тип номера;Заезд;Выезд;Сосед по номеру;Примечание"
    return "\n".join((header, *rows)).encode()


async def _upload(client: AsyncClient, path: str, data: bytes) -> tuple[int, dict[str, Any]]:
    response = await client.post(
        f"{path}/rooming", files={"file": ("list.csv", data, "text/csv")}, headers=SAME_ORIGIN
    )
    return response.status_code, response.json()


def _row_id(page: str) -> str:
    start = page.index('data-row value="') + len('data-row value="')
    return page[start : start + 36]


async def test_group_card_rooming_versions_pms_marks_sheet_and_service_ack(
    client: AsyncClient,
    second_client: AsyncClient,
    third_client: AsyncClient,
    fourth_client: AsyncClient,
    portal_hotel: PortalHotel,
    fake_push: RecordingPush,
) -> None:
    manager, seller, housekeeper, reception = client, second_client, third_client, fourth_client
    tenant_id = portal_hotel.tenant_id
    await _hotel(tenant_id)
    await submit_login(manager, portal_hotel.login)
    seller_id, seller_login = await _member(tenant_id, "Продажник Групп")
    assert (await _post(manager, ACCESS.format(seller_id), {"access": "rooms_member"}))[0] == 200
    await submit_login(seller, seller_login)
    keeper_id, keeper_login = await _service(tenant_id, "housekeeping")
    await submit_login(housekeeper, keeper_login)
    _, desk_login = await _service(tenant_id, "reception")
    await submit_login(reception, desk_login)
    phone = await _phone(tenant_id, keeper_id)

    start = utc_now().date() + timedelta(days=30)
    created = await seller.post(
        f"{API}/inquiries",
        json={
            "department": "rooms",
            "source": "phone",
            "summary": "Группа на конференцию",
            "rooms_count": 12,
            "guests_count": 24,
            "check_in": start.isoformat(),
            "check_out": (start + timedelta(days=3)).isoformat(),
        },
        headers=SAME_ORIGIN,
    )
    href, path = created.json()["href"], f"{API}/inquiries/{created.json()['id']}"
    card = (await seller.get(href)).text
    assert "Придержка до" in card and sales_group.NO_ROOMING in card
    assert sales_group.TEMPLATE_FILE in card and sales_group.UPLOAD_HINT in card

    # Срок рукой; прошедшая дата — 007.
    hold = start - timedelta(days=10)
    assert await _post(seller, f"{path}/group/deadlines", {"hold": hold.isoformat()}) == (200, None)
    assert f"{hold:%d.%m.%Y}" in (await seller.get(href)).text
    past = utc_now().date() - timedelta(days=2)
    assert await _post(seller, f"{path}/group/deadlines", {"hold": past.isoformat()}) == (
        422,
        "ERR-SALES-007",
    )

    # Список: версия 1, повтор — без новой версии, не список — 004, без Origin — 403.
    first = _csv("Иванов;Иван;;;;;", "Петров;Пётр;;;;Иванов Иван;вегетарианец")
    assert await _upload(seller, path, first) == (200, {"ok": True, "version": 1, "created": True})
    assert (await _upload(seller, path, first))[1]["created"] is False
    refused = await _upload(seller, path, b"just;some;text\n1;2;3")
    assert (refused[0], refused[1]["error"]["code"]) == (422, "ERR-SALES-004")
    bare = await seller.post(f"{path}/rooming", files={"file": ("x.csv", first, "text/csv")})
    assert bare.status_code == 403
    card = (await seller.get(href)).text
    assert "Версия 1 от" in card and "Петров Пётр" in card and "вегетарианец" in card

    # Отметка PMS по строке; «не приняла» без причины — 422 до модуля.
    row = _row_id(card)
    mark = {"row_ids": [row], "status": "rejected", "reason": "Нет люкса"}
    assert await _post(seller, f"{path}/rooming/pms", mark) == (200, None)
    no_reason = {"row_ids": [row], "status": "rejected"}
    assert (await _post(seller, f"{path}/rooming/pms", no_reason))[0] == 422
    assert (
        '<span class="sales-mark">PMS не приняла</span>: Нет люкса' in (await seller.get(href)).text
    )

    # Версия 2: Петрова заменили Сидоровым — «Что изменилось».
    second = _csv("Иванов;Иван;;;;;", "Сидоров;Семён;;;;;")
    assert (await _upload(seller, path, second))[1]["version"] == 2
    card = (await seller.get(href)).text
    assert "Что изменилось против версии 1: добавлены 0, убраны 0, заменены 1" in card
    assert "Заменён: Петров Пётр → Сидоров Семён" in card

    # Лист службам: пуш хаускипингу, в карточке — кто ещё не принял.
    sheet = {"arrival_time": "14:00", "meals": "Завтрак и ужин"}
    assert await _post(seller, f"{path}/sheet", sheet) == (200, None)
    [push] = _pushes(fake_push, phone)
    assert push["body"] == sales_sheets.PUSH_NEW.format(date=month_day_ru(start))
    assert (await _post(seller, f"{path}/sheet", sheet)) == (200, None)
    assert len(_pushes(fake_push, phone)) == 1  # тот же лист — без новой версии и пуша
    card = (await seller.get(href)).text
    assert "Версия 1 отправлена" in card and "housekeeping: не принято" in card

    # «Листы для служб»: хаускипинг — числа без имён, ресепшен — список; продажник без службы — 404.
    page = (await housekeeper.get(SHEETS)).text
    assert "Лист заезда группы · версия 1" in page and "Завтрак и ужин" in page
    assert "Сидоров" not in page and sales_sheets.NEW_SHEET in page
    assert f'href="{SHEETS}"' in (await housekeeper.get(HOME)).text
    assert "Сидоров Семён" in (await reception.get(SHEETS)).text
    assert (await seller.get(SHEETS)).status_code == 404
    assert (await manager.get(SHEETS)).status_code == 200

    sheet_id = page[page.index('data-path="/') + len('data-path="/') :][:36]
    ack = f"{HOME}/api/sales-sheets/{sheet_id}/ack"
    assert await _post(housekeeper, ack, {}) == (200, None)
    assert await _post(housekeeper, ack, {}) == (200, None)  # повтор — без изменений
    assert "Принято: housekeeping" in (await seller.get(href)).text
    assert await _post(seller, ack, {}) == (404, "ERR-PLATFORM-003")  # не получатель

    # Правка листа — версия 2 со строкой «что изменилось»; прежняя версия — 409.
    assert await _post(seller, f"{path}/sheet", {**sheet, "arrival_time": "16:00"}) == (200, None)
    assert _pushes(fake_push, phone)[-1]["body"] == sales_sheets.PUSH_CHANGED.format(
        date=month_day_ru(start)
    )
    page = (await housekeeper.get(SHEETS)).text
    assert "Изменение: Время заезда 14:00 → 16:00" in page
    assert await _post(housekeeper, ack, {}) == (409, "ERR-SALES-002")


async def test_template_reads_back_and_other_kinds_have_no_group(
    client: AsyncClient, second_client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    template = await client.get(f"/staff/static/{sales_group.TEMPLATE_FILE}")
    assert template.status_code == 200
    [header] = read_table(template.content)
    assert header.cells == sales_api.TEMPLATE_HEADERS

    manager, seller = client, second_client
    await _hotel(portal_hotel.tenant_id)
    await submit_login(manager, portal_hotel.login)
    seller_id, seller_login = await _member(portal_hotel.tenant_id, "Продажник Брони")
    assert (await _post(manager, ACCESS.format(seller_id), {"access": "rooms_member"}))[0] == 200
    await submit_login(seller, seller_login)
    start = utc_now().date() + timedelta(days=10)
    created = await seller.post(
        f"{API}/inquiries",
        json={
            "department": "rooms",
            "source": "phone",
            "summary": "Два номера",
            "rooms_count": 2,
            "check_in": start.isoformat(),
            "check_out": (start + timedelta(days=1)).isoformat(),
        },
        headers=SAME_ORIGIN,
    )
    card = (await seller.get(created.json()["href"])).text
    assert sales_group.NO_ROOMING not in card and 'id="group"' not in card
    path = f"{API}/inquiries/{created.json()['id']}"
    status, body = await _upload(seller, path, _csv("Иванов;Иван;;;;;"))
    assert (status, body["error"]["code"]) == (409, "ERR-SALES-002")


def test_sheets_section_cannot_be_hidden_while_the_sheet_has_recipients() -> None:
    """«Немого раздела не бывает» (spec 0087 §3): лист ушёл службам — «Листы для служб» открыты."""
    config = TenantConfig(
        profile=HotelProfile(city="Almaty", country_code="KZ"),
        timezone="Asia/Almaty",
        default_language="ru",
        sales_enabled=True,
        sales=SalesConfig(group_sheet_services=SERVICES),
        cabinet_sections=("requests",),
    )
    assert CabinetSection.SALES_SHEETS in open_sections(config)
    no_services = config.model_copy(update={"sales": SalesConfig()})
    assert CabinetSection.SALES_SHEETS not in open_sections(no_services)
