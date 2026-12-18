"""«Мои дела» и «Дела» карточки в кабинете (spec 0098 §8, #1514): поставить задачу к запросу,
увидеть её во вкладке и в карточке, «Ответил клиенту», «Готово»; другому без `assign` — 403,
срок в прошлом — 422."""

# ruff: noqa: F811

from __future__ import annotations

import re
from datetime import timedelta
from zoneinfo import ZoneInfo

from httpx import AsyncClient

from hospitality.shared.db import utc_now
from hospitality.staff_portal import sales_tasks_view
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
