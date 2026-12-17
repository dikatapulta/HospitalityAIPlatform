"""Карточка связи (spec 0108 §3): что отдел видит по связанному запросу другого отдела.

Менеджеру банкетов из запроса на номера нужны число гостей и состояние брони, а не переписка,
список гостей, тарифы и суммы клиента. Поэтому связанный запрос чужого отдела открывается только
так: номер, вид, даты, число гостей и номеров, статус, менеджер, отмеченные шаги брони или зала.
Полную карточку (`get_inquiry`) открывает только тот, кто видит отдел запроса.
"""

from __future__ import annotations

import uuid
from typing import Final

from sqlalchemy import select

from hospitality.modules.sales.access import not_found, sales_config
from hospitality.modules.sales.models import SalesInquiry, SalesMilestone
from hospitality.modules.sales.schemas import SalesActor
from hospitality.modules.sales.steps import STEPS_BY_KIND, MilestoneKey
from hospitality.modules.sales.work_schemas import LinkCard
from hospitality.shared.db import session_scope

# Шаги, по которым видно состояние брони или зала, — без денег, договора и счёта.
STATE_STEPS: Final = frozenset(
    {
        MilestoneKey.OPERA_BLOCK,
        MilestoneKey.OPERA_BOOKING,
        MilestoneKey.ARRIVED,
        MilestoneKey.HALL_HELD,
        MilestoneKey.HALL_CONFIRMED,
        MilestoneKey.EVENT_HELD,
    }
)


async def get_link_card(actor: SalesActor, inquiry_id: uuid.UUID) -> LinkCard:
    """Карточка связи запроса, который сотрудник видит сам или по связи с видимым; иначе 001."""
    await sales_config(actor)
    async with session_scope() as session:
        row = await session.get(SalesInquiry, inquiry_id)
        if row is None:
            raise not_found()
        if not actor.can_view(row.department):
            linked = (
                await session.get(SalesInquiry, row.linked_inquiry_id)
                if row.linked_inquiry_id is not None
                else None
            )
            if linked is None or not actor.can_view(linked.department):
                raise not_found()
        marked = set(
            await session.scalars(
                select(SalesMilestone.key).where(SalesMilestone.inquiry_id == row.id)
            )
        )
        return LinkCard(
            id=row.id,
            number=row.number,
            department=row.department,
            kind=row.kind,
            status=row.status,
            check_in=row.check_in,
            check_out=row.check_out,
            rooms_count=row.rooms_count,
            guests_count=row.guests_count,
            manager_user_id=row.manager_user_id,
            state_steps=[
                key for key in STEPS_BY_KIND[row.kind] if key in STATE_STEPS and key in marked
            ],
        )
