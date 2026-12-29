"""Хвосты в редакции кассы и неизменность истории (spec 0103 §5, §8, §11): «Зафиксировать»
снимает открытые и закрытые за смену хвосты без текста — с хэшем; хэш редакции без хвостов
прежний; база отвергает правку истории и снимка, кроме стирания текста; стирание по сроку
и по обращению гостя убирает текст и из истории."""

# ruff: noqa: F811

from __future__ import annotations

import hashlib
from datetime import timedelta

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import DBAPIError

from hospitality.modules.shift_handover import api as handover_api
from hospitality.modules.shift_handover.models import HandoverRevision, ShiftHandover
from hospitality.modules.shift_handover.reading import (
    content_digest,
    latest_revision,
    lines_of,
    texts_of,
)
from hospitality.modules.shift_handover.tail_models import (
    HandoverTailLine,
    ShiftTail,
    ShiftTailEvent,
)
from hospitality.modules.shift_handover.tests.conftest import PAST, Hotel
from hospitality.modules.shift_handover.tests.test_tails import shared_redis  # noqa: F401
from hospitality.platform.models import StaffRole
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context
from tests.conftest import FakeRateLimitRedis
from tests.passkey_authenticator import staff_member
from tests.test_staff_auth import PASSWORD

Kind = handover_api.TailKind
Outcome = handover_api.TailOutcome


def tail(rooms: str, kind: Kind, amount: str = "", text: str = "Суть") -> handover_api.TailInput:
    return handover_api.TailInput(rooms=rooms, kind=kind, amount=amount, text=text)


async def test_freeze_snapshots_open_and_closed_tails_without_text(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        handover = await handover_api.open_handover(hotel.desk, PAST, "day")
        empty = await handover_api.freeze(hotel.desk, handover.id)
        # Без хвостов хэш считается как до хвостов: прежние редакции не меняют код.
        async with session_scope() as session:
            revision = await latest_revision(session, handover.id)
            lines = await lines_of(session, revision.id)
            row = await session.get_one(ShiftHandover, handover.id)
            digest = content_digest(row, revision, revision.kind, texts_of(revision), lines)
            assert revision.content_sha256 == digest
        assert empty.revision.content_sha256 is not None
        await handover_api.reopen(hotel.desk, handover.id)
        opened = await handover_api.open_tail(
            hotel.desk, tail("305", Kind.DEPOSIT, "20000", "Депозит наличными")
        )
        paid = await handover_api.open_tail(hotel.desk, tail("306", Kind.PAY_LATER, "5000"))
        await handover_api.close_tail(hotel.desk, paid.id, Outcome.PAID)
        frozen = await handover_api.freeze(hotel.desk, handover.id)
        async with session_scope() as session:
            snapshot = {
                line.tail_id: line
                for line in await session.scalars(
                    select(HandoverTailLine)
                    .join(HandoverRevision, HandoverRevision.id == HandoverTailLine.revision_id)
                    .where(HandoverRevision.number == 2)
                )
            }
    assert set(snapshot) == {opened.id, paid.id}
    assert snapshot[paid.id].outcome is Outcome.PAID and snapshot[opened.id].outcome is None
    assert snapshot[opened.id].text_sha256 == (
        hashlib.sha256("Депозит наличными".encode()).hexdigest()
    )
    assert frozen.revision.content_sha256 != empty.revision.content_sha256


async def test_history_and_snapshot_refuse_edits_except_text_erasure(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        opened = await handover_api.open_tail(hotel.desk, tail("305", Kind.FINE, "1000"))
        await handover_api.add_note(hotel.desk, opened.id, handover_api.TailNote(text="Звонили"))
        handover = await handover_api.open_handover(hotel.desk, PAST, "day")
        await handover_api.freeze(hotel.desk, handover.id)
        refused = (
            update(ShiftTailEvent).values(field="amount"),
            update(ShiftTailEvent).values(text_ciphertext=b"x"),
            delete(ShiftTailEvent),
            delete(ShiftTail),
            update(HandoverTailLine).values(rooms="999"),
            delete(HandoverTailLine),
        )
        for statement in refused:
            with pytest.raises(DBAPIError, match="immutable|append-only|not deleted"):
                async with session_scope() as session:
                    await session.execute(statement)
        async with session_scope() as session:
            await session.execute(update(ShiftTailEvent).values(text_ciphertext=None))
            revision = await latest_revision(session, handover.id)
            with pytest.raises(DBAPIError, match="immutable"):
                async with session.begin_nested():
                    await session.execute(
                        text(
                            "INSERT INTO handover_tail_lines (id, tenant_id, revision_id, "
                            "tail_id, rooms, kind) VALUES (gen_random_uuid(), :tenant, "
                            ":revision, gen_random_uuid(), '1', 'fine')"
                        ),
                        {"tenant": hotel.tenant_id, "revision": revision.id},
                    )


async def test_erasure_by_guest_request_and_by_term_clears_history_text(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        asked = await handover_api.open_tail(hotel.desk, tail("305", Kind.OTHER, text="Просил"))
        await handover_api.add_note(hotel.desk, asked.id, handover_api.TailNote(text="Примечание"))
        with pytest.raises(AppError) as caught:
            await handover_api.erase_tail_text(hotel.desk, asked.id)
        assert caught.value.code == "ERR-HANDOVER-005"
        erased = await handover_api.erase_tail_text(hotel.senior, asked.id)
        assert erased.text is None
        assert [event.text for event in erased.events if event.event.value == "note"] == [None]
        assert erased.events[-1].event is handover_api.TailEventKind.TEXT_ERASED

        old = await handover_api.open_tail(hotel.desk, tail("306", Kind.FINE, text="Старый"))
        fresh = await handover_api.open_tail(hotel.desk, tail("307", Kind.FINE, text="Новый"))
        closed = await handover_api.open_tail(hotel.desk, tail("308", Kind.FINE, text="Закрыт"))
        await handover_api.close_tail(hotel.desk, closed.id, Outcome.PAID)
        async with session_scope() as session:
            await session.execute(
                update(ShiftTail)
                .where(ShiftTail.id == old.id)
                .values(created_at=utc_now() - timedelta(days=100))
            )
            await session.execute(
                update(ShiftTail)
                .where(ShiftTail.id == closed.id)
                .values(closed_at=utc_now() - timedelta(days=95))
            )
        cleared = await handover_api.clear_expired_tail_texts(utc_now() - timedelta(days=90))
        assert cleared == 2
        assert await handover_api.clear_expired_tail_texts(utc_now() - timedelta(days=90)) == 0
        board = await handover_api.tail_board(hotel.desk)
    texts = {item.id: item.text for item in board.open}
    assert texts[old.id] is None and texts[fresh.id] == "Новый"


async def test_correction_after_close_carries_the_snapshot_of_its_shift(
    hotel: Hotel, shared_redis: FakeRateLimitRedis
) -> None:
    manager = (
        await staff_member(hotel.tenant_id, "hotel-handover", role=StaffRole.MANAGER)
    ).context
    with tenant_context(hotel.tenant_id):
        kept = await handover_api.open_tail(hotel.desk, tail("305", Kind.DEPOSIT, "20000"))
        handover = await handover_api.open_handover(hotel.desk, PAST, "day")
        first = await handover_api.freeze(hotel.desk, handover.id)
        await handover_api.sign_on_paper(hotel.second_desk, handover.id)
        # После закрытия смены хвост закрыли и записали новый — исправлению они не принадлежат.
        await handover_api.close_tail(hotel.desk, kept.id, Outcome.PAID)
        await handover_api.open_tail(hotel.desk, tail("306", Kind.FINE))
        request = await handover_api.begin_correction(manager, handover.id)
        answer = handover_api.PasswordAnswer(
            challenge_id=request.challenge_id, password=PASSWORD, client_ip="10.0.0.8"
        )
        await handover_api.complete_correction(manager, handover.id, "Опечатка в X-отчёте", answer)
        await handover_api.freeze(manager, handover.id)
        async with session_scope() as session:
            rows = list(
                await session.execute(
                    select(
                        HandoverRevision.number, HandoverTailLine.tail_id, HandoverTailLine.outcome
                    )
                    .join(HandoverRevision, HandoverRevision.id == HandoverTailLine.revision_id)
                    .order_by(HandoverRevision.number)
                )
            )
    assert [tuple(row) for row in rows] == [(1, kept.id, None), (2, kept.id, None)]
    assert first.revision.content_sha256 is not None
