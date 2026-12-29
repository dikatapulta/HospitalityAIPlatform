"""Pydantic-схемы границ модуля budgets (R-6): `*Input` на входе, `*Read` на выходе.

Суммы — `Decimal` с двумя знаками после запятой в пределах `NUMERIC(14,2)`, без float.
Тексты обрезаются по краям; пустой — ошибка валидации (ERR-PLATFORM-002).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Final

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

from hospitality.modules.budgets.models import (
    MAX_NAME_CHARS,
    MAX_SOURCE_NAME_CHARS,
    AllocationKind,
    ExpenseState,
    NameMapKind,
    PurchaseState,
)

MAX_REASON_CHARS: Final = 500
MAX_DESCRIPTION_CHARS: Final = 200
MAX_DEPARTMENT_OWNERS: Final = 5


def _not_zero(value: Decimal) -> Decimal:
    if value == 0:
        raise ValueError("amount must not be zero")
    return value


Name = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_NAME_CHARS)
]
Reason = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_REASON_CHARS)
]
Description = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_DESCRIPTION_CHARS)
]
SourceName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_SOURCE_NAME_CHARS)
]
PositiveMoney = Annotated[Decimal, Field(gt=0, max_digits=14, decimal_places=2)]
SignedMoney = Annotated[Decimal, Field(max_digits=14, decimal_places=2), AfterValidator(_not_zero)]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class NameInput(_Input):
    """Название подразделения или статьи."""

    name: Name


class LimitInput(_Input):
    """Строка журнала «Задать лимит» (§8): дата — любой день периода, сумма со знаком —
    минус исправляет прежнюю строку (§3)."""

    department_id: uuid.UUID
    period: date
    amount: SignedMoney
    reason: Reason


class TransferInput(_Input):
    """«Перенести между подразделениями» (§9): пара строк журнала с общим основанием."""

    from_department_id: uuid.UUID
    to_department_id: uuid.UUID
    period: date
    amount: PositiveMoney
    reason: Reason


class PurchaseInput(_Input):
    """Поля закупки в форме (§8): подразделение, статья («Без статьи» — None), сумма и
    «что закупаем». «Сколько и для чего» и получатели — в самой записке."""

    department_id: uuid.UUID
    article_id: uuid.UUID | None = None
    amount: PositiveMoney
    description: Description


class AssignInput(_Input):
    """«Отнести к подразделению» в «Сверке» (§7): статья — необязательна; `remember` — отметка
    «Запомнить»: названия из учёта этой строки встают в сопоставление."""

    department_id: uuid.UUID
    article_id: uuid.UUID | None = None
    remember: bool = False


class NameMapInput(_Input):
    """Строка блока «Названия из учёта» (§7): название из выгрузки → подразделение или статья."""

    kind: NameMapKind
    source_name: SourceName
    target_id: uuid.UUID


class _Read(BaseModel):
    model_config = ConfigDict(frozen=True)


class DepartmentRead(_Read):
    id: uuid.UUID
    name: str
    is_active: bool
    owner_ids: tuple[uuid.UUID, ...]


class ArticleRead(_Read):
    id: uuid.UUID
    name: str
    is_active: bool


class AllocationRead(_Read):
    id: uuid.UUID
    department_id: uuid.UUID
    period_start: date
    amount: Decimal
    kind: AllocationKind
    transfer_id: uuid.UUID | None
    reason: str
    created_by_id: uuid.UUID
    created_at: datetime


class PurchaseRead(_Read):
    id: uuid.UUID
    memo_id: uuid.UUID | None
    memo_number: str | None
    department_id: uuid.UUID
    article_id: uuid.UUID | None
    author_id: uuid.UUID
    period_start: date | None
    amount: Decimal
    description: str
    state: PurchaseState
    over_limit_by: Decimal | None
    sent_at: datetime | None
    approved_at: datetime | None
    released_at: datetime | None
    closed_at: datetime | None


class PurchaseRow(PurchaseRead):
    """Строка списка закупок (§8): `paid` — сумма привязанных оплат из учёта."""

    paid: Decimal


class PurchaseBudget(_Read):
    """Полоса бюджета в карточке записки (§8): живые числа подразделения на период закупки.
    `committed` — занято и оплачено остальными, без этой закупки; `free` — сколько останется
    с ней, отрицательное — превышение подразделения целиком, а не вклад этой закупки."""

    department_name: str
    period_start: date
    state: PurchaseState
    amount: Decimal
    limit: Decimal
    committed: Decimal
    free: Decimal


class OpenPurchase(_Read):
    """Незакрытая закупка для сверки воркера; `memo_id` None — записку удалил срок хранения."""

    id: uuid.UUID
    memo_id: uuid.UUID | None
    state: PurchaseState


class ToPayRow(_Read):
    """Строка «К оплате» (§7): одобренная закупка, оплаченная не полностью. `remaining` —
    осталось оплатить: сумма минус привязанные оплаты."""

    purchase_id: uuid.UUID
    memo_number: str | None
    approved_at: datetime
    department_id: uuid.UUID
    article_id: uuid.UUID | None
    description: str
    amount: Decimal
    remaining: Decimal


class BudgetNumbers(_Read):
    """Числа подразделения на сегодня (§3). `scope_start`…`period_start` — охват: с начала
    года при `carry_over`, иначе текущий период. `paid` — оплаты из учёта и завершённые
    закупки не меньше их суммы (`numbers.purchase_split`). Процент — целый вниз: «100 %»
    только когда лимит действительно израсходован; лимита нет — None. `limit_set` — лимит
    в охвате задавали: «снят до нуля» и «ещё не задан» — разное."""

    department_id: uuid.UUID
    period_start: date
    scope_start: date
    limit: Decimal
    committed: Decimal
    paid: Decimal
    free: Decimal
    spent_percent: int | None
    limit_set: bool


class ArticleSpending(_Read):
    """Строка «Куда ушли деньги» (§8): занятое и оплаченное по статье; None — «Без статьи».
    В сумме по статьям — «Занято» и «Оплачено» чисел подразделения."""

    article_id: uuid.UUID | None
    amount: Decimal


class ExpenseImportResult(_Read):
    """Итог «Загрузить оплаты»: `in_file` — документов в файле, `added` — новых, `repeated` — уже
    были в программе (повтор файла ничего не меняет); из новых `matched` нашли закупку по номеру
    записки, `to_review` ждут «Сверки»; `closed` — закупок оплачено полностью и закрыто."""

    in_file: int
    added: int
    repeated: int
    matched: int
    to_review: int
    closed: int


class ExpenseRead(_Read):
    """Оплата из учёта (§7). `department_id` и `article_id` у `open` — подсказка сопоставления,
    у `purchase` — закупки, у `department` — решение контролёра."""

    id: uuid.UUID
    external_id: str
    paid_on: date
    amount: Decimal
    counterparty: str
    purpose: str
    source_department: str
    source_article: str
    state: ExpenseState
    purchase_id: uuid.UUID | None
    department_id: uuid.UUID | None
    article_id: uuid.UUID | None
    resolved_at: datetime | None


class PurchaseGap(_Read):
    """Закупка в «Сверке» (§7): одобрена и не оплачена дольше срока, или сумма оплат отличается
    от записки. `paid` — сумма привязанных оплат."""

    purchase_id: uuid.UUID
    memo_number: str | None
    department_id: uuid.UUID
    article_id: uuid.UUID | None
    description: str
    state: PurchaseState
    amount: Decimal
    paid: Decimal
    approved_at: datetime | None


class Reconciliation(_Read):
    """Вкладка «Сверка» (§7): оплаты без записки, давние неоплаченные, расхождения сумм и
    `resolved` — последние решения контролёра по оплатам, их можно вернуть в сверку."""

    unassigned: tuple[ExpenseRead, ...]
    approved_unpaid: tuple[PurchaseGap, ...]
    amount_mismatch: tuple[PurchaseGap, ...]
    resolved: tuple[ExpenseRead, ...]


class NameMapRead(_Read):
    id: uuid.UUID
    kind: NameMapKind
    source_name: str
    target_id: uuid.UUID


class NameMaps(_Read):
    """Блок «Названия из учёта»: сопоставленные и встреченные в оплатах «Сверки» без пары."""

    maps: tuple[NameMapRead, ...]
    unmapped_departments: tuple[str, ...]
    unmapped_articles: tuple[str, ...]
