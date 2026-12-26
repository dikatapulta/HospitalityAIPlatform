"""Форма закупки (spec 0093 §4, §8) против `live`: строка под суммой, галочка контролёра при
превышении, черновик одним запросом и отказ бюджета в окне подтверждения.

Это делает только скрипт страницы (`static/budget_purchase.js`): тест сервера его не видит.
Итог — в базе: одна закупка, контролёр среди получателей. Саму отправку проверяют тесты
кабинета (`test_budgets_purchases.py`).
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import update

from hospitality.modules.budgets import api as budgets_api
from hospitality.modules.memos import api as memos_api
from hospitality.platform.budget_config import BudgetOverrun, BudgetSettings
from hospitality.platform.config import mutate_tenant_config
from hospitality.platform.models import BudgetAccess, StaffRole, TenantMembership
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import platform_session_scope, utc_now
from tests.browser.chrome import Tab
from tests.browser.live import Live
from tests.test_staff_auth import PASSWORD, create_staff_user, unique_login

pytestmark = pytest.mark.browser

FORM = "[data-purchase-form]"
LINE = "[data-purchase-line]"
# Окно подтверждения открылось (ключей нет — пароль), а отправку отверг бюджет.
REFUSED_SEND = """
const real = window.fetch;
const answer = (status, body) => Promise.resolve(new Response(JSON.stringify(body),
    {status: status, headers: {"Content-Type": "application/json"}}));
window.fetch = (url, options) => {
    if (/\\/begin$/.test(url)) return answer(200, {challenge_id: "c", options: null});
    if (/\\/complete$/.test(url)) return answer(409, {error: {code: "ERR-BUDGET-003",
        message: "Закупка превышает лимит: добавьте в получатели контролёра бюджета."}});
    return real(url, options);
};
1
"""


async def _member(live: Live, name: str, **fields: object) -> StaffContext:
    login = unique_login()
    user_id = await create_staff_user(
        login, tenant_id=live.tenant_id, role=StaffRole.STAFF, display_name=name
    )
    if fields:
        async with platform_session_scope() as session:
            await session.execute(
                update(TenantMembership).where(TenantMembership.user_id == user_id).values(**fields)
            )
    return StaffContext(
        tenant_id=live.tenant_id,
        role_key=StaffRole.STAFF,
        session_id=uuid.uuid4(),
        user_id=user_id,
        display_name=name,
        is_platform_admin=False,
        tenant_slug=live.slug,
        tenant_name=live.slug,
        login=login,
    )


def _budget_hotel(
    live: Live, name: str = "Кухня"
) -> tuple[StaffContext, StaffContext, StaffContext]:
    """Подразделение с лимитом 100 000 и распорядителем; превышение разрешает только контролёр.
    Отель у файлов набора один: название у каждого своё, а контролёр — последний, прежнему
    отметка снята — форма закупки зовёт одного."""

    async def prepare() -> tuple[StaffContext, StaffContext, StaffContext]:
        fields = {
            "memos_enabled": True,
            "budgets_enabled": True,
            "budgets": BudgetSettings(overrun=BudgetOverrun.CONTROLLER),
        }
        async with platform_session_scope() as session:
            await mutate_tenant_config(
                session, live.tenant_id, lambda config: config.model_copy(update=fields)
            )
            await session.execute(
                update(TenantMembership)
                .where(TenantMembership.tenant_id == live.tenant_id)
                .values(budget_access=None)
            )
        owner = await _member(live, "Шеф Кухни")
        signer = await _member(live, "Дана Подписант", memo_stage=1)
        controller = await _member(
            live, "Контролёр Бюджета", memo_stage=3, budget_access=BudgetAccess.CONTROLLER
        )
        kitchen = await budgets_api.create_department(controller, budgets_api.NameInput(name=name))
        await budgets_api.set_department_owners(controller, kitchen.id, [owner.user_id])
        await budgets_api.add_limit(
            controller,
            budgets_api.LimitInput(
                department_id=kitchen.id,
                period=utc_now().date(),
                amount=Decimal(100_000),
                reason="Приказ",
            ),
        )
        return owner, signer, controller

    return live.check(prepare)


def _tap(tab: Tab, selector: str) -> None:
    """Сначала — на середину экрана: у края кнопку накрывает нижняя панель разделов."""
    tab.eval(f"document.querySelector('{selector}').scrollIntoView({{block: 'center'}}); 1")
    tab.tap(selector)


def _amount(tab: Tab, text: str) -> None:
    tab.eval("document.querySelector('[name=amount]').value = ''; 1")
    tab.type("[name=amount]", text)


def _line(tab: Tab, words: str) -> None:
    tab.wait(f"document.querySelector('{LINE}').textContent.includes('{words}')")


def test_purchase_form_previews_holds_the_controller_and_saves_once(tab: Tab, live: Live) -> None:
    owner, signer, controller = _budget_hotel(live)
    home = f"{live.base}/staff/{live.slug}"
    tab.forget(live.base)
    tab.goto(f"{home}/login")
    tab.type("#login", owner.login or "")
    tab.type("#password", PASSWORD)
    tab.tap('button[type="submit"]')
    tab.wait(f'location.pathname !== "/staff/{live.slug}/login"')
    # Приложение видит новую настройку отеля не сразу — кэш конфига другого процесса.
    for _ in range(8):
        tab.goto(f"{home}/budgets/purchases/new")
        if tab.eval(f"Boolean(document.querySelector('{FORM}'))"):
            break
        tab.sleep(1)

    box = f'[data-recipient][value="{controller.user_id}"]'
    held = f"document.querySelector('{box}').checked && document.querySelector('{box}').disabled"
    tab.type("#memo-title", "Банные полотенца")
    tab.type("#memo-body", "40 штук взамен износившихся.")
    _amount(tab, "30 000,50")
    _line(tab, "Свободно сейчас")
    assert not tab.eval(held)
    _amount(tab, "130 000")
    _line(tab, "Контролёр Бюджета добавлен в получатели")
    tab.wait(held)
    # «×» на его плашке ничего не снимает: сервер добавил бы контролёра всё равно.
    tab.eval("document.querySelector('#memo-signers-chips .memo-chip-remove').click(); 1")
    tab.wait(f"{held} && document.querySelectorAll('#memo-signers-chips .chip').length === 1")
    # Сумма снова в лимите — контролёра, которого добавило превышение, форма отпускает.
    _amount(tab, "40 000")
    _line(tab, "Свободно сейчас")
    tab.wait(
        f"!document.querySelector('{box}').checked && !document.querySelector('{box}').disabled"
    )

    # Контролёра отметили сами, потом превысили и вернулись в лимит: отметка автора остаётся.
    tab.eval(f"document.querySelector('{box}').click(); 1")
    _amount(tab, "130 000")
    tab.wait(held)
    _amount(tab, "40 000")
    tab.wait(
        f"document.querySelector('{box}').checked && !document.querySelector('{box}').disabled"
    )
    tab.eval(f"document.querySelector('{box}').click(); 1")

    # Без подписанта и без суммы отправки нет; затем превышение — и двойное «Сохранить».
    _tap(tab, "[data-draft-send]")
    tab.wait("document.querySelector('[data-draft-status]').textContent.includes('подписать')")
    tab.eval(f"document.querySelector('[data-recipient][value=\"{signer.user_id}\"]').click(); 1")
    _amount(tab, "много")
    _tap(tab, "[data-draft-save]")
    tab.wait("document.querySelector('[data-draft-status]').textContent.includes('числом')")
    _amount(tab, "130 000")
    tab.wait(held)
    tab.eval("const b = document.querySelector('[data-draft-save]'); b.click(); b.click(); 1")
    tab.wait('location.pathname.endsWith("/edit")')

    # Вызов подтверждения хранит Redis, а у `live` его нет: сервер здесь — ответы страницы.
    tab.eval(REFUSED_SEND)
    _tap(tab, "[data-draft-send]")
    tab.wait("document.querySelector('[data-memo-confirm]').open")
    tab.wait("!document.querySelector('[data-confirm-password-box]').hidden")
    tab.type("#memo-confirm-password", PASSWORD)
    tab.tap("[data-confirm-password-box] button[type=submit]")
    tab.wait(
        "document.querySelector('[data-confirm-status]').textContent"
        " === 'Закупка превышает лимит: добавьте в получатели контролёра бюджета.'"
    )

    [purchase] = live.check(lambda: budgets_api.list_purchases(owner))
    assert (purchase.state, purchase.amount) == (
        budgets_api.PurchaseState.DRAFT,
        Decimal("130000.00"),
    )
    assert purchase.memo_id is not None
    memo_id = purchase.memo_id
    card = live.check(lambda: memos_api.get_memo(owner, memo_id))
    assert set(card.recipient_ids) == {signer.user_id, controller.user_id}
    assert card.body.startswith("40 штук взамен износившихся.\n\nПодразделение: Кухня\n")


def test_general_draft_sends_a_purchase_to_its_form(tab: Tab, live: Live) -> None:
    """«О закупке» в общем черновике: не распорядителю — кто оформляет и прежний шаблон."""
    person = _outsider(live)
    home = f"{live.base}/staff/{live.slug}"
    tab.forget(live.base)
    tab.goto(f"{home}/login")
    tab.type("#login", person.login or "")
    tab.type("#password", PASSWORD)
    tab.tap('button[type="submit"]')
    tab.wait(f'location.pathname !== "/staff/{live.slug}/login"')
    for _ in range(8):
        tab.goto(f"{home}/memos/new")
        if tab.eval("Boolean(document.querySelector('option[data-refuse]'))"):
            break
        tab.sleep(1)
    tab.type("#memo-body", "Мой текст")
    tab.eval(
        "const t = document.querySelector('[data-template]'); t.value = 'purchase';"
        " t.dispatchEvent(new Event('change', {bubbles: true})); 1"
    )
    tab.wait("document.querySelector('[data-draft-status]').textContent.includes('распорядитель')")
    assert tab.eval("document.querySelector('[data-template]').value") == ""
    assert tab.eval("document.querySelector('#memo-body').value") == "Мой текст"


def _outsider(live: Live) -> StaffContext:
    """Сотрудник без бюджетов в отеле, где они включены (отель прогона — один на все тесты)."""

    async def prepare() -> StaffContext:
        fields = {"memos_enabled": True, "budgets_enabled": True}
        async with platform_session_scope() as session:
            await mutate_tenant_config(
                session, live.tenant_id, lambda config: config.model_copy(update=fields)
            )
        return await _member(live, "Сотрудник Без Бюджета")

    return live.check(prepare)
