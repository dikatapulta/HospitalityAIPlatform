"""Что уходит на печать (spec 0103 §8, #1563): последняя обычная редакция и исправления после
закрытия; заменённая «Исправить» редакция листа не имеет, чтение черновика не создаёт."""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from decimal import Decimal

from sqlalchemy import func, select

from hospitality.modules.shift_handover import api as handover_api
from hospitality.modules.shift_handover.models import ShiftHandover
from hospitality.modules.shift_handover.tests.conftest import PAST, Hotel, fill, make_hotel
from hospitality.modules.shift_handover.tests.test_correction import (  # noqa: F401  (фикстура)
    IP,
    code,
    shared_redis,
)
from hospitality.modules.shift_handover.tests.test_revisions import MISMATCH
from hospitality.platform.models import StaffRole
from hospitality.shared.db import session_scope
from hospitality.shared.tenancy import tenant_context
from tests.conftest import FakeRateLimitRedis
from tests.passkey_authenticator import staff_member
from tests.test_staff_auth import PASSWORD


async def test_replaced_revision_has_no_sheet_and_the_draft_is_not_frozen(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        handover = await handover_api.open_handover(hotel.desk, PAST, "day")
        draft = await handover_api.print_handover(hotel.desk, handover.id)
        assert draft.handover.revision.frozen_at is None and draft.printable == (1,)
        await handover_api.freeze(hotel.desk, handover.id)
        await handover_api.reopen(hotel.desk, handover.id)
        # Редакция 1 заменена: подпись под её листом ничего бы не значила.
        reopened = await handover_api.print_handover(hotel.desk, handover.id)
        assert (reopened.handover.revision.number, reopened.printable) == (2, (2,))
        assert await code(handover_api.print_handover(hotel.desk, handover.id, 1)) == (
            "ERR-HANDOVER-001"
        )
        await handover_api.freeze(hotel.desk, handover.id)
        frozen = await handover_api.print_handover(hotel.second_desk, handover.id, 2)
    assert frozen.handover.revision.content_sha256 is not None and frozen.corrects is None


async def test_correction_carries_the_signed_revision_and_its_author(
    hotel: Hotel, shared_redis: FakeRateLimitRedis
) -> None:
    manager = (
        await staff_member(hotel.tenant_id, "hotel-handover", role=StaffRole.MANAGER)
    ).context
    with tenant_context(hotel.tenant_id):
        handover = await handover_api.open_handover(hotel.desk, PAST, "day")
    await fill(hotel, handover.id, {**MISMATCH, "refund_card": "41000"})
    with tenant_context(hotel.tenant_id):
        await handover_api.freeze(hotel.desk, handover.id)
        await handover_api.sign_on_paper(hotel.desk, handover.id)
        request = await handover_api.begin_correction(manager, handover.id)
        answer = handover_api.PasswordAnswer(
            challenge_id=request.challenge_id, password=PASSWORD, client_ip=IP
        )
        await handover_api.complete_correction(manager, handover.id, "Чек нашёлся", answer)
    await fill(hotel, handover.id, {"refund_card": "41415,25"}, hotel.senior)
    with tenant_context(hotel.tenant_id):
        await handover_api.freeze(manager, handover.id)
        printed = await handover_api.print_handover(hotel.desk, handover.id)
        signed = await handover_api.print_handover(hotel.desk, handover.id, 1)
    assert (printed.handover.revision.number, printed.printable) == (2, (1, 2))
    assert printed.corrects is not None and printed.corrects.number == 1
    assert printed.corrects.values["refund_card"] == Decimal("41000.00")
    assert printed.handover.revision.values["refund_card"] == Decimal("41415.25")
    assert printed.corrected_by_user_id == manager.user_id and printed.corrected_at is not None
    assert signed.handover.revision.number == 1 and signed.corrects is None


async def test_print_reads_only_own_hotel_and_creates_nothing(hotel: Hotel) -> None:
    other = await make_hotel("hotel-handover-other")
    with tenant_context(hotel.tenant_id):
        handover = await handover_api.open_handover(hotel.desk, PAST, "day")
        assert await code(handover_api.print_handover(hotel.maid, handover.id)) == (
            "ERR-HANDOVER-001"
        )
        assert await code(handover_api.print_handover(hotel.desk, uuid.uuid4())) == (
            "ERR-HANDOVER-001"
        )
    with tenant_context(other.tenant_id):
        assert await code(handover_api.print_handover(other.desk, handover.id)) == (
            "ERR-HANDOVER-001"
        )
        async with session_scope() as session:
            assert await session.scalar(select(func.count()).select_from(ShiftHandover)) == 0
