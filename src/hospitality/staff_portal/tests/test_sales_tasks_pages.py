"""«Мои дела», «Дела» карточки и «Обзор» в кабинете (spec 0098 §8, #1514): поставить задачу к
запросу, увидеть её во вкладке и в карточке, «Ответил клиенту», «Готово»; другому без `assign` —
403, срок в прошлом — 422. «Обзор» — только с `finance`, «План на месяц» — с `settings`,
«Скачать Excel» — файл без описаний запросов и строка журнала."""

# ruff: noqa: F811

from __future__ import annotations

import re
import uuid
from datetime import timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from httpx import AsyncClient
from sqlalchemy import select

from hospitality.modules.sales import api as sales_api
from hospitality.platform.models import StaffAction, StaffActionLog
from hospitality.platform.staff_actions import StaffActor
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import sales_overview_view, sales_tasks_view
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

TEXT = "Перезвонить про трансфер из аэропорта"


async def test_task_from_card_first_reply_and_done(
    client: AsyncClient, second_client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    seller_id, seller_login = await _member(portal_hotel.tenant_id, "Продажник Номеров")
    manager, seller = client, second_client
    await submit_login(manager, portal_hotel.login)
    for user_id, key in ((seller_id, "rooms_member"), (portal_hotel.user_id, "rooms_head")):
        assert (await _post(manager, ACCESS.format(user_id), {"access": key}))[0] == 200
    await submit_login(seller, seller_login)
    today = utc_now().astimezone(ZoneInfo("Asia/Almaty")).date()

    page = await seller.get(f"{SALES}/tasks")
    assert page.status_code == 200
    assert "Мои дела" in page.text and sales_tasks_view.EMPTY_TASKS in page.text

    inquiry = {"department": "rooms", "source": "phone", "summary": "3 номера", "rooms_count": 3}
    created = await seller.post(f"{API}/inquiries", json=inquiry, headers=SAME_ORIGIN)
    inquiry_id, card_href = created.json()["id"], created.json()["href"]
    card = (await seller.get(card_href)).text
    assert "Ответил клиенту" in card and sales_tasks_view.FIRST_REPLY_HINT in card

    task = {"text": TEXT, "due_on": today.isoformat(), "due_time": None, "inquiry_id": inquiry_id}
    assert await _post(seller, f"{API}/tasks", task) == (200, None)
    other = {**task, "assignee_user_id": str(portal_hotel.user_id)}
    assert await _post(seller, f"{API}/tasks", other) == (403, "ERR-SALES-006")
    past = {**task, "due_on": (today - timedelta(days=1)).isoformat()}
    assert await _post(seller, f"{API}/tasks", past) == (422, "ERR-SALES-007")

    tasks_page = (await seller.get(f"{SALES}/tasks")).text
    assert TEXT in tasks_page and "П-1" in tasks_page
    card = (await seller.get(card_href)).text
    assert TEXT in card
    path = f"{API}/inquiries/{inquiry_id}/first-reply"
    assert await _post(seller, path, {}) == (200, None)
    assert await _post(seller, path, {}) == (200, None)  # повтор
    card = (await seller.get(card_href)).text
    assert "Первый ответ:" in card and "Ответил клиенту" not in card

    (task_id,) = re.findall(r'data-path="/tasks/([0-9a-f-]+)/done"', tasks_page)
    assert await _post(seller, f"{API}/tasks/{task_id}/done", {}) == (200, None)
    assert sales_tasks_view.EMPTY_TASKS in (await seller.get(f"{SALES}/tasks")).text
    # Руководитель видит вкладку и форму с «Кому».
    head_page = (await manager.get(f"{SALES}/tasks")).text
    assert "Кому" in head_page and "Продажник Номеров" in head_page


async def test_overview_plan_and_file(
    client: AsyncClient, second_client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    seller_id, seller_login = await _member(portal_hotel.tenant_id, "Продажник Номеров")
    head, seller = client, second_client
    await submit_login(head, portal_hotel.login)
    for user_id, key in ((seller_id, "rooms_member"), (portal_hotel.user_id, "rooms_head")):
        assert (await _post(head, ACCESS.format(user_id), {"access": key}))[0] == 200
    await submit_login(seller, seller_login)
    month = utc_now().astimezone(ZoneInfo("Asia/Almaty")).date().replace(day=1)
    inquiry = {"department": "rooms", "source": "phone", "summary": "3 номера", "rooms_count": 3}
    assert (await seller.post(f"{API}/inquiries", json=inquiry, headers=SAME_ORIGIN)).is_success

    # Сотрудник без `finance` вкладки не видит, страница — 404.
    assert 'href="' + f'{SALES}/overview"' not in (await seller.get(SALES)).text
    assert (await seller.get(f"{SALES}/overview")).status_code == 404
    page = await head.get(f"{SALES}/overview?month={month:%Y-%m}")
    assert page.status_code == 200
    for text in (
        sales_overview_view.Q_IN_WORK,
        sales_overview_view.Q_NOT_ANSWERED,
        sales_overview_view.Q_MONEY,
        sales_overview_view.Q_RISK,
        sales_overview_view.DELIVERED_NONE,
        sales_overview_view.NO_PLAN,
        "Сотрудники",
        "План на месяц",
        sales_overview_view.NO_RISK.format(days=7),
    ):
        assert text in page.text, text

    plan = {
        "user_id": str(seller_id),
        "department": "rooms",
        "month": month.isoformat(),
        "amount": "2500000",
    }
    assert await _post(seller, f"{API}/targets", plan) == (403, "ERR-SALES-006")
    assert await _post(head, f"{API}/targets", plan) == (200, None)
    page = await head.get(f"{SALES}/overview?month={month:%Y-%m}")
    assert "Продажник Номеров" in page.text and "2\u202f500\u202f000" in page.text

    file = await head.get(f"{SALES}/overview.csv?department=rooms&month={month:%Y-%m}")
    assert file.status_code == 200
    assert file.headers["content-type"].startswith("text/csv")
    text = file.content.decode("utf-8-sig")
    assert "Подтверждено" in text and "П-1" in text and "3 номера" not in text
    assert (await seller.get(f"{SALES}/overview.csv")).status_code == 404
    with tenant_context(portal_hotel.tenant_id):
        async with session_scope() as session:
            exported = await session.scalar(
                select(StaffActionLog.rows_count).where(
                    StaffActionLog.action == StaffAction.SALES_EXPORT_FINANCE
                )
            )
    assert exported == 1


def test_assignees_come_only_from_departments_the_author_assigns() -> None:
    """«Кому» в «Моих делах»: руководитель номеров, работающий и в залах, назначает только
    сотрудникам номеров — сотрудник залов получил бы отказ (docs/later, PR #1650)."""
    marks = sales_api.SalesAccess.from_marks
    author = sales_api.SalesActor(
        staff=StaffActor(user_id=uuid.uuid4(), display_name="Руководитель"),
        access=marks(["rooms:head", "events:member"]),
    )
    members = [
        SimpleNamespace(user_id=uuid.uuid4(), display_name=name, sales_access=marks([mark]))
        for name, mark in (("Номера", "rooms:member"), ("Залы", "events:member"))
    ]
    assignees = sales_tasks_view._assignees(author, members, None)
    assert [item["label"] for item in assignees] == ["Номера"]
