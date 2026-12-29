"""Фикстуры тестов модуля sales (spec 0098 §11) — канон `modules/memos/tests/conftest.py`:
общие DB-фикстуры реимпортируются из `tests/conftest.py`.

Отель с включённым разделом: сотрудник и руководитель отдела номеров, менеджер по группам,
сотрудник отдела залов, «смотрит», бухгалтер и сотрудник без отметки. Отметка лежит на членстве,
как её ставит менеджер (`set_member_sales_access`), — проверка менеджера запроса читает её из
базы.

F811 отключён на файл: фикстура-параметр обязана называться как реимпортированная
фикстура — так pytest связывает их.
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import update

from hospitality.modules.sales import api as sales_api
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.config_schema import PmsSource
from hospitality.platform.models import StaffRole, Tenant, TenantMembership, User
from hospitality.platform.sales_config import SalesConfig
from hospitality.platform.staff_actions import StaffActor
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.ports.mailbox import IncomingMail, MailAttachment, MailboxPort, OutgoingMail
from hospitality.shared.ports.virus_scan import VirusScanPort
from hospitality.shared.tenancy import tenant_context
from tests.conftest import (  # noqa: F401  (реимпорт общих фикстур для pytest)
    FakeRateLimitRedis,
    _clean_log_context,
    _frozen_ratelimit_clock,
    _isolated_event_subscribers,
    canonical_database,
    fake_file_storage,
    fake_mailbox,
    fake_virus_scanner,
    migrated_database_name,
)
from tests.passkey_authenticator import staff_member
from tests.test_staff_auth import PASSWORD

TIMEZONE = "Asia/Almaty"


@dataclass(frozen=True)
class Hotel:
    tenant_id: uuid.UUID
    rooms: sales_api.SalesActor
    rooms_head: sales_api.SalesActor
    group_manager: sales_api.SalesActor
    events: sales_api.SalesActor
    viewer: sales_api.SalesActor
    accountant: sales_api.SalesActor
    nobody: sales_api.SalesActor


def hotel_today() -> date:
    return utc_now().astimezone(ZoneInfo(TIMEZONE)).date()


async def configure(
    tenant_id: uuid.UUID,
    *,
    sales_enabled: bool = True,
    pms_source: PmsSource = "manual",
    **sales: Any,
) -> TenantConfig:
    config = TenantConfig(
        profile=HotelProfile(city="Almaty", country_code="KZ"),
        timezone=TIMEZONE,
        default_language="ru",
        pms_source=pms_source,
        sales_enabled=sales_enabled,
        sales=SalesConfig.model_validate(sales),
    )
    async with platform_session_scope() as session:
        await store_tenant_config(session, tenant_id, config)
    return config


async def add_member(tenant_id: uuid.UUID, marks: Sequence[str]) -> sales_api.SalesActor:
    async with platform_session_scope() as session:
        user = User(display_name="Сотрудник продаж")
        session.add(user)
        await session.flush()
        session.add(
            TenantMembership(
                user_id=user.id,
                tenant_id=tenant_id,
                role_key=StaffRole.STAFF,
                sales_access=list(marks),
            )
        )
        user_id = user.id
    return sales_api.SalesActor(
        staff=StaffActor(user_id=user_id, display_name="Сотрудник продаж"),
        access=sales_api.SalesAccess.from_marks(marks),
    )


async def make_hotel(slug: str, **sales: Any) -> Hotel:
    async with platform_session_scope() as session:
        tenant = Tenant(slug=slug, name=slug)
        session.add(tenant)
        await session.flush()
        tenant_id = tenant.id
    group_manager = await add_member(tenant_id, ["rooms:member"])
    sales.setdefault("group_manager_ids", [str(group_manager.user_id)])
    await configure(tenant_id, **sales)
    return Hotel(
        tenant_id=tenant_id,
        rooms=await add_member(tenant_id, ["rooms:member"]),
        rooms_head=await add_member(tenant_id, ["rooms:head"]),
        group_manager=group_manager,
        events=await add_member(tenant_id, ["events:member"]),
        viewer=await add_member(tenant_id, ["viewer"]),
        accountant=await add_member(tenant_id, ["accountant"]),
        nobody=await add_member(tenant_id, []),
    )


def staff_context(
    hotel: Hotel, actor: sales_api.SalesActor, role: StaffRole = StaffRole.STAFF
) -> StaffContext:
    """Вход сотрудника в кабинет — то, из чего кабинет строит `SalesActor`."""
    return StaffContext(
        tenant_id=hotel.tenant_id,
        role_key=role,
        session_id=uuid.uuid4(),
        user_id=actor.user_id,
        display_name=actor.staff.display_name,
        is_platform_admin=False,
        tenant_slug="hotel-sales",
        tenant_name="hotel-sales",
        sales_access=actor.access,
    )


@pytest.fixture
def fake_redis() -> Iterator[FakeRateLimitRedis]:
    """Вызов окна подтверждения живёт между `begin` и `confirm` (канон
    `modules/memos/tests/conftest.fake_redis`: в CI живого Redis нет)."""
    fake = FakeRateLimitRedis()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: fake)
        yield fake


async def signer(hotel: Hotel, marks: Sequence[str]) -> StaffContext:
    """Сотрудник с паролем кабинета и отметкой раздела — тот, кто проходит окно
    подтверждения (`platform/staff_confirm`)."""
    context = (await staff_member(hotel.tenant_id, "hotel-sales")).context
    async with platform_session_scope() as session:
        await session.execute(
            update(TenantMembership)
            .where(
                TenantMembership.user_id == context.user_id,
                TenantMembership.tenant_id == hotel.tenant_id,
            )
            .values(sales_access=list(marks))
        )
    return context.model_copy(update={"sales_access": sales_api.SalesAccess.from_marks(marks)})


def password(request: Any) -> sales_api.PasswordAnswer:
    """Ответ окна паролем: `request` — `ConfirmationRequest` из `begin_…`."""
    return sales_api.PasswordAnswer(
        challenge_id=request.challenge_id, password=PASSWORD, client_ip="10.0.0.9"
    )


@pytest.fixture
async def hotel(canonical_database: None, fake_file_storage: object) -> Hotel:
    return await make_hotel("hotel-sales")


def rooms_inquiry(
    rooms: int = 20, *, days_ahead: int = 30, **fields: Any
) -> sales_api.InquiryCreate:
    check_in = hotel_today() + timedelta(days=days_ahead)
    return sales_api.InquiryCreate.model_validate(
        {
            "department": "rooms",
            "source": "mail",
            "summary": "Группа на конференцию",
            "check_in": check_in,
            "check_out": check_in + timedelta(days=3),
            "rooms_count": rooms,
            **fields,
        }
    )


def quote_draft(
    rooms: int = 30, *, days_ahead: int = 30, price: str = "25000"
) -> sales_api.QuoteDraftInput:
    """Черновик версии с одной строкой номеров (spec 0106 §2) — расчёт запроса."""
    check_in = hotel_today() + timedelta(days=days_ahead)
    return sales_api.QuoteDraftInput.model_validate(
        {
            "lines": [
                {
                    "kind": "room",
                    "room_type": "Стандарт",
                    "rooms": rooms,
                    "check_in": check_in,
                    "check_out": check_in + timedelta(days=5),
                    "price": price,
                }
            ]
        }
    )


async def create(
    hotel: Hotel, data: sales_api.InquiryCreate, actor: sales_api.SalesActor | None = None
) -> sales_api.InquiryRead:
    with tenant_context(hotel.tenant_id):
        return await sales_api.create_inquiry(actor or hotel.rooms, data)


class MailboxJournal(MailboxPort, Protocol):
    """Fake-ящик в порту (`tests/conftest.fake_mailbox`): адаптер модулю недоступен (контракт 2
    import-linter), тесту нужны ещё и правки «ящика»: письмо клиента, «Отправленные», сбои."""

    def deliver(self, tenant_id: uuid.UUID, mailbox: str, mail: IncomingMail) -> None: ...

    def sent(self, tenant_id: uuid.UUID, mailbox: str) -> dict[str, OutgoingMail]: ...

    def reject_next_send(self, tenant_id: uuid.UUID, mailbox: str) -> None: ...

    def break_next_send(
        self,
        tenant_id: uuid.UUID,
        mailbox: str,
        *,
        delivered: bool,
        sent_folder_readable: bool = True,
    ) -> None: ...

    def set_available(self, available: bool) -> None: ...


class ScannerControl(VirusScanPort, Protocol):
    """Fake-антивирус в порту (`tests/conftest.fake_virus_scanner`): недоступен или видит
    заданную сигнатуру."""

    unavailable: bool

    def add_signature(self, marker: bytes, name: str) -> None: ...


ROOMS_MAILBOX = "sales@hotel.test"
EVENTS_MAILBOX = "events@hotel.test"
MAILBOXES = [
    {"department": "rooms", "address": ROOMS_MAILBOX},
    {"department": "events", "address": EVENTS_MAILBOX},
]


@pytest.fixture
async def mail_hotel(
    canonical_database: None, fake_file_storage: object, fake_mailbox: object
) -> Hotel:
    """Отель с общими ящиками отдела номеров и отдела залов (spec 0100 §3)."""
    return await make_hotel("hotel-sales", mailboxes=MAILBOXES)


def letter(
    message_id: str,
    *,
    sender: str = "client@company.test",
    subject: str = "Группа на конференцию",
    text: str = "Нужно 20 номеров на 3 ночи",
    mailbox: str = ROOMS_MAILBOX,
    reply_to: str | None = None,
    attachments: Sequence[MailAttachment] = (),
    minutes_ago: int = 5,
) -> IncomingMail:
    """Письмо клиента в ящик отдела; `reply_to` — ответ в цепочку письма с этим Message-ID."""
    return IncomingMail(
        message_id=f"<{message_id}@company.test>",
        from_address=sender,
        to_addresses=(mailbox,),
        subject=subject,
        text=text,
        received_at=datetime.now(UTC) - timedelta(minutes=minutes_ago),
        in_reply_to=reply_to,
        attachments=tuple(attachments),
    )
