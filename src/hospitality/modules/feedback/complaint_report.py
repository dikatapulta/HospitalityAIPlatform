"""Отчёт месяца о жалобах (spec 0119 §7): числа и повторы, без слов гостя.

Границы месяца по поясу отеля считает вызывающая сторона (канон `day_summary`). Дело
попадает в месяц, когда его завели; отменённые (дубль, ошибка) не считаются.
"""

from __future__ import annotations

import statistics
import uuid
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from datetime import datetime

from sqlalchemy import select

from hospitality.modules.feedback.complaint_access import ensure_reads_complaints
from hospitality.modules.feedback.complaint_read import state_of
from hospitality.modules.feedback.complaint_schemas import (
    ComplaintMonthReport,
    ComplaintRef,
    ComplaintReportRow,
    ComplaintStaff,
    ComplaintState,
)
from hospitality.modules.feedback.models import (
    Complaint,
    ComplaintAnswer,
    ComplaintCause,
    ComplaintSeverity,
)
from hospitality.modules.requests import api as requests_api
from hospitality.shared.db import session_scope

# Поля дела, которые отчёт берёт из строки; `state` — у карточки.
_REF_FROM_ROW = tuple(name for name in ComplaintRef.model_fields if name != "state")


async def month_report(
    *, start: datetime, end: datetime, by: ComplaintStaff
) -> ComplaintMonthReport:
    """Дела, заведённые в `[start, end)`; строки — по убыванию числа дел."""
    await ensure_reads_complaints(by)
    async with session_scope() as session:
        rows = (
            await session.scalars(
                select(Complaint)
                .where(Complaint.created_at >= start, Complaint.created_at < end)
                .order_by(Complaint.number)
            )
        ).all()
    cards = {
        card.id: card
        for card in await requests_api.list_requests_by_ids([row.card_request_id for row in rows])
    }
    # Отменённое — по карточке, а не по `state_of`: запись дела могла не успеть за ней.
    cancelled = {
        card_id
        for card_id, card in cards.items()
        if card.status is requests_api.RequestStatus.CANCELLED
    }
    counted = [row for row in rows if row.card_request_id not in cancelled]
    states = {row.id: state_of(row, cards.get(row.card_request_id)) for row in counted}
    answers = Counter(row.guest_answer for row in counted)
    return ComplaintMonthReport(
        total=len(counted),
        serious=_serious(counted),
        rows=_rows(counted, states),
        take_median_seconds=_median((row.created_at, row.taken_at) for row in counted),
        close_median_seconds=_median((row.created_at, row.closed_at) for row in counted),
        answers={answer: answers[answer] for answer in ComplaintAnswer},
    )


def _rows(
    complaints: Iterable[Complaint], states: Mapping[uuid.UUID, ComplaintState]
) -> tuple[ComplaintReportRow, ...]:
    groups: defaultdict[tuple[uuid.UUID | None, ComplaintCause], list[Complaint]] = defaultdict(
        list
    )
    for complaint in complaints:
        groups[complaint.category_id, complaint.cause].append(complaint)
    rows = [
        ComplaintReportRow(
            category_id=category_id,
            cause=cause,
            serious=_serious(group),
            complaints=tuple(
                ComplaintRef(
                    **{name: getattr(row, name) for name in _REF_FROM_ROW}, state=states[row.id]
                )
                for row in group
            ),
        )
        for (category_id, cause), group in groups.items()
    ]
    return tuple(sorted(rows, key=lambda row: (-row.total, row.complaints[0].number)))


def _serious(complaints: Iterable[Complaint]) -> int:
    return sum(row.severity is ComplaintSeverity.SERIOUS for row in complaints)


def _median(spans: Iterable[tuple[datetime, datetime | None]]) -> int | None:
    seconds = [(until - since).total_seconds() for since, until in spans if until is not None]
    return round(statistics.median(seconds)) if seconds else None
