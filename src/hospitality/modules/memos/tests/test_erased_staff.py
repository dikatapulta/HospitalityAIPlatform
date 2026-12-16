"""Записки, держащие учётку стёртого сотрудника (spec 0097 §2.3; рунбук subject-requests-staff §8).

Черновик не держит никого; отправленная записка — автора и получателей листа; требование
объяснения — того, кто потребовал, и того, у кого потребовали.
"""

from __future__ import annotations

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.tests.conftest import Hotel, draft, sent_memo
from hospitality.modules.memos.tests.test_demands import demand
from hospitality.shared.tenancy import tenant_context


async def test_sent_memo_and_demand_hold_participants_draft_does_not(hotel: Hotel) -> None:
    people = {
        staff.user_id
        for staff in (hotel.author, hotel.signer_a, hotel.boss, hotel.senior, hotel.outsider)
    }
    with tenant_context(hotel.tenant_id):
        await memos_api.create_draft(hotel.author, draft(hotel))
        assert await memos_api.staff_held_by_memos(people) == set()
        assert await memos_api.staff_held_by_memos(()) == set()

    await sent_memo(hotel, signers=(hotel.signer_a,))
    with tenant_context(hotel.tenant_id):
        assert await memos_api.staff_held_by_memos(people) == {
            hotel.author.user_id,
            hotel.signer_a.user_id,
        }

    await demand(hotel, by=hotel.boss)
    with tenant_context(hotel.tenant_id):
        assert await memos_api.staff_held_by_memos(people) == {
            hotel.author.user_id,
            hotel.signer_a.user_id,
            hotel.boss.user_id,
        }
