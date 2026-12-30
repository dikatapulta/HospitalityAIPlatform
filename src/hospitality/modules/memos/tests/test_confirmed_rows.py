"""Подтверждённые строки база не даёт править и удалять (миграция 0165, #1917): отметки исполнения,
изменения банкета, стандарты и подписи — от имени приложения. Исправление имени по обращению
сотрудника и удаление по сроку проходят."""

from __future__ import annotations

import uuid

import asyncpg
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.banquet_models import MemoBanquetChange, MemoBanquetStandard
from hospitality.modules.memos.execution_models import MemoExecution
from hospitality.modules.memos.models import MemoSignature
from hospitality.modules.memos.tests.banquet import (
    CANCEL,
    SERVICE,
    approve,
    approved,
    close,
    norm,
    set_up,
    standard,
)
from hospitality.modules.memos.tests.conftest import Hotel, act, sent_memo
from hospitality.modules.memos.tests.payment import SIGN, card, execution
from hospitality.platform.staff_confirm import ProofStatus
from hospitality.shared.db import session_scope
from hospitality.shared.tenancy import tenant_context
from tests.conftest import database_dsn


async def _run(hotel: Hotel, statement: str) -> None:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(text(statement))


async def _refused(hotel: Hotel, *statements: str) -> None:
    for statement in statements:
        with pytest.raises(DBAPIError, match="insert-only|immutable|not deleted"):
            await _run(hotel, statement)


async def _cancelled(hotel: Hotel) -> uuid.UUID:
    """Записка банкета, снятого с исполнения: есть отметки, закрытие, стандарты и подписи."""
    await set_up(hotel)
    memos = await approved(hotel)
    await close(hotel, memos[SERVICE], CANCEL)
    return memos[SERVICE]


async def test_marks_and_banquet_changes_are_insert_only(hotel: Hotel) -> None:
    await _cancelled(hotel)
    await _refused(
        hotel,
        "UPDATE memo_executions SET step_key = 'till'",
        "UPDATE memo_executions SET reason_ciphertext = NULL, signer_name = 'Другой'",
        "UPDATE memo_executions SET marked_at = marked_at - interval '1 day'",
        "DELETE FROM memo_executions",
        "UPDATE memo_banquet_changes SET kind = 'changed'",
        "UPDATE memo_banquet_changes SET proof_ciphertext = ''",
        "DELETE FROM memo_banquet_changes",
    )


async def test_standard_is_only_approved(hotel: Hotel) -> None:
    """Предложенной версии числа не меняют и не удаляют её, утвердить — можно; утверждённая — вся
    как была."""
    await set_up(hotel)
    proposed = memos_api.KitchenRules(cooks=norm(40, "90000"))
    waiting = await standard(hotel, proposed, approved=False)
    await _refused(
        hotel,
        "UPDATE memo_banquet_standards SET rules = '{}' WHERE approved_at IS NULL",
        "UPDATE memo_banquet_standards SET version = 9, approved_at = now()"
        " WHERE approved_at IS NULL",
        "DELETE FROM memo_banquet_standards WHERE approved_at IS NULL",
    )
    await approve(hotel, waiting)
    await _refused(
        hotel,
        "UPDATE memo_banquet_standards SET rules = '{}'",
        "UPDATE memo_banquet_standards SET approved_at = NULL",
        "UPDATE memo_banquet_standards SET approved_by_id = proposed_by_id",
        "DELETE FROM memo_banquet_standards",
    )
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            left = await session.scalar(
                select(func.count())
                .select_from(MemoBanquetStandard)
                .where(MemoBanquetStandard.approved_at.is_not(None))
            )
    assert left == 4


async def test_signed_row_is_immutable_and_unsigned_is_not(hotel: Hotel) -> None:
    memo_id = await sent_memo(hotel)
    await act(hotel, hotel.signer_a, memo_id, SIGN)
    signed = f"memo_id = '{memo_id}' AND signed_at IS NOT NULL"
    await _refused(
        hotel,
        f"UPDATE memo_signatures SET response = 'rejected' WHERE {signed}",
        f"UPDATE memo_signatures SET signed_at = NULL WHERE {signed}",
        f"UPDATE memo_signatures SET user_id = '{hotel.outsider.user_id}' WHERE {signed}",
        f"DELETE FROM memo_signatures WHERE {signed}",
    )
    # Очередь ещё не подписавших держит код отправки и правки черновика, а не запрет.
    await _run(
        hotel, f"DELETE FROM memo_signatures WHERE memo_id = '{memo_id}' AND signed_at IS NULL"
    )
    assert len((await card(hotel, hotel.author, memo_id)).signatures) == 2


async def test_name_is_corrected_by_the_runbook(hotel: Hotel) -> None:
    """SQL рунбука subject-requests-staff §4: имя исправлено, доказательства сходятся."""
    memo_id = await _cancelled(hotel)
    for table in ("memo_signatures", "memo_executions", "memo_banquet_changes"):
        await _run(
            hotel,
            f"UPDATE {table} SET signer_name = 'Верное Имя' WHERE tenant_id = '{hotel.tenant_id}'"
            f" AND user_id = '{hotel.author.user_id}' AND signer_name IS NOT NULL",
        )
    await _run(hotel, "UPDATE memo_banquet_standards SET approver_job_title = 'Директор'")
    found = await card(hotel, hotel.author, memo_id)
    author = next(row for row in found.signatures if row.stage is None)
    assert (author.signer_name, author.proof_status) == ("Верное Имя", ProofStatus.VERIFIED)
    [mark] = (await execution(hotel, memo_id)).history
    assert (mark.signer_name, mark.proof_status) == ("Верное Имя", ProofStatus.PASSWORD_ONLY)


async def test_hotel_deletion_cascades_through_the_guards(
    hotel: Hotel, migrated_database_name: str
) -> None:
    """Отель удаляется целиком (оффбординг #1191): каскад от `tenants` запреты пропускают."""
    await _cancelled(hotel)
    owner = await asyncpg.connect(database_dsn(migrated_database_name))
    models = (MemoExecution, MemoBanquetChange, MemoBanquetStandard, MemoSignature)
    counts = [f"SELECT count(*) FROM {model.__tablename__}" for model in models]
    try:
        assert all([await owner.fetchval(count) for count in counts])
        await owner.execute("DELETE FROM tenants WHERE id = $1", hotel.tenant_id)
        assert [await owner.fetchval(count) for count in counts] == [0, 0, 0, 0]
    finally:
        await owner.close()
