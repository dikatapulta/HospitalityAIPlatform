"""Исправление закрытой передачи (spec 0103 §4, §11 «Редакции»): только старший, с
подтверждением и причиной; передача остаётся закрытой, пометка в списке смен постоянна —
даже когда после исправления проверки сошлись."""

# ruff: noqa: F811

from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import pytest

from hospitality.modules.shift_handover import api as handover_api
from hospitality.modules.shift_handover.tests.conftest import PAST, Hotel, fill
from hospitality.modules.shift_handover.tests.test_revisions import MISMATCH
from hospitality.platform.models import StaffRole
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context
from tests.conftest import FakeRateLimitRedis
from tests.passkey_authenticator import staff_member
from tests.test_staff_auth import PASSWORD

IP = "10.0.0.9"


@pytest.fixture
def shared_redis() -> Iterator[FakeRateLimitRedis]:
    """Один фейк Redis на тест: вызов подтверждения живёт между `begin` и `complete`
    (канон `modules/timesheet/tests/test_periods.py`)."""
    fake = FakeRateLimitRedis()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: fake)
        yield fake


async def code(call: Any) -> str:
    with pytest.raises(AppError) as caught:
        await call
    return caught.value.code


async def test_correction_after_close_needs_senior_confirmation_and_stays_marked(
    hotel: Hotel, shared_redis: FakeRateLimitRedis
) -> None:
    manager = (
        await staff_member(hotel.tenant_id, "hotel-handover", role=StaffRole.MANAGER)
    ).context
    with tenant_context(hotel.tenant_id):
        handover = await handover_api.open_handover(hotel.desk, PAST, "day")
    await fill(hotel, handover.id, {**MISMATCH, "refund_card": "41000"})
    with tenant_context(hotel.tenant_id):
        assert await code(handover_api.begin_correction(manager, handover.id)) == (
            "ERR-HANDOVER-002"
        )
        await handover_api.freeze(hotel.desk, handover.id)
        await handover_api.sign_on_paper(hotel.second_desk, handover.id)
        assert await code(handover_api.begin_correction(hotel.desk, handover.id)) == (
            "ERR-HANDOVER-005"
        )
        request = await handover_api.begin_correction(manager, handover.id)
        answer = handover_api.PasswordAnswer(
            challenge_id=request.challenge_id, password=PASSWORD, client_ip=IP
        )
        assert await code(handover_api.complete_correction(manager, handover.id, "  ", answer)) == (
            "ERR-HANDOVER-004"
        )
        draft = await handover_api.complete_correction(
            manager, handover.id, "Возврат по Альфе нашёлся в чеках", answer
        )
        assert draft.status is handover_api.HandoverStatus.CLOSED
        assert (draft.revision.number, draft.revision.after_close) == (2, True)
        assert draft.revision.frozen_at is None
        # Пока исправление открыто, второго не начать.
        assert await code(handover_api.begin_correction(manager, handover.id)) == (
            "ERR-HANDOVER-002"
        )

    # Поля и фиксация исправления — тоже только старшему, а не всему ресепшену (sec#61).
    change = handover_api.FieldChange(name="refund_card", value="1")
    with tenant_context(hotel.tenant_id):
        assert await code(handover_api.save_field(hotel.desk, handover.id, change)) == (
            "ERR-HANDOVER-005"
        )
        assert await code(handover_api.freeze(hotel.desk, handover.id)) == "ERR-HANDOVER-005"

    await fill(hotel, handover.id, {"refund_card": "41415,25"}, hotel.senior)
    with tenant_context(hotel.tenant_id):
        corrected = await handover_api.freeze(manager, handover.id)
        rows = await handover_api.list_handovers(hotel.senior)
    assert corrected.status is handover_api.HandoverStatus.CLOSED
    assert corrected.revision.numbers.card_check == handover_api.Check(
        ok=True, amount=Decimal("0.00")
    )
    (row,) = rows
    assert (row.revision, row.red, row.corrected_after_close) == (2, False, True)
    assert row.card_unexplained_before == Decimal("415.25")
    assert row.cash_difference_before == Decimal("0.00")
