"""Ведомость за месяц и отметки оператора (spec 0097 §2.3–2.4).

Ведомость — документ: снимок счётчиков и тарифа, строки, итог. Не правится (право UPDATE
отозвано миграцией 0101); исправление — следующая редакция того же месяца с причиной.
Отметки «выставлен» и «оплачен» — строки журнала на текущей редакции. Порядок держат
уникальные ограничения, а не `SELECT … FOR UPDATE`: без права UPDATE его нет. Вызывается
внутри `tenant_context` (P-4).
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.billing.models import (
    BillingStatement,
    BillingStatementMark,
    StatementMarkKind,
)
from hospitality.modules.billing.periods import (
    ERR_BILLING_NO_PLAN,
    ERR_BILLING_STATEMENT_REFUSED,
    ensure_month_countable,
    window_in,
)
from hospitality.modules.billing.plans import plan_in
from hospitality.modules.billing.pricing import price_usage, total_of
from hospitality.modules.billing.schemas import (
    StatementMarkRead,
    StatementRead,
    UsageCounts,
    clean_note,
)
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


def _refuse(message: str) -> AppError:
    return AppError(code=ERR_BILLING_STATEMENT_REFUSED, message=message, status_code=409)


async def compose_statement(
    month: date, usage: UsageCounts, *, reason: str | None = None
) -> StatementRead:
    """Записать следующую редакцию ведомости месяца по тарифу месяца.

    `usage` обязан быть посчитан ровно за окно месяца отеля (`month_window`): иное —
    ошибка вызывающего (`ValueError`), а не оператора. Вторая и следующие редакции — только
    с причиной (ERR-BILLING-003).
    """
    reason = clean_note(reason)
    async with session_scope() as session:
        window = await window_in(session, month)
        ensure_month_countable(window)
        if (usage.period_start, usage.period_end) != (window.start, window.end):
            raise ValueError("счётчики посчитаны не за окно этого месяца отеля")
        plan = await plan_in(session, month)
        if plan is None:
            raise AppError(
                code=ERR_BILLING_NO_PLAN,
                message=f"На {month:%Y-%m} тарифа нет: сначала запишите тариф отеля.",
                status_code=409,
            )
        previous = await session.scalar(
            select(func.max(BillingStatement.revision)).where(BillingStatement.month == month)
        )
        if previous is not None and reason is None:
            raise _refuse(
                f"Ведомость за {month:%Y-%m} уже есть (редакция {previous}): новая редакция — "
                "только с причиной исправления."
            )
        lines = price_usage(plan, usage)
        row = BillingStatement(
            month=month,
            revision=(previous or 0) + 1,
            plan_id=plan.id,
            usage=usage.model_dump(mode="json"),
            tariff=plan.model_dump(mode="json"),
            lines=[line.model_dump(mode="json") for line in lines],
            total=total_of(lines),
            currency=plan.currency,
            reason=reason,
        )
        session.add(row)
        try:
            await session.flush()
        except IntegrityError as error:
            raise _refuse(
                f"Ведомость за {month:%Y-%m} составили одновременно с этой — повторите команду."
            ) from error
        statement = _read(row, [])
    logger.info(
        "billing_statement_composed",
        statement_id=str(statement.id),
        month=month.isoformat(),
        revision=statement.revision,
    )
    return statement


async def list_statements() -> list[StatementRead]:
    """Все редакции всех месяцев: новые месяцы сверху, в месяце — новые редакции сверху."""
    async with session_scope() as session:
        rows = list(
            await session.scalars(
                select(BillingStatement).order_by(
                    BillingStatement.month.desc(), BillingStatement.revision.desc()
                )
            )
        )
        return await _with_marks(session, rows)


async def current_statement(month: date) -> StatementRead | None:
    """Последняя редакция ведомости месяца; нет — `None`."""
    async with session_scope() as session:
        row = await _current_row(session, month)
        if row is None:
            return None
        return (await _with_marks(session, [row]))[0]


async def mark_statement(
    month: date, kind: StatementMarkKind, *, note: str | None = None
) -> tuple[StatementRead, bool]:
    """Отметить текущую редакцию; вернуть её и `True`, если отметка записана сейчас.

    Повтор той же отметки — `False` без новой строки (P-8). «Оплачен» без «выставлен» —
    ERR-BILLING-003: оплаченный, но не выставленный счёт — ошибка ввода, а не факт.
    """
    note = clean_note(note)
    async with session_scope() as session:
        row = await _current_row(session, month)
        if row is None:
            raise _refuse(f"Ведомости за {month:%Y-%m} нет: сначала составьте её.")
        kinds = set(
            await session.scalars(
                select(BillingStatementMark.kind).where(BillingStatementMark.statement_id == row.id)
            )
        )
        if kind is StatementMarkKind.PAID and StatementMarkKind.ISSUED not in kinds:
            raise _refuse(
                f"Ведомость за {month:%Y-%m} (редакция {row.revision}) ещё не отмечена "
                "выставленной: сначала отметка «выставлен»."
            )
        inserted = await session.scalar(
            insert(BillingStatementMark)
            .values(statement_id=row.id, kind=kind, note=note)
            .on_conflict_do_nothing(index_elements=["statement_id", "kind"])
            .returning(BillingStatementMark.id)
        )
        statement = (await _with_marks(session, [row]))[0]
    if inserted is not None:
        logger.info(
            "billing_statement_marked",
            statement_id=str(statement.id),
            month=month.isoformat(),
            revision=statement.revision,
            kind=kind.value,
        )
    return statement, inserted is not None


async def _current_row(session: AsyncSession, month: date) -> BillingStatement | None:
    return await session.scalar(
        select(BillingStatement)
        .where(BillingStatement.month == month)
        .order_by(BillingStatement.revision.desc())
        .limit(1)
    )


async def _with_marks(session: AsyncSession, rows: list[BillingStatement]) -> list[StatementRead]:
    marks: defaultdict[uuid.UUID, list[StatementMarkRead]] = defaultdict(list)
    if rows:
        found = await session.scalars(
            select(BillingStatementMark)
            .where(BillingStatementMark.statement_id.in_([row.id for row in rows]))
            .order_by(BillingStatementMark.marked_at)
        )
        for mark in found:
            marks[mark.statement_id].append(StatementMarkRead.model_validate(mark))
    return [_read(row, marks[row.id]) for row in rows]


def _read(row: BillingStatement, marks: list[StatementMarkRead]) -> StatementRead:
    return StatementRead.model_validate(
        {
            "id": row.id,
            "month": row.month,
            "revision": row.revision,
            "usage": row.usage,
            "tariff": row.tariff,
            "lines": row.lines,
            "total": row.total,
            "currency": row.currency,
            "reason": row.reason,
            "composed_at": row.composed_at,
            "marks": marks,
        }
    )
