"""Отметка доступа к «Продажам» и правила отдела (spec 0098 §9, §10, #1512): значение отметки,
запись на членство, чтение в `StaffContext`, пункт меню кабинета, проверки `SalesConfig`."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from pydantic import ValidationError

from hospitality.platform.config import HotelProfile, TenantConfig
from hospitality.platform.models import StaffRole, Tenant, TenantMembership, User
from hospitality.platform.sales_access import (
    SalesAccess,
    SalesDepartment,
    SalesLevel,
    SalesPermission,
)
from hospitality.platform.sales_config import DEFAULT_LOST_REASONS, SalesConfig, SalesWorkingHours
from hospitality.platform.staff_auth import ERR_AUTH_USER_NOT_FOUND, StaffContext
from hospitality.platform.staff_sales_access import (
    load_member_sales_access,
    set_member_sales_access,
)
from hospitality.platform.staff_team import ERR_AUTH_SUPERADMIN_TARGET
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.staff_portal.shell import nav_items
from tests.conftest import FakeRateLimitRedis
from tests.passkey_authenticator import staff_member

pytestmark = pytest.mark.usefixtures("canonical_database")


def test_marks_round_trip_and_rights() -> None:
    access = SalesAccess.from_marks(["viewer", "events:member", "rooms:member", "rooms:head"])
    assert (access.rooms, access.events, access.viewer) == (
        SalesLevel.HEAD,
        SalesLevel.MEMBER,
        True,
    )
    assert access.marks() == ["rooms:head", "events:member", "viewer"]
    assert SalesAccess.from_marks(access.marks()) == access
    assert access.is_head(SalesDepartment.ROOMS) and not access.is_head(SalesDepartment.EVENTS)
    # Незнакомая строка (образ новее) пропускается: откат доступа не расширяет.
    assert SalesAccess.from_marks(["spa:head", "rooms:boss", "x"]) == SalesAccess()
    assert not SalesAccess().has_any


P = SalesPermission
ROOMS, EVENTS = SalesDepartment.ROOMS, SalesDepartment.EVENTS


def test_levels_are_permission_sets_of_spec_0108() -> None:
    member = SalesAccess(rooms=SalesLevel.MEMBER)
    assert member.permissions(ROOMS) == {P.WORK, P.CONFIRM_PAYMENT, P.TRANSFER_ACCOUNTING}
    assert member.permissions(EVENTS) == frozenset()
    assert SalesAccess(events=SalesLevel.HEAD).permissions(EVENTS) == frozenset(SalesPermission)
    viewer = SalesAccess(viewer=True)
    assert viewer.permissions(ROOMS) == viewer.permissions(EVENTS) == {P.FINANCE}
    accountant = SalesAccess.from_marks(["accountant"])
    assert accountant.has_any and accountant.visible_departments == frozenset(SalesDepartment)
    assert accountant.permissions(EVENTS) == {
        P.CONFIRM_PAYMENT,
        P.TRANSFER_ACCOUNTING,
        P.FINANCE,
    }
    assert not accountant.can_edit(ROOMS)


def test_overrides_on_top_of_the_level() -> None:
    access = SalesAccess.from_marks(["rooms:member", "+export_pd", "-confirm_payment"])
    assert access.marks() == ["rooms:member", "+export_pd", "-confirm_payment"]
    assert access.has(P.EXPORT_PD, ROOMS) and not access.has(P.CONFIRM_PAYMENT, ROOMS)
    # Добавленное действует только там, где есть уровень: «смотрит» правами не обрастает.
    viewer = SalesAccess.from_marks(["viewer", "+approve_price", "-finance"])
    assert viewer.permissions(ROOMS) == frozenset() and viewer.has_any
    # «Оставить подтверждение оплаты только бухгалтеру» — снять у сотрудников (spec 0108 §3).
    assert not SalesAccess.from_marks(["accountant", "-confirm_payment"]).has(
        P.CONFIRM_PAYMENT, EVENTS
    )
    # `work` задаёт уровень; незнакомое и противоречивое при чтении — пропуск или снятие.
    assert SalesAccess.from_marks(["+work", "+spa", "-"]) == SalesAccess()
    both = SalesAccess.from_marks(["rooms:member", "+export_pd", "-export_pd"])
    assert both.removed == {P.EXPORT_PD} and both.added == frozenset()
    with pytest.raises(ValidationError):
        SalesAccess(added=frozenset({P.WORK}))
    with pytest.raises(ValidationError):
        SalesAccess(added=frozenset({P.ASSIGN}), removed=frozenset({P.ASSIGN}))
    longest = max((mark for p in SalesPermission for mark in (f"+{p}", f"-{p}")), key=len)
    assert len(longest) <= 32  # колонка VARCHAR(32)[] (миграция 0113)


def test_viewer_sees_both_departments_and_edits_none() -> None:
    viewer = SalesAccess(viewer=True)
    assert viewer.has_any and viewer.departments == frozenset()
    assert viewer.visible_departments == frozenset(SalesDepartment)
    assert not viewer.can_edit(SalesDepartment.ROOMS)
    member = SalesAccess(rooms=SalesLevel.MEMBER)
    assert member.can_view(SalesDepartment.ROOMS) and not member.can_view(SalesDepartment.EVENTS)


def test_sales_config_defaults_are_spec_section_10() -> None:
    rules = SalesConfig()
    assert (rules.group_min_rooms, rules.first_reply_minutes, rules.silence_days) == (10, 120, 3)
    assert (rules.hold_days, rules.prepayment_days, rules.comp_rooms_per) == (None, None, None)
    assert (rules.final_list_days, rules.client_retention_days) == (3, 1095)
    assert rules.group_price_needs_approval and not rules.group_uses_agreement_rate
    assert rules.working_hours.weekdays == (1, 2, 3, 4, 5)
    assert (rules.working_hours.start, rules.working_hours.end) == ("10:00", "19:00")
    assert [item.label for item in rules.lost_reasons][-1] == "Другое"
    assert rules.lost_reason_label("same_group") == "Группа пришла через другого заказчика"
    assert rules.lost_reason_label("nope") is None
    assert len(DEFAULT_LOST_REASONS) == 9
    # «Дубль» ставит объединение (#1602): подпись есть и у отеля, чей список его не называет.
    own = SalesConfig.model_validate({"lost_reasons": [{"key": "price", "label": "Цена"}]})
    assert rules.lost_reason_label("duplicate") == own.lost_reason_label("duplicate") == "Дубль"


@pytest.mark.parametrize(
    "fields",
    [
        {"lost_reasons": []},
        {"lost_reasons": [{"key": "a", "label": "A"}, {"key": "a", "label": "B"}]},
        {"client_segments": [{"key": f"s{n}", "label": "S"} for n in range(31)]},
        {"group_manager_ids": [str(uuid.UUID(int=1))] * 2},
        {"booking_category_key": "Not A Key"},
        {"group_min_rooms": 1},
        {"working_hours": {"start": "19:00", "end": "10:00"}},
        {"working_hours": {"weekdays": [0]}},
        {"surprise": 1},
    ],
)
def test_sales_config_rejects(fields: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        SalesConfig.model_validate(fields)


def test_working_hours_sorted() -> None:
    assert SalesWorkingHours(weekdays=(5, 1, 3)).weekdays == (1, 3, 5)


async def _tenant(slug: str) -> uuid.UUID:
    async with platform_session_scope() as session:
        tenant = Tenant(slug=slug, name=slug)
        session.add(tenant)
        await session.flush()
        return tenant.id


async def _member(tenant_id: uuid.UUID, *, admin: bool = False) -> uuid.UUID:
    async with platform_session_scope() as session:
        user = User(display_name="Сотрудник", is_platform_admin=admin)
        session.add(user)
        await session.flush()
        session.add(
            TenantMembership(user_id=user.id, tenant_id=tenant_id, role_key=StaffRole.STAFF)
        )
        return user.id


async def test_set_and_load_member_sales_access() -> None:
    tenant_id = await _tenant("hotel-sales-access")
    other_tenant = await _tenant("hotel-sales-access-2")
    user_id = await _member(tenant_id)
    assert await load_member_sales_access(user_id, tenant_id) == SalesAccess()
    assert await load_member_sales_access(user_id, other_tenant) is None
    access = SalesAccess(
        rooms=SalesLevel.HEAD, viewer=True, removed=frozenset({P.TRANSFER_ACCOUNTING})
    )
    for _ in range(2):  # повтор — без изменений
        await set_member_sales_access(user_id, tenant_id, access, actor_user_id=user_id)
    assert await load_member_sales_access(user_id, tenant_id) == access
    await set_member_sales_access(user_id, tenant_id, SalesAccess(), actor_user_id=user_id)
    assert await load_member_sales_access(user_id, tenant_id) == SalesAccess()
    with pytest.raises(AppError) as error:
        await set_member_sales_access(user_id, other_tenant, access, actor_user_id=user_id)
    assert error.value.code == ERR_AUTH_USER_NOT_FOUND
    admin_id = await _member(tenant_id, admin=True)
    with pytest.raises(AppError) as error:
        await set_member_sales_access(admin_id, tenant_id, access, actor_user_id=user_id)
    assert error.value.code == ERR_AUTH_SUPERADMIN_TARGET


@pytest.fixture
def fake_redis() -> Iterator[FakeRateLimitRedis]:
    fake = FakeRateLimitRedis()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: fake)
        yield fake


@pytest.mark.usefixtures("fake_redis")
async def test_staff_context_reads_mark_and_menu_follows_it() -> None:
    slug = "hotel-sales-menu"
    tenant_id = await _tenant(slug)
    member = await staff_member(tenant_id, slug)
    plain = member.context
    assert plain.sales_access == SalesAccess()
    await set_member_sales_access(
        plain.user_id, tenant_id, SalesAccess(events=SalesLevel.MEMBER), actor_user_id=plain.user_id
    )
    # Отметка читается при входе вместе с членством, как уровень.
    marked = (await staff_member(tenant_id, slug, staff_login=member.login)).context
    assert marked.sales_access == SalesAccess(events=SalesLevel.MEMBER)
    config = TenantConfig(
        profile=HotelProfile(city="Almaty", country_code="KZ"),
        timezone="Asia/Almaty",
        default_language="ru",
        sales_enabled=True,
    )
    assert _sales_items(marked, config) == [("Продажи", f"/staff/{slug}/sales")]
    assert _sales_items(plain, config) == []  # отметки нет — пункта нет
    assert _sales_items(marked, config.model_copy(update={"sales_enabled": False})) == []


def _sales_items(staff: StaffContext, config: TenantConfig) -> list[tuple[str, str]]:
    return [
        (item["title"], item["href"]) for item in nav_items(staff, config) if item["key"] == "sales"
    ]
