"""«К оплате» и «Скачать Excel» в кабинете (spec 0093 §7, §8; PR 4 серии #1317): вкладка и
файл — контролёру и наблюдателю, распорядителю и менеджеру без отметки их нет."""

from __future__ import annotations

import uuid
from decimal import Decimal
from urllib.parse import quote

from httpx import AsyncClient

from hospitality.modules.budgets import api as budgets_api
from hospitality.platform.models import BudgetAccess
from hospitality.shared.db import session_scope
from hospitality.shared.tenancy import tenant_context
from hospitality.shared.xlsx import XLSX_CONTENT_TYPE
from hospitality.staff_portal import budgets_views
from hospitality.staff_portal.tests.conftest import PortalHotel
from hospitality.staff_portal.tests.test_budgets_purchases import (
    BUDGETS,
    Desk,
    app,
    drafted,
    make_desk,
    member_fields,
    purchase_of,
    shared_redis,
    stand,
)

__all__ = ["app", "shared_redis", "stand"]

TO_PAY = f"{BUDGETS}/to-pay"
EXPORT = f"{BUDGETS}/export"


async def _approve(desk: Desk, memo_id: str) -> None:
    """Отправка и последняя подпись — вызовами модуля: их путь в кабинете проверяет
    `test_budgets_purchases.py`."""
    with tenant_context(desk.tenant_id):
        async with session_scope() as session:
            await budgets_api.reserve_on_send(
                session, uuid.UUID(memo_id), memo_number="СЗ-2026/7", signer_ids=[desk.signer_id]
            )
            await budgets_api.on_memo_status(
                session, uuid.UUID(memo_id), budgets_api.MemoOutcome.APPROVED
            )


async def test_accountant_sees_what_to_pay_and_downloads_the_book(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    desk = await make_desk(stand, portal_hotel, limit="1000")
    author, controller, accountant = stand["author"], stand["stranger"], stand["boss"]
    await member_fields(desk.boss_id, budget_access=BudgetAccess.VIEWER)
    assert budgets_views.TO_PAY_EMPTY in (await accountant.get(TO_PAY)).text
    memo = await drafted(author, desk, "250.50")
    await _approve(desk, memo)

    for client in (accountant, controller):
        page = (await client.get(TO_PAY)).text
        assert "СЗ-2026/7" in page and "Банные полотенца" in page and "Текстиль" in page
        assert page.count(budgets_views.money(Decimal("250.50"))) == 2  # сумма и «осталось»
        assert f'href="{TO_PAY}" aria-current="page"' in page
        assert "Закупка завершена" not in page
        summary = (await client.get(BUDGETS)).text
        assert "Скачать Excel" in summary and f'href="{EXPORT}?year=' in summary
        book = await client.get(EXPORT)
        assert book.status_code == 200
        assert book.headers["content-type"] == XLSX_CONTENT_TYPE
        assert book.headers["cache-control"] == "no-store"
        assert quote("Бюджеты ") in book.headers["content-disposition"]
        assert (await client.get(EXPORT, params={"year": 2001})).status_code == 404

    # Завершили — из списка ушла, а в расходе осталась: на экране подразделения тоже.
    purchase = await purchase_of(desk, memo)
    with tenant_context(desk.tenant_id):
        await budgets_api.complete_purchase(desk.owner, purchase.id)
    assert budgets_views.TO_PAY_EMPTY in (await accountant.get(TO_PAY)).text
    department = (await accountant.get(f"{BUDGETS}/departments/{desk.kitchen}")).text
    assert budgets_views.money(Decimal("749.50")) in department  # свободно
    assert "Израсходовано 25 %" in department
    spending = department.split("Куда ушли деньги")[1].split("Журнал лимитов")[0]
    assert "Текстиль" in spending and budgets_views.money(Decimal("250.50")) in spending


async def test_owner_and_unmarked_staff_have_neither(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    await make_desk(stand, portal_hotel, limit="1000")

    for client in (stand["author"], stand["signer"]):
        assert (await client.get(TO_PAY)).status_code == 404
        assert (await client.get(EXPORT)).status_code == 404
    assert "Скачать Excel" not in (await stand["author"].get(BUDGETS)).text


def test_completion_question_says_the_money_stays_spent() -> None:
    question = budgets_views.COMPLETE_CONFIRM.format(amount="250 ₸")
    assert "куплена и оплачена" in question and "останется в расходе" in question
    assert "Свободно" not in question
