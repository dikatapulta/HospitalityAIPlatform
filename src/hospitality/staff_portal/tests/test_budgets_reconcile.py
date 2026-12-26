"""Оплаты из учётной системы в кабинете (spec 0093 §7, §8; PR 5 серии #1317, часть 2):
«Загрузить оплаты», «Сверка», «Названия из учёта», статусы и «Куда ушли деньги» с оплатами.

Раскладку файла и правила привязки проверяют тесты порта и модуля; здесь — кто что видит и
может, слова на экранах и путь контролёра целиком.
"""

from __future__ import annotations

import re
import uuid
from decimal import Decimal

import pytest
from httpx import AsyncClient, Response

from hospitality.modules.budgets import api as budgets_api
from hospitality.platform.models import BudgetAccess
from hospitality.shared.db import session_scope
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import budgets_expenses_api, budgets_reconcile
from hospitality.staff_portal.budgets_views import hotel_today, money
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel
from hospitality.staff_portal.tests.test_budgets_purchases import (
    BUDGETS,
    Desk,
    app,
    drafted,
    make_desk,
    member_fields,
    post,
    refusal,
    shared_redis,
    stand,
)
from hospitality.staff_portal.tests.test_memos_screens import SAME_ORIGIN

__all__ = ["app", "shared_redis", "stand"]

API = f"/staff/{HOTEL_SLUG}/api/budgets"
EXPENSES = f"{API}/expenses"
RECONCILE = f"{BUDGETS}/reconcile"
HEADER = "Номер документа;Дата;Сумма;Контрагент;Назначение платежа;Подразделение;Статья"


def export_file(*lines: str) -> bytes:
    return "\n".join([HEADER, *lines]).encode()


async def upload(
    client: AsyncClient, content: bytes, headers: dict[str, str] | None = None
) -> Response:
    return await client.post(
        EXPENSES,
        files={"file": ("Оплаты.csv", content, "text/csv")},
        headers=SAME_ORIGIN if headers is None else headers,
    )


async def approved(client: AsyncClient, desk: Desk, amount: str, number: str) -> None:
    """Закупка «Кухни», одобренная подписантом, — вызовами модуля."""
    memo_id = uuid.UUID(await drafted(client, desk, amount))
    with tenant_context(desk.tenant_id):
        async with session_scope() as session:
            await budgets_api.reserve_on_send(
                session, memo_id, memo_number=number, signer_ids=[desk.signer_id]
            )
            await budgets_api.on_memo_status(session, memo_id, budgets_api.MemoOutcome.APPROVED)


async def expense_ids(desk: Desk) -> dict[str, uuid.UUID]:
    """Оплаты «Сверки» по номеру документа: и ждущие, и решённые."""
    with tenant_context(desk.tenant_id):
        found = await budgets_api.list_reconciliation(desk.controller)
    return {row.external_id: row.id for row in (*found.unassigned, *found.resolved)}


async def test_controller_loads_payments_and_resolves_what_is_left(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    desk = await make_desk(stand, portal_hotel, limit="1000")
    controller = stand["stranger"]
    day = hotel_today(desk.config).strftime("%d.%m.%Y")
    await approved(stand["author"], desk, "250.50", "СЗ-2026/7")
    await approved(stand["author"], desk, "100", "СЗ-2026/8")
    summary = (await controller.get(BUDGETS)).text
    assert "Загрузить оплаты" in summary and f'href="{RECONCILE}"' in summary
    assert budgets_reconcile.EMPTY in (await controller.get(RECONCILE)).text

    content = export_file(
        f"00014;{day};100,50;ТОО Чистота;Оплата по СЗ-2026/7;;",
        f"00015;{day};140;ТОО Чистота;СЗ-2026/8;;",
        f"00016;{day};90;ИП Ахметов;<b>Бумага</b>;Кухня (учёт);Офис",
        f"00017;{day};30;Налоговая;Налог;;",
    )
    loaded = await upload(controller, content)
    assert loaded.status_code == 200, loaded.text
    assert loaded.json() == {
        "message": (
            "Оплаты загружены: новых — 4, из них нашли свою закупку — 2, ждут сверки — 2. "
            "Оплачено полностью и закрыто закупок — 1."
        ),
        "changed": True,
        "to_review": 2,
    }
    assert (await upload(controller, content)).json() == {
        "message": budgets_expenses_api.NOTHING_NEW,
        "changed": False,
        "to_review": 0,
    }

    page = (await controller.get(RECONCILE)).text
    assert "Оплаты без записки — 2" in page
    assert "ИП Ахметов" in page and "&lt;b&gt;Бумага&lt;/b&gt;" in page
    assert "В учёте: Кухня (учёт) · Офис" in page and "Подтвердить" not in page
    assert budgets_reconcile.OVERPAID.format(amount=money(Decimal(40))) in page
    purchases = (await controller.get(f"{BUDGETS}/purchases")).text
    assert "Оплачена частично" in purchases and "<td>Оплачена</td>" in purchases

    ids = await expense_ids(desk)
    body = {"department_id": str(desk.kitchen), "article_id": None, "remember": True}
    assert (await post(controller, f"{EXPENSES}/{ids['00016']}/assign", body)).status_code == 200
    assert (await post(controller, f"{EXPENSES}/{ids['00017']}/dismiss", {})).status_code == 200
    again = await post(controller, f"{EXPENSES}/{ids['00017']}/dismiss", {})
    assert refusal(again) == (409, budgets_api.ERR_BUDGET_WRONG_STATE)
    page = (await controller.get(RECONCILE)).text
    assert "Оплаты без записки" not in page and "Решённые оплаты" in page
    assert "Не закупка" in page and page.count("Вернуть в сверку") == 2

    # «Куда ушли деньги» сходится с плитками: 250,50 + 140 (переплата) + 90.
    department = (await controller.get(f"{BUDGETS}/departments/{desk.kitchen}")).text
    spending = department.split("Куда ушли деньги")[1].split("Журнал лимитов")[0]
    assert money(Decimal("390.50")) in spending and money(Decimal(90)) in spending
    assert money(Decimal("519.50")) in department  # свободно

    # Запомненное название: следующая оплата приходит с подсказкой, решение ошибочной — назад.
    await upload(controller, export_file(f"00018;{day};15;ИП Ахметов;Бумага;Кухня (учёт);"))
    page = (await controller.get(RECONCILE)).text
    assert "По названиям из учёта это — <b>Кухня</b>" in page and "Подтвердить" in page
    ids = await expense_ids(desk)
    assert (await post(controller, f"{EXPENSES}/{ids['00018']}/confirm", {})).status_code == 200
    assert (await post(controller, f"{EXPENSES}/{ids['00016']}/reopen", {})).status_code == 200
    assert "Оплаты без записки — 1" in (await controller.get(RECONCILE)).text


async def test_names_from_accounting_live_in_settings(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    desk = await make_desk(stand, portal_hotel)
    controller = stand["stranger"]
    settings = f"{BUDGETS}/settings"
    assert budgets_reconcile.NAMES_EMPTY in (await controller.get(settings)).text
    day = hotel_today(desk.config).strftime("%d.%m.%Y")
    await upload(controller, export_file(f"00016;{day};90;ИП;Бумага;Кухня (учёт);Офис"))
    page = (await controller.get(settings)).text
    assert "«Кухня (учёт)»" in page and "«Офис»" in page and "Сопоставить" in page

    named = {
        "kind": "department",
        "source_name": "Кухня (учёт)",
        "target_id": str(desk.kitchen),
    }
    made = await post(controller, f"{API}/name-maps", named)
    assert made.status_code == 200
    page = (await controller.get(settings)).text
    assert "«Кухня (учёт)» — Кухня" in page
    # Подсказку на выключенное подразделение подтвердить нельзя — кнопки нет.
    assert "Подтвердить" in (await controller.get(RECONCILE)).text
    off = {"name": "Кухня", "is_active": False}
    await post(controller, f"{API}/departments/{desk.kitchen}", off)
    assert "Подтвердить" not in (await controller.get(RECONCILE)).text

    removed = await post(controller, f"{API}/name-maps/{made.json()['id']}/remove", {})
    assert removed.status_code == 200
    assert "«Кухня (учёт)» — Кухня" not in (await controller.get(settings)).text


@pytest.mark.parametrize("who", ["author", "boss"])
async def test_only_the_controller_reconciles(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, who: str
) -> None:
    """Распорядитель и наблюдатель: ни вкладки, ни загрузки, ни решений."""
    desk = await make_desk(stand, portal_hotel)
    await member_fields(desk.boss_id, budget_access=BudgetAccess.VIEWER)
    client = stand[who]
    day = hotel_today(desk.config).strftime("%d.%m.%Y")
    await upload(stand["stranger"], export_file(f"00016;{day};90;ИП;Бумага;;"))
    page = (await client.get(BUDGETS)).text
    assert "Загрузить оплаты" not in page and "Сверка" not in page
    assert (await client.get(RECONCILE)).status_code == 404
    not_found = (404, budgets_api.ERR_BUDGET_NOT_FOUND)
    assert refusal(await upload(client, export_file())) == not_found
    expense_id = (await expense_ids(desk))["00016"]
    for action in ("confirm", "dismiss", "reopen"):
        assert refusal(await post(client, f"{EXPENSES}/{expense_id}/{action}", {})) == not_found
    body = {"department_id": str(desk.kitchen)}
    assert refusal(await post(client, f"{EXPENSES}/{expense_id}/assign", body)) == not_found
    named = {"kind": "department", "source_name": "Кухня", "target_id": str(desk.kitchen)}
    assert refusal(await post(client, f"{API}/name-maps", named)) == not_found


async def test_refused_file_says_why_and_a_stranger_is_not_read(
    stand: dict[str, AsyncClient],
    portal_hotel: PortalHotel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await make_desk(stand, portal_hotel)
    controller = stand["stranger"]
    bad = await upload(controller, export_file("00016;вчера;90;ТОО Секрет;Бумага;;"))
    assert refusal(bad) == (422, budgets_api.ERR_BUDGET_EXPENSES_FILE)
    assert bad.json()["error"]["message"] == (
        "Файл оплат не загружен: дата, сумма или номер документа не подходят (строка 2)."
    )
    empty = await upload(controller, export_file())
    assert empty.json()["message"] == budgets_expenses_api.EMPTY_FILE
    assert empty.json()["changed"] is False
    nothing = await controller.post(
        EXPENSES,
        content=b'--b\r\nContent-Disposition: form-data; name="x"\r\n\r\ny\r\n--b--\r\n',
        headers=SAME_ORIGIN | {"content-type": "multipart/form-data; boundary=b"},
    )
    assert refusal(nothing) == (422, "ERR-PLATFORM-002")
    assert (await upload(controller, export_file(), headers={})).status_code == 403

    monkeypatch.setattr(budgets_expenses_api, "_FILE_BODY_BYTES", 100)
    large = await upload(controller, export_file() * 3)
    assert refusal(large) == (413, "ERR-FILES-001")
    assert large.json()["error"]["message"] == budgets_expenses_api.FILE_TOO_LARGE
    # Право — до чтения тела: чужому большой файл отвечает «нет», а не «велик».
    assert (await upload(stand["author"], export_file() * 3)).status_code == 404


def test_gap_words() -> None:
    def words(state: budgets_api.PurchaseState, amount: str, paid: str) -> str:
        return budgets_reconcile._gap_words(
            budgets_api.PurchaseGap(
                purchase_id=uuid.uuid4(),
                memo_number="СЗ-2027/1",
                department_id=uuid.uuid4(),
                article_id=None,
                description="Скатерти",
                state=state,
                amount=Decimal(amount),
                paid=Decimal(paid),
                approved_at=None,
            )
        )

    state = budgets_api.PurchaseState
    assert words(state.CLOSED, "600", "700") == f"Оплачено больше на {money(Decimal(100))}"
    assert words(state.PENDING, "600", "700") == f"Оплачено больше на {money(Decimal(100))}"
    assert re.match(
        "Закупка завершена, а оплачено меньше на 500", words(state.CLOSED, "600", "100")
    )
    # Деньги ушли по записке, которую потом не одобрили: ни «больше», ни «меньше» здесь не правда.
    assert re.match("Записку не одобрили, но оплачено 700", words(state.RELEASED, "600", "700"))
