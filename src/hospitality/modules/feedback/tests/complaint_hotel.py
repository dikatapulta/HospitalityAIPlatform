"""Отель с жалобами для тестов дела (spec 0119 §11): служба «Работа с гостями» и её люди.

Поверх `conftest.Hotel`: те же ресепшен, хаускипинг и проживание в 512.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select, update

from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.feedback.models import Complaint
from hospitality.modules.feedback.tests.conftest import Hotel, make_hotel
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import TenantConfig, load_tenant_config, store_tenant_config
from hospitality.platform.models import User
from hospitality.platform.staff_actions import StaffActor
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.events import OutboxEvent
from hospitality.shared.tenancy import tenant_context

SERVICE_KEY = "guest-relations"
Source = feedback_api.ComplaintSource
Cause = feedback_api.ComplaintCause
Severity = feedback_api.ComplaintSeverity
State = feedback_api.ComplaintState


@dataclass(frozen=True)
class ComplaintHotel:
    base: Hotel
    service_id: uuid.UUID
    # Сотрудник службы жалоб, ресепшен, горничная и менеджер без служб.
    agent: feedback_api.ComplaintStaff
    reception: feedback_api.ComplaintStaff
    maid: feedback_api.ComplaintStaff
    manager: feedback_api.ComplaintStaff
    conversation_id: uuid.UUID = field(default_factory=uuid.uuid4)

    @property
    def tenant_id(self) -> uuid.UUID:
        return self.base.tenant_id


async def _person(name: str, *keys: str, manager: bool = False) -> feedback_api.ComplaintStaff:
    async with platform_session_scope() as session:
        user = User(display_name=name)
        session.add(user)
        await session.flush()
        actor = StaffActor(user_id=user.id, display_name=name, service_keys=frozenset(keys))
    return feedback_api.ComplaintStaff(actor=actor, is_manager=manager)


async def set_complaints(tenant_id: uuid.UUID, **fields: Any) -> None:
    """Блок `complaints` конфига; без аргументов — включено, служба жалоб."""
    block = {"enabled": True, "service_key": SERVICE_KEY, **fields}
    async with platform_session_scope() as session:
        config = await load_tenant_config(session, tenant_id)
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig.model_validate({**config.model_dump(), "complaints": block}),
        )


async def make_complaint_hotel(slug: str = "complaint-hotel") -> ComplaintHotel:
    base = await make_hotel(slug)
    with tenant_context(base.tenant_id):
        service = await requests_api.create_category(
            requests_api.RequestCategoryCreate(key=SERVICE_KEY, name="Работа с гостями")
        )
    await set_complaints(base.tenant_id)
    return ComplaintHotel(
        base=base,
        service_id=service.id,
        agent=await _person("Дана", SERVICE_KEY),
        reception=await _person("Стойка", "reception"),
        maid=await _person("Горничная", "housekeeping"),
        manager=await _person("Менеджер", manager=True),
    )


async def complain(hotel: ComplaintHotel, **fields: Any) -> feedback_api.ComplaintRead:
    """Жалоба из чата гостя 512; `fields` заменяют поля."""
    data = {
        "source": Source.GUEST_CHAT,
        "client_key": uuid.uuid4().hex,
        "text": "всю ночь шумели соседи",
        "cause": Cause.NOISE,
        "language": "ru",
        "room_number": "512",
        "room_confirmed": True,
        "stay_id": hotel.base.stay_id,
        "conversation_id": hotel.conversation_id,
        **fields,
    }
    with tenant_context(hotel.tenant_id):
        return await feedback_api.open_complaint(feedback_api.ComplaintCreate(**data))


async def cards(hotel: ComplaintHotel) -> list[requests_api.ServiceRequestRead]:
    """Карточки жалоб в очереди, старые первыми."""
    with tenant_context(hotel.tenant_id):
        page = await requests_api.list_requests(limit=100, offset=0)
    found = [r for r in page.items if r.origin is requests_api.ServiceRequestOrigin.COMPLAINT]
    return sorted(found, key=lambda card: card.created_at)


async def event_payloads(hotel: ComplaintHotel, name: str) -> list[dict[str, Any]]:
    async with platform_session_scope() as session:
        rows = await session.scalars(
            select(OutboxEvent)
            .where(OutboxEvent.tenant_id == hotel.tenant_id, OutboxEvent.event_name == name)
            .order_by(OutboxEvent.occurred_at)
        )
        return [row.payload for row in rows]


async def update_row(complaint_id: uuid.UUID, **values: Any) -> None:
    """Состарить дело или смоделировать упавшую запись — прямо в строке."""
    async with session_scope() as session:
        await session.execute(
            update(Complaint).where(Complaint.id == complaint_id).values(**values)
        )
