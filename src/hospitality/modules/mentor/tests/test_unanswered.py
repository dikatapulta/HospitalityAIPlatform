"""«Без ответа» модуля (spec 0110 §3.3 п. 3, §11; #1613): строка без `user_id`, обрезка,
окно и порядок вкладки, ретеншн тем же проходом, что реплики, и RLS."""

from __future__ import annotations

import uuid
from datetime import timedelta

from sqlalchemy import inspect, update

from hospitality.modules.mentor import api as mentor
from hospitality.modules.mentor.unanswered import MentorUnanswered
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.tenancy import tenant_context


async def _age(question: str, days: int) -> None:
    """Состарить строку вопроса на `days` дней — так проверяются окно и срок."""
    async with session_scope() as session:
        await session.execute(
            update(MentorUnanswered)
            .where(MentorUnanswered.question == question)
            .values(created_at=utc_now() - timedelta(days=days))
        )


def test_row_has_no_user_or_name_column() -> None:
    """Кто спросил, Сервис не помнит: в таблице только вопрос, дата и отель."""
    columns = {column.key for column in inspect(MentorUnanswered).columns}
    assert columns == {"id", "tenant_id", "question", "created_at"}


async def test_recorded_questions_are_listed_newest_first_and_cut(
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    hotel, _ = two_tenants
    long_question = "Сколько минут ждать счёт? " * 40
    with tenant_context(hotel):
        await mentor.record_unanswered("Где хранить зонты гостей?")
        await mentor.record_unanswered(long_question)
        await mentor.record_unanswered("Старый вопрос")
        await _age("Старый вопрос", 10)
        await _age("Где хранить зонты гостей?", 1)

        rows = await mentor.list_unanswered(created_after=utc_now() - timedelta(days=7), limit=500)
        assert [row.question for row in rows] == [
            long_question[: mentor.UNANSWERED_QUESTION_MAX_CHARS],
            "Где хранить зонты гостей?",
        ]
        limited = await mentor.list_unanswered(
            created_after=utc_now() - timedelta(days=30), limit=1
        )
        assert len(limited) == 1


async def test_retention_deletes_questions_older_than_the_cutoff(
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    hotel, _ = two_tenants
    with tenant_context(hotel):
        await mentor.record_unanswered("Старый вопрос")
        await mentor.record_unanswered("Свежий вопрос")
        await _age("Старый вопрос", 91)

        stats = await mentor.delete_expired_mentor_texts(
            created_before=utc_now() - timedelta(days=90)
        )
        again = await mentor.delete_expired_mentor_texts(
            created_before=utc_now() - timedelta(days=90)
        )
        rows = await mentor.list_unanswered(created_after=utc_now() - timedelta(days=365), limit=10)

    assert stats.unanswered_deleted == 1
    assert again.unanswered_deleted == 0  # P-8: повтор работы не находит
    assert [row.question for row in rows] == ["Свежий вопрос"]


async def test_other_tenant_sees_no_questions(two_tenants: tuple[uuid.UUID, uuid.UUID]) -> None:
    hotel_a, hotel_b = two_tenants
    with tenant_context(hotel_a):
        await mentor.record_unanswered("Вопрос отеля A")
    since = utc_now() - timedelta(days=1)
    with tenant_context(hotel_b):
        assert await mentor.list_unanswered(created_after=since, limit=10) == []
        stats = await mentor.delete_expired_mentor_texts(created_before=utc_now() + timedelta(1))
        assert stats.unanswered_deleted == 0
    with tenant_context(hotel_a):
        rows = await mentor.list_unanswered(created_after=since, limit=10)
    assert [row.question for row in rows] == ["Вопрос отеля A"]
