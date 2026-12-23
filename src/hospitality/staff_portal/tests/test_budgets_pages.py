"""«Бюджеты» в кабинете (spec 0093 §6, §8; PR 2 серии #1317): кто видит раздел, отметка
суперадмина в «Сотрудниках», путь контролёра — подразделение, распорядитель, статья, лимит,
перенос — и экран распорядителя.

Раздел открывает отметка или подразделение: менеджер и суперадмин без них — 404, наблюдатель
видит «Сводку» без кнопок и получает ERR-BUDGET-001 на действие, распорядитель без отметки —
сразу своё подразделение. Отметку ставит суперадмин в «Сотрудниках».
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from hospitality.app import create_app
from hospitality.modules.budgets import api as budgets_api
from hospitality.platform.budget_config import BudgetPeriod, BudgetSettings
from hospitality.platform.config import (
    HotelProfile,
    TenantConfig,
    load_tenant_config,
    store_tenant_config,
)
from hospitality.platform.models import BudgetAccess, StaffRole
from hospitality.platform.staff_actions import StaffActor
from hospitality.platform.staff_budget_access import set_budget_access
from hospitality.shared.db import platform_session_scope
from hospitality.staff_portal import budgets, budgets_views
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel, submit_login
from hospitality.staff_portal.tests.test_superadmin_pages import _superadmin_session
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура: ключ шифрования полей)
from tests.test_staff_auth import create_staff_user, unique_login
from tests.test_staff_superadmin import create_superadmin

HOME = f"/staff/{HOTEL_SLUG}"
PAGE = f"{HOME}/budgets"
SETTINGS = f"{PAGE}/settings"
API = f"{HOME}/api/budgets"
ACCESS = f"{HOME}/api/team/members/{{}}/budget-access"
SAME_ORIGIN = {"origin": "https://test"}


@pytest.fixture
async def third_client() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="https://test") as c:
        yield c


async def _hotel(tenant_id: uuid.UUID, *, enabled: bool = True) -> None:
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                memos_enabled=True,
                budgets_enabled=enabled,
                budgets=BudgetSettings(period=BudgetPeriod.MONTH),
            ),
        )


async def _member(tenant_id: uuid.UUID, role: StaffRole, name: str) -> tuple[uuid.UUID, str]:
    login = unique_login()
    user_id = await create_staff_user(login, tenant_id=tenant_id, role=role, display_name=name)
    return user_id, login


async def _grant(tenant_id: uuid.UUID, user_id: uuid.UUID, access: BudgetAccess) -> None:
    superadmin_id, _ = await create_superadmin(tenant_id, unique_login())
    actor = StaffActor(user_id=superadmin_id, display_name="Основатель", login=None)
    await set_budget_access(user_id, tenant_id, access=access, actor=actor)


async def _post(
    client: AsyncClient, path: str, payload: object
) -> tuple[int, str | None, dict[str, Any]]:
    response = await client.post(path, json=payload, headers=SAME_ORIGIN)
    body = response.json()
    error = body.get("error") if response.status_code >= 400 else None
    return response.status_code, error["code"] if error else None, body


async def test_only_a_mark_or_a_department_opens_the_section(
    client: AsyncClient,
    second_client: AsyncClient,
    third_client: AsyncClient,
    portal_hotel: PortalHotel,
) -> None:
    await _hotel(portal_hotel.tenant_id)
    controller_id, controller_login = await _member(
        portal_hotel.tenant_id, StaffRole.STAFF, "Контролёр Бюджета"
    )
    viewer_id, viewer_login = await _member(portal_hotel.tenant_id, StaffRole.SENIOR, "Бухгалтер")
    superadmin, person, manager = client, second_client, third_client
    superadmin_id = await _superadmin_session(superadmin, portal_hotel)
    await submit_login(manager, portal_hotel.login)

    # Уровень прав не даёт: менеджер без отметки раздела не видит, суперадмин — тоже.
    assert (await manager.get(PAGE)).status_code == 404
    assert f'href="{PAGE}"' not in (await manager.get(HOME)).text
    assert (await superadmin.get(PAGE)).status_code == 404
    assert (await _post(manager, f"{API}/departments", {"name": "Кухня"}))[:2] == (
        404,
        "ERR-BUDGET-001",
    )

    team_page = (await superadmin.get(f"{HOME}/team")).text
    assert budgets.TEAM_SET_CONTROLLER in team_page
    assert budgets.TEAM_SET_CONTROLLER not in (await manager.get(f"{HOME}/team")).text
    controller = {"access": "controller"}
    assert (await _post(manager, ACCESS.format(controller_id), controller))[:2] == (
        403,
        "ERR-AUTH-003",
    )
    assert (await _post(superadmin, ACCESS.format(superadmin_id), controller))[:2] == (
        409,
        "ERR-AUTH-011",
    )
    assert (await _post(superadmin, ACCESS.format(controller_id), controller))[0] == 200
    assert (await _post(superadmin, ACCESS.format(viewer_id), {"access": "viewer"}))[0] == 200
    seen = (await manager.get(f"{HOME}/team")).text
    assert "контролёр бюджета" in seen and "наблюдатель бюджета" in seen

    await submit_login(person, controller_login)
    page = (await person.get(PAGE)).text
    assert "Подразделений пока нет" in page and f'href="{SETTINGS}"' in page
    assert f'href="{PAGE}"' in (await person.get(HOME)).text

    # Наблюдатель видит «Сводку» без кнопок и «Настроек», менять не может.
    await person.post("/staff/logout")
    await submit_login(person, viewer_login)
    page = (await person.get(PAGE)).text
    assert "Сводка" in page and "Задать лимит" not in page and f'href="{SETTINGS}"' not in page
    assert (await person.get(SETTINGS)).status_code == 404
    assert (await _post(person, f"{API}/departments", {"name": "Кухня"}))[:2] == (
        404,
        "ERR-BUDGET-001",
    )

    # Снятая отметка закрывает раздел следующим же запросом; выключенный раздел — 404 всем,
    # дать доступ нельзя, снять можно.
    assert (await _post(superadmin, ACCESS.format(viewer_id), {"access": None}))[0] == 200
    assert (await person.get(PAGE)).status_code == 404
    await _hotel(portal_hotel.tenant_id, enabled=False)
    assert (await _post(superadmin, ACCESS.format(viewer_id), {"access": "viewer"}))[0] == 404
    assert (await _post(superadmin, ACCESS.format(controller_id), {"access": None}))[0] == 200


async def test_controller_keeps_directories_limits_and_transfers(
    client: AsyncClient,
    second_client: AsyncClient,
    portal_hotel: PortalHotel,
    fake_file_storage: object,
) -> None:
    await _hotel(portal_hotel.tenant_id)
    controller_id, controller_login = await _member(
        portal_hotel.tenant_id, StaffRole.STAFF, "Контролёр"
    )
    owner_id, owner_login = await _member(portal_hotel.tenant_id, StaffRole.SENIOR, "Шеф Кухни")
    await _grant(portal_hotel.tenant_id, controller_id, BudgetAccess.CONTROLLER)
    await submit_login(client, controller_login)

    status, _, kitchen = await _post(client, f"{API}/departments", {"name": "Кухня"})
    assert status == 200
    assert (await _post(client, f"{API}/departments", {"name": "Кухня"}))[:2] == (
        422,
        "ERR-PLATFORM-002",
    )
    _, _, rooms = await _post(client, f"{API}/departments", {"name": "Номерной фонд"})
    owners = f"{API}/departments/{kitchen['id']}/owners"
    assert (await _post(client, owners, {"owner_ids": [str(owner_id)]}))[0] == 200
    assert (await _post(client, f"{API}/articles", {"name": "Продукты"}))[0] == 200
    settings_page = (await client.get(SETTINGS)).text
    assert "Шеф Кухни" in settings_page and "Продукты" in settings_page
    assert "Период — месяц" in settings_page

    today = budgets_views.hotel_today(await _config(portal_hotel.tenant_id))
    limit = {
        "department_id": kitchen["id"],
        "period": today.isoformat(),
        "amount": "500000",
        "reason": "Приказ № 1",
    }
    assert (await _post(client, f"{API}/limits", limit))[0] == 200
    assert (await _post(client, f"{API}/limits", limit | {"amount": "0"}))[:2] == (
        422,
        "ERR-PLATFORM-002",
    )
    transfer = {
        "from_department_id": kitchen["id"],
        "to_department_id": rooms["id"],
        "period": today.isoformat(),
        "amount": "125000.50",
        "reason": "Перераспределение",
    }
    assert (await _post(client, f"{API}/transfers", transfer))[0] == 200

    summary = (await client.get(PAGE)).text
    assert budgets_views.money(Decimal("374999.50")) in summary
    assert budgets_views.money(Decimal("125000.50")) in summary
    department = (await client.get(f"{PAGE}/departments/{kitchen['id']}")).text
    assert "Приказ № 1" in department and "Перенос в «Номерной фонд»" in department

    # Лимит сняли до нуля строкой с минусом: экран не говорит «ещё не задан».
    page = (await client.get(f"{PAGE}/departments/{rooms['id']}")).text
    assert "ещё не задан" not in page and budgets_views.EXHAUSTED not in page
    undo = limit | {"department_id": rooms["id"], "amount": "-125000.50", "reason": "Возврат"}
    assert (await _post(client, f"{API}/limits", undo))[0] == 200
    page = (await client.get(f"{PAGE}/departments/{rooms['id']}")).text
    assert budgets_views.EXHAUSTED in page and "ещё не задан" not in page

    # Выключенному подразделению лимит не задают.
    rename = {"name": "Номерной фонд", "is_active": False}
    assert (await _post(client, f"{API}/departments/{rooms['id']}", rename))[0] == 200
    assert (await _post(client, f"{API}/limits", limit | {"department_id": rooms["id"]}))[:2] == (
        409,
        "ERR-BUDGET-002",
    )

    # Распорядитель без отметки сразу видит своё подразделение, чужое — 404, действий — нет.
    await second_client.post("/staff/logout")
    await submit_login(second_client, owner_login)
    page = (await second_client.get(PAGE)).text
    assert "Кухня" in page and budgets_views.LIMIT_SINCE_YEAR in page
    assert budgets_views.money(Decimal("374999.50")) in page
    assert (await second_client.get(f"{PAGE}/departments/{rooms['id']}")).status_code == 404
    assert (await second_client.get(SETTINGS)).status_code == 404
    assert (await _post(second_client, f"{API}/limits", limit))[:2] == (404, "ERR-BUDGET-001")


async def _config(tenant_id: uuid.UUID) -> TenantConfig:
    async with platform_session_scope() as session:
        return await load_tenant_config(session, tenant_id)


def test_period_labels_and_choices() -> None:
    assert budgets_views.period_label(date(2026, 12, 1), BudgetPeriod.MONTH) == "декабрь 2026"
    assert budgets_views.period_label(date(2026, 10, 1), BudgetPeriod.QUARTER) == "IV квартал 2026"
    assert budgets_views.period_label(date(2027, 1, 1), BudgetPeriod.YEAR) == "2027 год"
    choices = budgets_views.period_choices(date(2026, 12, 23), BudgetPeriod.QUARTER)
    assert len(choices) == 8
    assert [choice["value"] for choice in choices if choice["selected"]] == ["2026-10-01"]
    assert budgets_views.money(Decimal("-1500.5")) == "−1\u202f500,50\u00a0₸"


def test_notice_by_threshold() -> None:
    def numbers(limit: str, committed: str) -> budgets_api.BudgetNumbers:
        spent = Decimal(committed)
        return budgets_api.BudgetNumbers(
            department_id=uuid.uuid4(),
            period_start=date(2026, 12, 1),
            scope_start=date(2026, 1, 1),
            limit=Decimal(limit),
            committed=spent,
            paid=Decimal(0),
            free=Decimal(limit) - spent,
            spent_percent=None if Decimal(limit) <= 0 else int(spent * 100 // Decimal(limit)),
        )

    thresholds = (80, 100)
    assert budgets_views.notice(numbers("0", "0"), thresholds, "декабрь 2026", limit_set=False) == (
        "Лимит на декабрь 2026 ещё не задан."
    )
    # Лимит задали, а потом сняли или перенесли до нуля — он не «ещё не задан».
    assert budgets_views.notice(numbers("0", "50"), thresholds, "", limit_set=True) == (
        budgets_views.EXHAUSTED
    )
    assert budgets_views.notice(numbers("100", "50"), thresholds, "", limit_set=True) is None
    assert budgets_views.notice(numbers("100", "85"), thresholds, "", limit_set=True) == (
        "Бюджет подходит к концу: израсходовано 85 %."
    )
    assert (
        budgets_views.notice(numbers("100", "120"), thresholds, "", limit_set=True)
        == budgets_views.EXHAUSTED
    )
