"""«Сообщить о проблеме» — таблица и её сервис (`platform/staff_problem_reports.py`, spec 0097).

Строка без автора; счёт копии — за полуоткрытое окно и только своего отеля (RLS); ретеншн
удаляет строки старше срока текстов, свежие остаются.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

from sqlalchemy import inspect

from hospitality.channels.common.retention import enforce_guest_text_retention
from hospitality.platform.models import Tenant
from hospitality.platform.staff_problem_reports import (
    StaffProblemReport,
    count_reports,
    delete_reports_before,
    list_reports,
    record_report,
)
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.tenancy import tenant_context


async def _tenant(slug: str) -> uuid.UUID:
    async with platform_session_scope() as session:
        tenant = Tenant(slug=slug, name=slug)
        session.add(tenant)
        await session.flush()
        return tenant.id


async def _old_report(tenant_id: uuid.UUID, *, days: int) -> None:
    with tenant_context(tenant_id):
        async with session_scope() as session:
            session.add(
                StaffProblemReport(
                    text="старое", page="home", created_at=utc_now() - timedelta(days=days)
                )
            )


def test_the_row_has_no_author() -> None:
    """Кто написал, Сервис не помнит: ни `user_id`, ни имени в строке нет (spec 0097 §2)."""
    columns = {column.key for column in inspect(StaffProblemReport).columns}
    assert columns == {"id", "tenant_id", "text", "page", "created_at"}


async def test_counts_and_lists_the_hotel_own_reports_only(canonical_database: None) -> None:
    hotel, neighbour = await _tenant("hotel-a"), await _tenant("hotel-b")
    with tenant_context(hotel):
        await record_report("не открывается заявка", "queue")
        await record_report("кнопка не нажимается", "")
    with tenant_context(neighbour):
        await record_report("у соседей", "home")
    now = utc_now()

    with tenant_context(hotel):
        counted = await count_reports(
            created_after=now - timedelta(hours=1), created_before=now + timedelta(seconds=1)
        )
        later = await count_reports(
            created_after=now + timedelta(seconds=1), created_before=now + timedelta(hours=1)
        )
        rows = await list_reports(created_after=now - timedelta(hours=1), limit=10)

    assert counted == 2
    assert later == 0
    assert {(row.text, row.page) for row in rows} == {
        ("кнопка не нажимается", ""),
        ("не открывается заявка", "queue"),
    }


async def test_retention_removes_reports_older_than_the_term(canonical_database: None) -> None:
    hotel = await _tenant("hotel-a")
    term = get_settings().messages_retention_days
    await _old_report(hotel, days=term + 1)
    with tenant_context(hotel):
        await record_report("свежее", "home")

    stats = await enforce_guest_text_retention()

    assert stats.staff_problem_reports_deleted == 1
    with tenant_context(hotel):
        rows = await list_reports(created_after=utc_now() - timedelta(days=term * 2), limit=10)
        assert [row.text for row in rows] == ["свежее"]
        assert await delete_reports_before(utc_now() - timedelta(days=term)) == 0
