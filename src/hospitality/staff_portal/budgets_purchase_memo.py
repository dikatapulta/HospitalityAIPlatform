"""Закупка и её служебная записка: одно действие — одна транзакция (spec 0093 §4, ADR-027 §3).

Модули `memos` и `budgets` друг друга не знают, связывает их кабинет — функциями, которые
записка выполняет в своей транзакции (`memos_api.StepHook`, `DraftHook`, `CopyHook`):

- `follow_step` — отправка занимает сумму (`reserve_on_send`), последняя подпись её держит,
  отказ, «на переделку» и отзыв освобождают (`on_memo_status`). Отказ бюджета откатывает и
  отправку: записка с номером, но без занятой суммы, невозможна;
- `keep_purchase_text` — общий черновик записки закупку не правит: под текстом стоят подписи,
  и подразделение, статья и сумма в нём обязаны совпадать с закупкой;
- `copy_fields` — «Создать новую на основе этой» переносит поля закупки.

Функции идут и у отеля, выключившего раздел: занятая раньше сумма обязана освободиться.
Здесь же — полоса бюджета в карточке записки (`card_strip`, §8) и шаблон «О закупке» в общем
черновике (`template_options`): у отеля с бюджетами он ведёт на форму закупки.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.budgets import api as budgets_api
from hospitality.modules.budgets.api import period_label
from hospitality.modules.memos import api as memos_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.memo_config import PURCHASE_TEMPLATE_KEY
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import session_scope
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.staff_portal import budgets
from hospitality.staff_portal.budgets_views import money
from hospitality.staff_portal.memos import card_href

Status = memos_api.MemoStatus

NOT_AN_OWNER: Final = "Закупку оформляет распорядитель бюджета вашего подразделения."
ONLY_FORM: Final = (
    "Закупку оформляют в разделе «Бюджеты» — кнопка «Новая закупка»: там указывают сумму."
)
STRIP: Final = (
    "Бюджет: {department}, {period}. Лимит {limit} · занято {committed} · эта закупка {amount} "
    "· останется {free}."
)
STRIP_OVER: Final = "Эта закупка выводит подразделение «{department}» за лимит на {over}."
STRIP_OVER_BEFORE: Final = (
    "Лимит подразделения «{department}» исчерпан и без этой закупки. Вместе с ней превышение "
    "составит {over}."
)
STRIP_NO_LIMIT: Final = (
    "У подразделения «{department}» нет лимита на {period} — эта закупка идёт сверх лимита."
)
STRIP_CONSENT: Final = "Ваша подпись — согласие с превышением."

# Чем закончилась записка — для закупки (§4 п. 4). Остальные статусы: записка ещё идёт.
_OUTCOMES: Final = {
    Status.APPROVED: budgets_api.MemoOutcome.APPROVED,
    Status.RETURNED: budgets_api.MemoOutcome.NOT_APPROVED,
    Status.REJECTED: budgets_api.MemoOutcome.NOT_APPROVED,
    Status.WITHDRAWN: budgets_api.MemoOutcome.NOT_APPROVED,
    Status.ISSUED: budgets_api.MemoOutcome.NOT_APPROVED,
}


def memo_outcome(status: memos_api.MemoStatus) -> budgets_api.MemoOutcome | None:
    return _OUTCOMES.get(status)


def only_form() -> AppError:
    return AppError(
        code=VALIDATION_ERROR_CODE,
        message=ONLY_FORM,
        status_code=422,
        details=[{"field": "template_key", "reason": "purchase_form"}],
    )


def follow_step(config: TenantConfig) -> memos_api.StepHook:
    """Ход записки → закупка, в транзакции действия. Не закупка — ничего, кроме одного:
    «О закупке» без суммы (черновик до включения бюджетов) у отеля с бюджетами не уходит."""

    async def follow(session: AsyncSession, step: memos_api.MemoStep) -> None:
        if step.sent:
            reserved = await budgets_api.reserve_on_send(
                session,
                step.memo_id,
                memo_number=step.number or "",
                signer_ids=step.signer_ids,
            )
            if (
                reserved is None
                and step.template_key == PURCHASE_TEMPLATE_KEY
                and budgets.section_on(config)
            ):
                raise only_form()
            return
        outcome = memo_outcome(step.status)
        if outcome is not None:
            await budgets_api.on_memo_status(session, step.memo_id, outcome)

    return follow


def refuse_purchase_template(config: TenantConfig, template_key: str | None) -> None:
    """Общий черновик с шаблоном «О закупке» у отеля с бюджетами — отказ: суммы в нём нет."""
    if template_key == PURCHASE_TEMPLATE_KEY and budgets.section_on(config):
        raise only_form()


async def keep_purchase_text(session: AsyncSession, memo_id: uuid.UUID) -> None:
    if await budgets_api.has_purchase(session, memo_id):
        raise only_form()


async def is_purchase(card: memos_api.MemoCard) -> bool:
    """Под запиской закупка: её заголовок и текст доработкой не правят (`keep_purchase_text`), форма
    новой редакции показывает их только для чтения (spec 0095 §5.2)."""
    if card.template_key != PURCHASE_TEMPLATE_KEY:
        return False
    async with session_scope() as session:
        return await budgets_api.has_purchase(session, card.id)


def copy_fields(staff: StaffContext) -> memos_api.CopyHook:
    async def copy(session: AsyncSession, source_id: uuid.UUID, memo_id: uuid.UUID) -> None:
        await budgets_api.copy_purchase(session, staff, source_id, memo_id)

    return copy


async def form_departments(staff: StaffContext) -> list[budgets_api.DepartmentRead]:
    """Подразделения, чьи закупки он оформляет: действующие, где он распорядитель (§6)."""
    return [
        department
        for department in await budgets_api.list_departments(staff)
        if department.is_active and staff.user_id in department.owner_ids
    ]


def form_path(staff: StaffContext) -> str:
    return f"/staff/{staff.tenant_slug}/budgets/purchases"


async def template_options(
    staff: StaffContext, config: TenantConfig, templates: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Шаблон «О закупке» общего черновика (§4): распорядителю — адрес формы закупки,
    остальным — кто её оформляет. У отеля без бюджетов шаблон обычный."""
    if not budgets.section_on(config):
        return templates
    href = f"{form_path(staff)}/new" if await form_departments(staff) else ""
    return [
        {**template, "href": href, "refuse": "" if href else NOT_AN_OWNER}
        if template["key"] == PURCHASE_TEMPLATE_KEY
        else template
        for template in templates
    ]


async def edit_path(
    staff: StaffContext, config: TenantConfig, card: memos_api.MemoCard
) -> str | None:
    """Куда ведёт «Изменить» черновика «О закупке»: распорядителю — форма закупки. Остальным:
    закупка есть, а он больше не распорядитель — карточка (правка закрыта, «Отозвать» есть);
    закупки нет — None, общий черновик «Свободной формой»."""
    if card.template_key != PURCHASE_TEMPLATE_KEY or not budgets.section_on(config):
        return None
    if await form_departments(staff):
        return f"{form_path(staff)}/{card.id}/edit"
    if await budgets_api.own_purchase(staff, card.id) is not None:
        return card_href(staff, card.id)
    return None


def strip_over(budget: budgets_api.PurchaseBudget, period: str) -> str | None:
    """Строка превышения; None — в лимит укладывается. Число — перерасход подразделения
    целиком, поэтому исчерпанный раньше лимит и отсутствие лимита названы своими словами."""
    if budget.free >= 0:
        return None
    if budget.limit <= 0:
        return STRIP_NO_LIMIT.format(department=budget.department_name, period=period)
    text = STRIP_OVER_BEFORE if budget.limit <= budget.committed else STRIP_OVER
    return text.format(department=budget.department_name, over=money(-budget.free))


async def card_strip(
    staff: StaffContext,
    config: TenantConfig,
    memo_id: uuid.UUID,
    *,
    is_signer: bool,
    can_sign: bool,
) -> dict[str, Any] | None:
    """Полоса бюджета (§8), пока закупка на подписи: подписанту — и без прав на бюджеты,
    автору и контролёру — по правам; ознакомляемым и посторонним бюджету её нет."""
    if not budgets.section_on(config):
        return None
    budget = await budgets_api.purchase_budget(staff, memo_id, as_signer=is_signer)
    if budget is None or budget.state is not budgets_api.PurchaseState.PENDING:
        return None
    period = period_label(budget.period_start, config.budgets.period)
    over = strip_over(budget, period)
    if over is not None and can_sign:
        over = f"{over} {STRIP_CONSENT}"
    return {
        "line": STRIP.format(
            department=budget.department_name,
            period=period,
            limit=money(budget.limit),
            committed=money(budget.committed),
            amount=money(budget.amount),
            free=money(budget.free),
        ),
        "over": over,
    }
