"""«Загрузить оплаты» (spec 0093 §7): оплаты поставщикам из выгрузки учётной системы.

Файл разбирает адаптер порта бухгалтерии (`BudgetsAccounting.read_expenses`, ADR-029 §1,
«снимок внутрь») и не хранит: байты живут в памяти на время запроса. Строка снимка — документ
учёта; одна транзакция раскладывает их так:

1. **Номер записки** в назначении («СЗ-2027/14») — оплата идёт к закупке (`purchase`) с её
   подразделением и статьёй; названия из учёта только хранятся при строке.
2. **Записки нет** — строка ждёт контролёра в «Сверке» (`open`); подразделение и статья из учёта,
   уже сопоставленные (`expense_name_maps`), ставятся подсказкой: в «Оплачено» строка войдёт после
   «Подтвердить» (`reconcile.py`).

Документ учёта — номер и дата: повтор того же файла ничего не меняет, строки уже загруженных
документов не правятся (снимок внутрь). Строки одного документа в файле (расшифровка платежа по
статьям) складываются в одну оплату: деньги одни. Закупка, оплаченная не меньше суммы, закрывается
сама (§4 п. 5). Загрузка меняет числа подразделений, к закупкам которых пришли оплаты, — она
блокирует их строки по порядку id, как перенос, и там же отмечает пройденные пороги (§5).

Отказ — ERR-BUDGET-005 с классом причины и номером строки, ничего не записано. Права — только
контролёр. В логах — счётчики и id: контрагент и назначение — слова учёта, в них бывает ФИО.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.budgets.access import expenses_file_error, load_viewer
from hospitality.modules.budgets.alerts import record_crossed
from hospitality.modules.budgets.models import (
    MAX_EXTERNAL_ID_CHARS,
    MAX_SOURCE_NAME_CHARS,
    Department,
    ExpenseFact,
    ExpenseImport,
    ExpenseNameMap,
    ExpenseState,
    NameMapKind,
    Purchase,
    PurchaseState,
)
from hospitality.modules.budgets.numbers import SPENT_STATES
from hospitality.modules.budgets.periods import hotel_config
from hospitality.modules.budgets.schemas import ExpenseImportResult, ExpenseRead
from hospitality.platform.field_encryption import decrypt_field, encrypt_field, field_aad
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.accounting.budgets import ExpenseRecord, get_budgets_accounting
from hospitality.shared.ports.accounting.core import AccountingFileError, AccountingFileProblem
from hospitality.shared.tenancy import current_tenant_id

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

# Документов в одном файле — не больше: у отеля их сотни в месяц, десятки тысяч — чужая выгрузка.
MAX_IMPORT_EXPENSES: Final = 5000
MAX_COUNTERPARTY_CHARS: Final = 200
MAX_PURPOSE_CHARS: Final = 1000
INSERT_CHUNK: Final = 1000
# Номер служебной записки, как его печатает модуль записок (spec 0077 §3.2): «СЗ-2027/14»;
# в назначении платежа его пишут и «сз 2027/14», и «СЗ-2027 / 014».
MEMO_NUMBER: Final = re.compile(r"(?<!\w)сз\s*-?\s*(\d{4})\s*/\s*(\d{1,6})(?!\d)", re.IGNORECASE)

_TABLE = "expense_facts"
_COUNTERPARTY = "counterparty_ciphertext"
_PURPOSE = "purpose_ciphertext"


@dataclass
class _Document:
    """Документ учёта из файла: строки одного номера и даты сложены."""

    line: int
    external_id: str
    paid_on: date
    amount: Decimal
    counterparty: str
    purpose: str
    department: str
    article: str


@dataclass(frozen=True)
class _Target:
    purchase_id: uuid.UUID
    department_id: uuid.UUID
    article_id: uuid.UUID | None


def memo_numbers(purpose: str) -> list[str]:
    """Номера записок в назначении — в виде модуля записок, по порядку."""
    return [f"СЗ-{year}/{int(number)}" for year, number in MEMO_NUMBER.findall(purpose)]


def _name(text: str) -> str:
    return " ".join(text.split())[:MAX_SOURCE_NAME_CHARS]


def _documents(records: Sequence[ExpenseRecord]) -> list[_Document]:
    """Документы в порядке файла; строка не подходит — ERR-BUDGET-005. Документ, чьи строки
    в сумме дали ноль (оплата и её сторно в одном файле), денег не двигает — пропускается."""
    if len(records) > MAX_IMPORT_EXPENSES:
        raise expenses_file_error(AccountingFileProblem.SIZE, None)
    documents: dict[tuple[str, date], _Document] = {}
    for record in records:
        if len(record.external_id) > MAX_EXTERNAL_ID_CHARS:
            raise expenses_file_error(AccountingFileProblem.VALUE, record.line)
        key = (record.external_id, record.paid_on)
        known = documents.get(key)
        if known is None:
            documents[key] = _Document(
                line=record.line,
                external_id=record.external_id,
                paid_on=record.paid_on,
                amount=record.amount,
                counterparty=record.counterparty[:MAX_COUNTERPARTY_CHARS],
                purpose=record.purpose[:MAX_PURPOSE_CHARS],
                department=_name(record.department),
                article=_name(record.article),
            )
            continue
        known.amount += record.amount
        if known.department != _name(record.department):
            known.department = ""
        if known.article != _name(record.article):
            known.article = ""
    return [document for document in documents.values() if document.amount != 0]


async def _targets(session: AsyncSession, documents: Iterable[_Document]) -> dict[str, _Target]:
    """Закупки по номерам записок из назначений: только отправленные и не освобождённые."""
    numbers = {number for document in documents for number in memo_numbers(document.purpose)}
    if not numbers:
        return {}
    rows = await session.execute(
        select(
            Purchase.memo_number, Purchase.id, Purchase.department_id, Purchase.article_id
        ).where(Purchase.memo_number.in_(numbers), Purchase.state.in_(SPENT_STATES))
    )
    return {
        number: _Target(purchase_id, department_id, article_id)
        for number, purchase_id, department_id, article_id in rows
        if number is not None
    }


async def name_maps(session: AsyncSession) -> dict[NameMapKind, dict[str, uuid.UUID]]:
    """Сопоставление названий учёта: вид → название → подразделение или статья."""
    found: dict[NameMapKind, dict[str, uuid.UUID]] = {kind: {} for kind in NameMapKind}
    for row in await session.scalars(select(ExpenseNameMap)):
        target = row.department_id if row.kind is NameMapKind.DEPARTMENT else row.article_id
        if target is not None:
            found[row.kind][row.source_name] = target
    return found


def _fact_values(
    document: _Document,
    import_id: uuid.UUID,
    targets: Mapping[str, _Target],
    maps: Mapping[NameMapKind, Mapping[str, uuid.UUID]],
) -> dict[str, Any]:
    tenant_id = current_tenant_id()
    row_id = uuid.uuid4()
    target = next(
        (targets[number] for number in memo_numbers(document.purpose) if number in targets), None
    )
    if target is not None:
        placed: dict[str, Any] = {
            "state": ExpenseState.PURCHASE,
            "purchase_id": target.purchase_id,
            "department_id": target.department_id,
            "article_id": target.article_id,
        }
    else:
        placed = {
            "state": ExpenseState.OPEN,
            "purchase_id": None,
            "department_id": maps[NameMapKind.DEPARTMENT].get(document.department),
            "article_id": maps[NameMapKind.ARTICLE].get(document.article),
        }
    return {
        "id": row_id,
        "tenant_id": tenant_id,
        "import_id": import_id,
        "external_id": document.external_id,
        "paid_on": document.paid_on,
        "amount": document.amount,
        "counterparty_ciphertext": encrypt_field(
            document.counterparty, field_aad(tenant_id, _TABLE, row_id, _COUNTERPARTY)
        ),
        "purpose_ciphertext": encrypt_field(
            document.purpose, field_aad(tenant_id, _TABLE, row_id, _PURPOSE)
        ),
        "source_department": document.department,
        "source_article": document.article,
        "created_at": utc_now(),
        **placed,
    }


async def lock_departments(session: AsyncSession, department_ids: Iterable[uuid.UUID]) -> None:
    """Строки подразделений по порядку id (как перенос и отправка закупки — FOR NO KEY UPDATE):
    события, меняющие числа одного подразделения, идут по очереди и не запирают друг друга."""
    for department_id in sorted(set(department_ids)):
        await session.execute(
            select(Department.id)
            .where(Department.id == department_id)
            .with_for_update(key_share=True)
        )


async def close_paid(session: AsyncSession) -> int:
    """Одобренные закупки, оплаченные не меньше суммы, — `closed` сами (§4 п. 5). Числа не
    меняются: у такой закупки занятого уже нет, оплаченное остаётся оплаченным."""
    paid = (
        select(func.coalesce(func.sum(ExpenseFact.amount), 0))
        .where(ExpenseFact.purchase_id == Purchase.id, ExpenseFact.state == ExpenseState.PURCHASE)
        .correlate(Purchase)
        .scalar_subquery()
    )
    closed = await session.scalars(
        update(Purchase)
        .where(Purchase.state == PurchaseState.APPROVED, Purchase.amount <= paid)
        .values(state=PurchaseState.CLOSED, closed_at=utc_now())
        .returning(Purchase.id)
    )
    ids = closed.all()
    for purchase_id in ids:
        logger.info("budgets.purchase_closed", purchase_id=str(purchase_id), by_payments=True)
    return len(ids)


async def import_expenses(staff: StaffContext, data: bytes) -> ExpenseImportResult:
    """Оплаты из файла учётной системы; вернуть, сколько добавлено, привязано и ждёт сверки."""
    config = await hotel_config(staff.tenant_id)
    try:
        snapshot = await get_budgets_accounting().read_expenses(data)
    except AccountingFileError as error:
        raise expenses_file_error(error.problem, error.line) from None
    documents = _documents(snapshot.rows)
    async with session_scope() as session:
        (await load_viewer(session, staff)).require_controller()
        targets = await _targets(session, documents)
        maps = await name_maps(session)
        departments = {target.department_id for target in targets.values()}
        await lock_departments(session, departments)
        batch = ExpenseImport(
            uploaded_by_id=staff.user_id, rows_in_file=len(documents), rows_added=0
        )
        session.add(batch)
        await session.flush()
        import_id = batch.id
        added: list[ExpenseState] = []
        for start in range(0, len(documents), INSERT_CHUNK):
            inserted = await session.scalars(
                insert(ExpenseFact)
                .values(
                    [
                        _fact_values(document, import_id, targets, maps)
                        for document in documents[start : start + INSERT_CHUNK]
                    ]
                )
                # Документ, загруженный раньше или параллельной загрузкой, — уже не новый.
                .on_conflict_do_nothing(index_elements=["tenant_id", "external_id", "paid_on"])
                .returning(ExpenseFact.state)
            )
            added.extend(inserted.all())
        batch.rows_added = len(added)
        closed = await close_paid(session)
        await record_crossed(session, departments, config)
    matched = sum(state is ExpenseState.PURCHASE for state in added)
    result = ExpenseImportResult(
        in_file=len(documents),
        added=len(added),
        repeated=len(documents) - len(added),
        matched=matched,
        to_review=len(added) - matched,
        closed=closed,
    )
    logger.info(
        "budgets.expenses_imported",
        import_id=str(import_id),
        in_file=result.in_file,
        added=result.added,
        matched=result.matched,
        closed=result.closed,
        user_id=str(staff.user_id),
    )
    return result


def read_expense(row: ExpenseFact) -> ExpenseRead:
    return ExpenseRead(
        id=row.id,
        external_id=row.external_id,
        paid_on=row.paid_on,
        amount=row.amount,
        counterparty=decrypt_field(
            row.counterparty_ciphertext, field_aad(row.tenant_id, _TABLE, row.id, _COUNTERPARTY)
        ),
        purpose=decrypt_field(
            row.purpose_ciphertext, field_aad(row.tenant_id, _TABLE, row.id, _PURPOSE)
        ),
        source_department=row.source_department,
        source_article=row.source_article,
        state=row.state,
        purchase_id=row.purchase_id,
        department_id=row.department_id,
        article_id=row.article_id,
        resolved_at=row.resolved_at,
    )
