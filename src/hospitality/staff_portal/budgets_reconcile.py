"""«Сверка» и «Названия из учёта» в кабинете (spec 0093 §7, §8) — только контролёру.

Вкладка «Сверка»: оплаты без записки (решает контролёр: «Подтвердить» подсказку сопоставления,
«Отнести к подразделению», «Это не закупка»), одобренное и давно не оплаченное, расхождения сумм
и последние решения с «Вернуть в сверку». Данные и права — `budgets_api.list_reconciliation`,
`list_name_maps`; здесь подписи и раскладка. Контрагент и назначение платежа — слова учёта, в них
бывает имя человека: дальше экрана они не уходят.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final

from hospitality.modules.budgets import api as budgets_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal import budgets_views
from hospitality.staff_portal.budgets_views import money

# Первая загрузка приносит сотни оплат: карточка с формой у каждой — страница на мегабайты.
EXPENSES_SHOWN: Final = 50

UNASSIGNED_HINT: Final = (
    "Закупку по номеру записки не нашли. Решите, чья это оплата: до решения в «Оплачено» она "
    "не входит."
)
MORE: Final = "Показаны первые {shown} из {total}: решите их — появятся следующие."
UNPAID_TITLE: Final = "Одобрено, но не оплачено дольше {days} дней"
MISMATCH_TITLE: Final = "Сумма оплаты отличается от записки"
OVERPAID: Final = "Оплачено больше на {amount}"
UNDERPAID: Final = "Закупка завершена, а оплачено меньше на {amount}"
NOT_APPROVED: Final = "Записку не одобрили, но оплачено {amount}"
RESOLVED_HINT: Final = "Последние решения, новые сверху. Ошиблись — верните оплату в сверку."
REOPEN_CONFIRM: Final = (
    "Вернуть оплату {amount} в сверку? Из «Оплачено» подразделения «{department}» она уйдёт, "
    "пока вы не решите заново."
)
EMPTY: Final = (
    "Сверять нечего: оплат без записки, давно не оплаченных закупок и расхождений сумм нет. "
    "Оплаты загружают на вкладке «Сводка»."
)
NO_COUNTERPARTY: Final = "Получатель не указан"

NAMES_HINT: Final = (
    "Как подразделения и статьи названы в выгрузке оплат. Сопоставьте один раз — следующие "
    "оплаты придут уже отнесёнными, останется подтвердить."
)
NAMES_EMPTY: Final = (
    "Названий пока нет: они появятся здесь, когда в загруженных оплатах будут колонки "
    "подразделения или статьи."
)
NAME_KINDS: Final = {
    budgets_api.NameMapKind.DEPARTMENT: "подразделение",
    budgets_api.NameMapKind.ARTICLE: "статья",
}
UNMAP_CONFIRM: Final = (
    "Убрать сопоставление «{name}»? Оплаты с этим названием будут приходить в «Сверку» без "
    "подсказки. Уже решённые не изменятся."
)

_Named = budgets_api.DepartmentRead | budgets_api.ArticleRead


def _choices(items: Sequence[_Named]) -> list[dict[str, str]]:
    return [{"id": str(item.id), "name": item.name} for item in items if item.is_active]


def _day(moment: datetime | None, config: TenantConfig) -> str:
    return "—" if moment is None else moment.astimezone(config.tzinfo).strftime("%d.%m.%Y")


def _expense(row: budgets_api.ExpenseRead) -> dict[str, Any]:
    return {
        "amount": money(row.amount),
        "day": row.paid_on.strftime("%d.%m.%Y"),
        "number": row.external_id,
        "counterparty": row.counterparty or NO_COUNTERPARTY,
        "purpose": row.purpose,
    }


def _waiting(
    row: budgets_api.ExpenseRead,
    departments: Mapping[uuid.UUID, budgets_api.DepartmentRead],
    articles: Mapping[uuid.UUID, budgets_api.ArticleRead],
) -> dict[str, Any]:
    """Оплата, ждущая решения. Подсказку подтверждают, пока её подразделение и статья
    действуют: выключенным модуль отказал бы (ERR-BUDGET-002)."""
    department = departments.get(row.department_id) if row.department_id else None
    article = articles.get(row.article_id) if row.article_id else None
    usable = department is not None and department.is_active
    usable = usable and (article is None or article.is_active)
    suggestion = None
    if usable and department is not None:
        suggestion = department.name + ("" if article is None else f" · {article.name}")
    return {
        **_expense(row),
        "path": f"/expenses/{row.id}",
        "id": str(row.id),
        "source": " · ".join(name for name in (row.source_department, row.source_article) if name),
        "source_department": row.source_department,
        "source_article": row.source_article,
        "suggestion": suggestion,
        "department_id": str(row.department_id or ""),
        "article_id": str(row.article_id or ""),
    }


def _gap_words(row: budgets_api.PurchaseGap) -> str:
    if row.state is budgets_api.PurchaseState.RELEASED:
        return NOT_APPROVED.format(amount=money(row.paid))
    if row.paid > row.amount:
        return OVERPAID.format(amount=money(row.paid - row.amount))
    return UNDERPAID.format(amount=money(row.amount - row.paid))


def _gap(
    row: budgets_api.PurchaseGap, departments: Mapping[uuid.UUID, str], config: TenantConfig
) -> dict[str, str]:
    return {
        "number": row.memo_number or "—",
        "approved": _day(row.approved_at, config),
        "department": departments.get(row.department_id, ""),
        "description": row.description,
        "amount": money(row.amount),
        "paid": money(row.paid),
        "remaining": money(row.amount - row.paid),
        "gap": _gap_words(row),
    }


def _resolved(
    row: budgets_api.ExpenseRead,
    departments: Mapping[uuid.UUID, str],
    articles: Mapping[uuid.UUID, str],
    config: TenantConfig,
) -> dict[str, Any]:
    decision = budgets_api.EXPENSE_LABELS[row.state]
    confirm = None
    if row.state is budgets_api.ExpenseState.DEPARTMENT and row.department_id is not None:
        department = departments.get(row.department_id, "")
        article = "" if row.article_id is None else f" · {articles.get(row.article_id, '')}"
        decision = f"{department}{article}"
        confirm = REOPEN_CONFIRM.format(amount=money(row.amount), department=department)
    return {
        **_expense(row),
        "decision": decision,
        "decided": _day(row.resolved_at, config),
        "path": f"/expenses/{row.id}/reopen",
        "confirm": confirm,
    }


async def reconcile_context(staff: StaffContext, config: TenantConfig) -> dict[str, Any]:
    """Контекст «Сверки»; не контролёру — ERR-BUDGET-001 (404 страницы)."""
    found = await budgets_api.list_reconciliation(staff)
    context, _ = await budgets_views.base_context(staff, budgets_views.TAB_RECONCILE)
    departments = {item.id: item for item in await budgets_api.list_departments(staff)}
    articles = {item.id: item for item in await budgets_api.list_articles(staff)}
    names = {item.id: item.name for item in departments.values()}
    article_names = {item.id: item.name for item in articles.values()}
    total = len(found.unassigned)
    context.update(
        expenses=[
            _waiting(row, departments, articles) for row in found.unassigned[:EXPENSES_SHOWN]
        ],
        expenses_total=total,
        expenses_more=MORE.format(shown=EXPENSES_SHOWN, total=total)
        if total > EXPENSES_SHOWN
        else None,
        unassigned_hint=UNASSIGNED_HINT,
        unpaid=[_gap(row, names, config) for row in found.approved_unpaid],
        unpaid_title=UNPAID_TITLE.format(days=budgets_api.UNPAID_AFTER.days),
        mismatch=[_gap(row, names, config) for row in found.amount_mismatch],
        mismatch_title=MISMATCH_TITLE,
        resolved=[_resolved(row, names, article_names, config) for row in found.resolved],
        resolved_hint=RESOLVED_HINT,
        reconcile_empty=EMPTY,
        department_choices=_choices(list(departments.values())),
        article_choices=_choices(list(articles.values())),
        no_article=budgets_api.NO_ARTICLE,
    )
    return context


async def names_context(
    staff: StaffContext,
    departments: Sequence[budgets_api.DepartmentRead],
    articles: Sequence[budgets_api.ArticleRead],
) -> dict[str, Any]:
    """Блок «Названия из учёта» вкладки «Настройки»: новые названия — первыми."""
    found = await budgets_api.list_name_maps(staff)
    kinds = budgets_api.NameMapKind
    named: list[_Named] = [*departments, *articles]
    targets = {item.id: item for item in named}
    unmapped = [
        *((kinds.DEPARTMENT, name) for name in found.unmapped_departments),
        *((kinds.ARTICLE, name) for name in found.unmapped_articles),
    ]
    return {
        "hint": NAMES_HINT,
        "empty": NAMES_EMPTY,
        "choices": {
            kinds.DEPARTMENT.value: _choices(departments),
            kinds.ARTICLE.value: _choices(articles),
        },
        "unmapped": [
            {"kind": kind.value, "what": NAME_KINDS[kind], "source": name}
            for kind, name in unmapped
        ],
        "maps": [
            {
                "id": str(row.id),
                "kind": row.kind.value,
                "what": NAME_KINDS[row.kind],
                "source": row.source_name,
                "target_id": str(row.target_id),
                "target": targets[row.target_id].name,
                "is_active": targets[row.target_id].is_active,
                "confirm": UNMAP_CONFIRM.format(name=row.source_name),
            }
            for row in found.maps
            if row.target_id in targets
        ],
    }
