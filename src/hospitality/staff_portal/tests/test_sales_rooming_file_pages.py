"""«Файл для Opera» в карточке группы (spec 0100 §2, #1521): без кода блока — подсказка, у
сотрудника без права на персональные данные кнопки нет, у руководителя — скачивание без кэша;
после отметок памятка «Поправить в PMS руками» и её кнопки."""

# ruff: noqa: F811

from __future__ import annotations

import html
import json
import re
from datetime import timedelta
from typing import Protocol

from httpx import AsyncClient

from hospitality.shared.db import utc_now
from hospitality.staff_portal import sales_rooming_file as view
from hospitality.staff_portal.tests.conftest import PortalHotel, submit_login
from hospitality.staff_portal.tests.test_sales_group_pages import _csv, _upload
from hospitality.staff_portal.tests.test_sales_pages import (  # noqa: F401  (фикстура)
    ACCESS,
    API,
    SAME_ORIGIN,
    _hotel,
    _member,
    _post,
    third_client,
)
from tests.conftest import fake_pms  # noqa: F401  (фикстура)


class RoomingPms(Protocol):
    """Что тест видит у Fake-адаптера фикстуры: кабинет не импортирует `integrations/`."""

    def import_rooming_list(self, content: bytes) -> dict[str, str | None]: ...


def _button(card: str, label: str) -> dict[str, object]:
    """Тело, которое пошлёт кнопка памятки с этой надписью."""
    found = re.search(rf"data-payload='([^']+)'[^>]*>{label}</button>", card)
    assert found is not None, label
    payload: dict[str, object] = json.loads(html.unescape(found[1]))
    return payload


async def test_opera_file_button_download_and_memo(
    client: AsyncClient,
    second_client: AsyncClient,
    third_client: AsyncClient,
    portal_hotel: PortalHotel,
    fake_pms: RoomingPms,
) -> None:
    manager, seller, head = client, second_client, third_client
    await _hotel(portal_hotel.tenant_id)
    await submit_login(manager, portal_hotel.login)
    people = ((seller, "Продажник", "rooms_member"), (head, "Руководитель Номеров", "rooms_head"))
    for person, name, access in people:
        user_id, login = await _member(portal_hotel.tenant_id, name)
        assert (await _post(manager, ACCESS.format(user_id), {"access": access}))[0] == 200
        await submit_login(person, login)
    start = utc_now().date() + timedelta(days=30)
    created = await seller.post(
        f"{API}/inquiries",
        json={
            "department": "rooms",
            "source": "phone",
            "summary": "Группа на конференцию",
            "rooms_count": 12,
            "check_in": start.isoformat(),
            "check_out": (start + timedelta(days=3)).isoformat(),
        },
        headers=SAME_ORIGIN,
    )
    href, path = created.json()["href"], f"{API}/inquiries/{created.json()['id']}"
    file_url = f"{href}/rooming-file"
    assert view.TITLE not in (await head.get(href)).text  # списка ещё нет — нет и блока

    first = _csv("Иванов;Иван;DBL;;;;", "Петров;Пётр;Стандарт;;;;", "Белов;Олег;TWN;;;;")
    assert (await _upload(seller, path, first))[0] == 200
    card = (await head.get(href)).text
    assert view.PROBLEMS[view._Problem.NO_BLOCK] in card and file_url not in card
    refused = await head.get(file_url)
    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "ERR-SALES-081")

    block = {"key": "opera_block", "value": "ACME0410"}
    assert (await _post(seller, f"{path}/milestones", block))[0] == 200
    card = (await seller.get(href)).text
    assert view.NO_EXPORT_PD in card and file_url not in card
    assert (await seller.get(file_url)).status_code == 403
    card = (await head.get(href)).text
    assert f'href="{file_url}"' in card and "В файле 3 гостя из 3, блок ACME0410." in card
    assert "Без кода: «Стандарт»" in card and view.TRAINING in card

    downloaded = await head.get(file_url)
    assert downloaded.status_code == 200
    assert downloaded.headers["cache-control"] == "no-store"
    assert downloaded.headers["content-disposition"].startswith("attachment")
    assert set(fake_pms.import_rooming_list(downloaded.content).values()) == {None}
    ids = re.findall(r'data-row value="([0-9a-f-]{36})"', card)
    assert await _post(head, f"{path}/rooming/pms", {"row_ids": ids, "status": "accepted"}) == (
        200,
        None,
    )
    assert view.PROBLEMS[view._Problem.NOTHING_NEW] in (await head.get(href)).text

    # Версия 2: Петров сменил даты, Белова убрали — в памятке оба, кнопки закрывают строки.
    late = f"{start + timedelta(days=1):%d.%m.%Y}"
    second = _csv("Иванов;Иван;DBL;;;;", f"Петров;Пётр;Стандарт;{late};;;")
    assert (await _upload(seller, path, second))[1]["version"] == 2
    card = (await seller.get(href)).text
    assert "Сменить даты или тип: Петров Пётр — Стандарт" in card
    assert "Убрать: Белов Олег (TWN" in card and view.REMOVED_CONFIRM in card
    for label in (view.FIXED, view.REMOVED):
        payload = _button((await seller.get(href)).text, label)
        assert await _post(seller, f"{path}/rooming/pms", payload) == (200, None)
    card = (await seller.get(href)).text
    assert view.FIXES_INTRO not in card and view.PROBLEMS[view._Problem.NOTHING_NEW] in card
