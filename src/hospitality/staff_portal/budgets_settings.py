"""Вкладка «Настройки» раздела «Бюджеты» (spec 0093 §3, §6, §9) — только контролёру.

Справочники: подразделения с распорядителями и статьи; выключение вместо удаления (на них
ссылаются журнал и закупки). Правила отеля — период, перенос остатка, пороги, превышение —
одной строкой для сведения: их задаёт конфигурация отеля (`TenantConfig.budgets`), не экран.
Распорядителем ставят действующего сотрудника отеля, суперадмина в выборе нет. Блок «Названия
из учёта» (§7) — `budgets_reconcile.names_context`.
"""

from __future__ import annotations

from typing import Any, Final

from fastapi import HTTPException

from hospitality.modules.budgets import api as budgets_api
from hospitality.platform.budget_config import BudgetOverrun, BudgetPeriod, BudgetSettings
from hospitality.platform.config import TenantConfig
from hospitality.platform.models import MembershipStatus, UserStatus
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_team import TenantMemberView, list_tenant_members
from hospitality.staff_portal import budgets_reconcile, budgets_views

_PERIODS: Final = {
    BudgetPeriod.MONTH: "месяц",
    BudgetPeriod.QUARTER: "квартал",
    BudgetPeriod.YEAR: "год",
}
_OVERRUN: Final = {
    BudgetOverrun.WARN: "превышение — с предупреждением, без запрета",
    BudgetOverrun.CONTROLLER: "превышение подписывает контролёр бюджета",
}
OWNERS_HINT: Final = (
    "Распорядитель видит бюджет своего подразделения и оформляет его закупки. Не больше "
    "{n} на подразделение."
)
INACTIVE: Final = "выключено"
NO_OWNERS: Final = "Распорядителей нет"


def rules_line(settings: BudgetSettings) -> str:
    """Правила отеля одной строкой (§9)."""
    carry = (
        "неистраченное переходит на следующий период внутри года"
        if settings.carry_over
        else "неистраченное не переходит на следующий период"
    )
    thresholds = " и ".join(f"{value} %" for value in settings.alert_thresholds)
    return (
        f"Период — {_PERIODS[settings.period]} · {carry} · предупреждения при {thresholds} · "
        f"{_OVERRUN[settings.overrun]}."
    )


def _candidates(members: list[TenantMemberView]) -> list[TenantMemberView]:
    """Кого можно поставить распорядителем: действующие сотрудники отеля, не суперадмин."""
    return sorted(
        (
            member
            for member in members
            if member.membership_status is MembershipStatus.ACTIVE
            and member.user_status is UserStatus.ACTIVE
            and not member.is_platform_admin
        ),
        key=lambda member: member.display_name.casefold(),
    )


async def settings_context(staff: StaffContext, config: TenantConfig) -> dict[str, Any]:
    """Контекст «Настроек»; не контролёру — 404, как неизвестный адрес."""
    context, viewer = await budgets_views.base_context(staff, budgets_views.TAB_SETTINGS)
    if not viewer.is_controller:
        raise HTTPException(status_code=404)
    members = await list_tenant_members(staff.tenant_id)
    names = {member.user_id: member.display_name for member in members}
    candidates = _candidates(members)
    listed = await budgets_api.list_departments(staff)
    articles = await budgets_api.list_articles(staff)
    departments = []
    for department in listed:
        owners = set(department.owner_ids)
        departments.append(
            {
                "id": str(department.id),
                "name": department.name,
                "is_active": department.is_active,
                "owners": ", ".join(names.get(owner, "—") for owner in department.owner_ids)
                or NO_OWNERS,
                "choices": [
                    {
                        "id": str(member.user_id),
                        "name": member.display_name,
                        "checked": member.user_id in owners,
                    }
                    for member in candidates
                ],
            }
        )
    context.update(
        departments=departments,
        articles=[
            {"id": str(article.id), "name": article.name, "is_active": article.is_active}
            for article in articles
        ],
        rules=rules_line(config.budgets),
        owners_hint=OWNERS_HINT.format(n=budgets_api.MAX_DEPARTMENT_OWNERS),
        inactive_label=INACTIVE,
        names=await budgets_reconcile.names_context(staff, listed, articles),
    )
    return context
