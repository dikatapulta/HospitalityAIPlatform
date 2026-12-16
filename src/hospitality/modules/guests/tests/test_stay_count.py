"""Число заселений за окно — счётчик «Проживания» ведомости подписки (spec 0097 §2.1)."""

from __future__ import annotations

import uuid
from datetime import timedelta

from hospitality.modules.guests.api import check_out, count_stays_checked_in_between
from hospitality.modules.guests.tests.conftest import check_in_room
from hospitality.shared.db import utc_now
from hospitality.shared.tenancy import tenant_context


async def test_counts_check_ins_of_the_hotel_in_the_window_any_status(
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    tenant_a, tenant_b = two_tenants
    left_early = await check_in_room(tenant_a, "101")
    await check_in_room(tenant_a, "102")
    await check_in_room(tenant_b, "101")
    with tenant_context(tenant_a):
        await check_out(left_early.stay.id)
    now = utc_now()

    with tenant_context(tenant_a):
        # Ранний выезд проживание не стирает: заселение было.
        assert await count_stays_checked_in_between(now - timedelta(hours=1), now) == 2
        assert await count_stays_checked_in_between(now, now + timedelta(hours=1)) == 0
