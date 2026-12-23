"""Касса смены на базе (spec 0103 §3–§4, §11 «Редакции»): черновик по полю, фиксация с хэшем,
неизменность замороженного в сервисе и в базе, «Исправить», закрытие, права и изоляция."""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from hospitality.modules.shift_handover import api as handover_api
from hospitality.modules.shift_handover.tests.conftest import (
    PAST,
    TODAY,
    Hotel,
    configure,
    fill,
    make_hotel,
)
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context
from tests.conftest import database_dsn, migrated_database_name  # noqa: F401

MISMATCH = {
    "kind": "mismatch",
    "pms.Банк Альфа": "3 912 780,40",
    "pms.Банк Бета": "268450",
    "terminal.Банк Альфа": "3871365,15",
    "terminal.Банк Бета": "268 450",
    "refund_card": "41000+415,25",
    "x_cash": "968200",
    "count.20000": "31",
    "count.10000": "24",
    "count.5000": "15",
    "count.2000": "12",
    "count.1000": "7",
    "count.500": "4",
    "coins": "200",
}


async def code(call: Any) -> str:
    with pytest.raises(AppError) as caught:
        await call
    return caught.value.code


async def opened(hotel: Hotel) -> handover_api.HandoverRead:
    with tenant_context(hotel.tenant_id):
        return await handover_api.open_handover(hotel.desk, PAST, "day")


async def test_draft_is_saved_field_by_field_and_counted_by_the_server(hotel: Hotel) -> None:
    handover = await opened(hotel)
    assert (handover.status, handover.revision.number) == (handover_api.HandoverStatus.DRAFT, 1)
    assert handover.blank.banks == ("Банк Альфа", "Банк Бета", "Банк Гамма")

    # Двое на стойке вписывают разные поля — ни одно не теряется.
    await fill(hotel, handover.id, {"kind": "mismatch", "pms.Банк Альфа": "100+37"})
    await fill(
        hotel,
        handover.id,
        {"terminal.Банк Альфа": "120", "out.1": " Сдающая А. "},
        hotel.second_desk,
    )
    read = await fill(hotel, handover.id, {"refund_card": "17", "note": "Возврат за 8 декабря"})

    numbers = read.revision.numbers
    assert read.revision.values["pms.Банк Альфа"] == Decimal("137.00")
    assert read.revision.values["terminal.Банк Альфа"] == Decimal("120.00")
    assert read.revision.signers_out == ("Сдающая А.", "", "")
    assert read.revision.note == "Возврат за 8 декабря"
    assert (numbers.difference, numbers.card_check) == (
        Decimal("17.00"),
        handover_api.Check(ok=True, amount=Decimal("0.00")),
    )
    # Пустое значение очищает поле; повторное открытие — тот же черновик.
    await fill(hotel, handover.id, {"refund_card": ""})
    with tenant_context(hotel.tenant_id):
        again = await handover_api.open_handover(hotel.second_desk, PAST, "day")
    assert again.id == handover.id and "refund_card" not in again.revision.values
    assert again.revision.numbers.card_check == handover_api.Check(
        ok=False, amount=Decimal("17.00")
    )


async def test_unknown_field_and_bad_value_are_refused(hotel: Hotel) -> None:
    handover = await opened(hotel)
    with tenant_context(hotel.tenant_id):
        for name, value, expected in (
            ("terminal.Банк Дельта", "100", "ERR-HANDOVER-003"),
            ("count.200", "1", "ERR-HANDOVER-003"),
            ("kind", "maybe", "ERR-HANDOVER-003"),
            ("terminal.Банк Альфа", "сто", "ERR-HANDOVER-004"),
            ("count.500", "2,5", "ERR-HANDOVER-004"),
            ("out.1", "И" * 61, "ERR-HANDOVER-004"),
        ):
            change = handover_api.FieldChange(name=name, value=value)
            assert await code(handover_api.save_field(hotel.desk, handover.id, change)) == expected


async def test_freeze_writes_checks_and_hash_and_the_frozen_revision_never_changes(
    hotel: Hotel,
) -> None:
    handover = await opened(hotel)
    await fill(hotel, handover.id, MISMATCH)
    await fill(hotel, handover.id, {"kind": "match", "terminal.Банк Гамма": "10"})
    with tenant_context(hotel.tenant_id):
        frozen = await handover_api.freeze(hotel.desk, handover.id)
        assert frozen.status is handover_api.HandoverStatus.FROZEN
        assert frozen.revision.frozen_at is not None
        assert len(frozen.revision.content_sha256 or "") == 64
        # «Сходится»: Opera, X-отчёт кассы и примечание с бланка убраны при фиксации.
        assert not [name for name in frozen.revision.values if name.startswith("pms.")]
        assert "x_cash" not in frozen.revision.values
        assert frozen.revision.numbers.card_total == Decimal("3871365.15") + Decimal(
            "268450.00"
        ) + Decimal("10.00") + Decimal("41415.25")
        change = handover_api.FieldChange(name="coins", value="1")
        assert await code(handover_api.save_field(hotel.desk, handover.id, change)) == (
            "ERR-HANDOVER-002"
        )
        assert await code(handover_api.freeze(hotel.desk, handover.id)) == "ERR-HANDOVER-002"

        # Мимо сервиса — тоже нет: триггеры миграции 0125.
        for statement in (
            "UPDATE handover_lines SET amount = 1",
            "DELETE FROM handover_lines",
            "UPDATE handover_revisions SET kind = 'mismatch'",
            "DELETE FROM handover_revisions",
            "DELETE FROM shift_handovers",
        ):
            with pytest.raises(DBAPIError, match="frozen"):
                async with session_scope() as session:
                    await session.execute(text(statement))
        with pytest.raises(DBAPIError, match="frozen"):
            async with session_scope() as session:
                await session.execute(
                    text(
                        "INSERT INTO handover_lines (id, tenant_id, revision_id, source, key,"
                        " amount, currency, origin, updated_by_user_id, updated_at)"
                        " SELECT :id, tenant_id, id, 'count', 'coins', 1, 'KZT', 'manual',"
                        " created_by_user_id, now() FROM handover_revisions"
                    ),
                    {"id": uuid.uuid4()},
                )
        assert (await handover_api.get_handover(hotel.desk, handover.id)) == frozen


async def test_other_explanation_needs_a_note(hotel: Hotel) -> None:
    handover = await opened(hotel)
    await fill(hotel, handover.id, {"kind": "mismatch", "other": "500"})
    with tenant_context(hotel.tenant_id):
        assert await code(handover_api.freeze(hotel.desk, handover.id)) == "ERR-HANDOVER-004"
    await fill(hotel, handover.id, {"note": "Оплата прошла дважды, отмена в банке"})
    with tenant_context(hotel.tenant_id):
        frozen = await handover_api.freeze(hotel.desk, handover.id)
    assert frozen.revision.numbers.other == Decimal("500.00")


async def test_reopen_opens_the_next_revision_and_keeps_the_frozen_one(hotel: Hotel) -> None:
    handover = await opened(hotel)
    await fill(hotel, handover.id, MISMATCH)
    with tenant_context(hotel.tenant_id):
        first = await handover_api.freeze(hotel.desk, handover.id)
        draft = await handover_api.reopen(hotel.second_desk, handover.id, "Опечатка в Бета")
        assert await code(handover_api.reopen(hotel.desk, handover.id)) == "ERR-HANDOVER-002"
    assert (draft.status, draft.revision.number) == (handover_api.HandoverStatus.DRAFT, 2)
    assert draft.revision.values == first.revision.values
    assert draft.revision.correction_reason == "Опечатка в Бета"
    assert draft.revision.frozen_at is None and draft.revision.content_sha256 is None

    await fill(hotel, handover.id, {"terminal.Банк Бета": "268400"})
    with tenant_context(hotel.tenant_id):
        second = await handover_api.freeze(hotel.desk, handover.id)
        async with session_scope() as session:
            hashes = (
                await session.execute(
                    text("SELECT number, content_sha256 FROM handover_revisions ORDER BY number")
                )
            ).all()
    assert hashes == [(1, first.revision.content_sha256), (2, second.revision.content_sha256)]
    assert first.revision.content_sha256 != second.revision.content_sha256
    assert second.revision.numbers.card_check == handover_api.Check(
        ok=False, amount=Decimal("50.00")
    )


async def test_close_on_paper_and_pass_on_paper(hotel: Hotel) -> None:
    handover = await opened(hotel)
    with tenant_context(hotel.tenant_id):
        assert await code(handover_api.sign_on_paper(hotel.desk, handover.id)) == (
            "ERR-HANDOVER-002"
        )
        await handover_api.freeze(hotel.desk, handover.id)
        closed = await handover_api.sign_on_paper(hotel.second_desk, handover.id)
        assert closed.status is handover_api.HandoverStatus.CLOSED
        assert closed.closed_by_user_id == hotel.second_desk.user_id
        assert await code(handover_api.sign_on_paper(hotel.desk, handover.id)) == (
            "ERR-HANDOVER-002"
        )
        # «Передана на бумаге» — только старший; закрытую не отмечают, будущую — тоже.
        assert await code(handover_api.pass_on_paper(hotel.desk, PAST, "night")) == (
            "ERR-HANDOVER-005"
        )
        assert await code(handover_api.pass_on_paper(hotel.senior, PAST, "day")) == (
            "ERR-HANDOVER-002"
        )
        assert await code(handover_api.pass_on_paper(hotel.senior, TODAY, "night")) == (
            "ERR-HANDOVER-004"
        )
        paper = await handover_api.pass_on_paper(hotel.senior, PAST, "night")
        assert paper.status is handover_api.HandoverStatus.PAPER
        change = handover_api.FieldChange(name="coins", value="1")
        assert await code(handover_api.save_field(hotel.desk, paper.id, change)) == (
            "ERR-HANDOVER-002"
        )


async def test_current_shift_and_future_shift(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        current = await handover_api.open_current(hotel.desk)
        assert (current.shift_date, current.shift_key, current.shift_label) == (
            TODAY,
            "day",
            "Дневная",
        )
        assert await code(handover_api.open_handover(hotel.desk, TODAY, "night")) == (
            "ERR-HANDOVER-004"
        )
        assert await code(handover_api.open_handover(hotel.desk, PAST, "evening")) == (
            "ERR-HANDOVER-004"
        )


async def test_section_is_for_reception_and_managers_of_an_enabled_hotel(hotel: Hotel) -> None:
    handover = await opened(hotel)
    other = await make_hotel("hotel-handover-other")
    with tenant_context(hotel.tenant_id):
        assert await code(handover_api.open_current(hotel.maid)) == "ERR-HANDOVER-001"
        assert (await handover_api.get_handover(hotel.manager, handover.id)).id == handover.id
        assert await code(handover_api.list_handovers(hotel.desk)) == "ERR-HANDOVER-005"
    # Чужой отель не видит передачу по id (RLS).
    with tenant_context(other.tenant_id):
        assert await code(handover_api.get_handover(other.desk, handover.id)) == (
            "ERR-HANDOVER-001"
        )
    await configure(hotel.tenant_id, enabled=False)
    with tenant_context(hotel.tenant_id):
        assert await code(handover_api.open_current(hotel.desk)) == "ERR-HANDOVER-001"


async def test_history_marks_unexplained_shifts_red(hotel: Hotel) -> None:
    handover = await opened(hotel)
    await fill(hotel, handover.id, {**MISMATCH, "refund_card": "41000"})
    with tenant_context(hotel.tenant_id):
        await handover_api.freeze(hotel.desk, handover.id)
        night = await handover_api.open_handover(hotel.desk, PAST, "night")
        rows = await handover_api.list_handovers(hotel.senior)
    assert [(row.shift_key, row.red, row.revision) for row in rows] == [
        ("night", False, None),
        ("day", True, 1),
    ]
    assert rows[1].card_unexplained == Decimal("415.25")
    assert rows[1].cash_difference == Decimal("0.00")
    assert rows[0].id == night.id and not rows[1].corrected_after_close


async def test_hotel_deletion_cascades_through_the_frozen_guards(
    hotel: Hotel, migrated_database_name: str
) -> None:
    """Отель удаляется целиком (оффбординг #1191): каскад от `tenants` стражи пропускают."""
    handover = await opened(hotel)
    await fill(hotel, handover.id, MISMATCH)
    with tenant_context(hotel.tenant_id):
        await handover_api.freeze(hotel.desk, handover.id)
    owner = await asyncpg.connect(database_dsn(migrated_database_name))
    try:
        await owner.execute("DELETE FROM tenants WHERE id = $1", hotel.tenant_id)
        left = await owner.fetchval("SELECT count(*) FROM handover_lines")
    finally:
        await owner.close()
    assert left == 0
