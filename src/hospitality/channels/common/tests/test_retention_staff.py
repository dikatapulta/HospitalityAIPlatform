"""Обезличивание стёртой учётки проходом ретеншна (spec 0105, issue #964).

Следы сотрудника в таблицах модулей ставятся SQL'ом: модели модулей каналам не видны
(контракт R-5), а писать их боевыми путями — десяток экранов кабинета ради одной колонки.
"""

from __future__ import annotations

import secrets
import uuid
from datetime import timedelta
from typing import NoReturn

import pytest
from sqlalchemy import select, text
from structlog.testing import capture_logs

from hospitality.channels.common import retention_staff
from hospitality.channels.common.retention import (
    ERR_CHANNEL_RETENTION_FAILED,
    RETENTION_HEARTBEAT,
    enforce_guest_text_retention,
)
from hospitality.channels.common.tests.test_retention import RETENTION_DAYS, _make_request
from hospitality.modules.memos import api as memos_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import (
    MembershipStatus,
    StaffAction,
    StaffActionLog,
    StaffInvite,
    StaffRole,
    Tenant,
    TenantMembership,
    User,
    UserIdentity,
    UserIdentityKind,
)
from hospitality.platform.staff_credentials import (
    parse_password_external_id,
    password_external_id,
    released_password_external_id,
)
from hospitality.platform.staff_erasure import FORMER_STAFF_NAME
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.heartbeat import read_heartbeat_age_seconds
from hospitality.shared.tenancy import tenant_context
from tests.test_staff_auth import create_staff_user, unique_login

NAME = "Анна Смирнова"
# Следов на отель: заявки (две), путь номера, бронь, запрос АВР, черновик АВР, журнал,
# приглашение, этаж, оценка «Тренировки».
FOOTPRINT = (2, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1)
NONE_LEFT = (0,) * len(FOOTPRINT)


async def _configure(tenant_id: uuid.UUID, days: int = 90) -> None:
    config = TenantConfig(
        profile=HotelProfile(city="Almaty", country_code="KZ"),
        timezone="Asia/Almaty",
        default_language="ru",
        erased_staff_retention_days=days,
    )
    async with platform_session_scope() as session:
        await store_tenant_config(session, tenant_id, config)


async def _also_member(user_id: uuid.UUID, tenant_id: uuid.UUID, *, active: bool = False) -> None:
    """Вторая учётка-членство в другом отеле — со своим логином."""
    async with platform_session_scope() as session:
        session.add(
            UserIdentity(
                user_id=user_id,
                kind=UserIdentityKind.PASSWORD,
                external_id=password_external_id(tenant_id, unique_login().upper()),
            )
        )
        session.add(
            TenantMembership(
                user_id=user_id,
                tenant_id=tenant_id,
                role_key=StaffRole.STAFF,
                status=MembershipStatus.ACTIVE if active else MembershipStatus.REVOKED,
            )
        )


async def _erase(user_id: uuid.UUID, *, days_ago: int) -> None:
    """Как `erase_member`: статус, дата и отозванные членства (spec 0044 §5)."""
    async with platform_session_scope() as session:
        await session.execute(
            text("UPDATE users SET status = 'erased', erased_at = :at WHERE id = :id"),
            {"at": utc_now() - timedelta(days=days_ago), "id": user_id},
        )
        await session.execute(
            text(
                "UPDATE tenant_memberships SET status = 'revoked'"
                " WHERE user_id = :id AND status = 'active'"
            ),
            {"id": user_id},
        )


async def _footprint(tenant_id: uuid.UUID, user_id: uuid.UUID) -> list[uuid.UUID]:
    """Следы сотрудника во всех таблицах §2.2; вернуть id двух его заявок."""
    requests = [(await _make_request(tenant_id, age_days=1)).id for _ in range(2)]
    now = utc_now()
    values = {"t": tenant_id, "u": user_id, "n": NAME, "now": now, "act": uuid.uuid4()}
    with tenant_context(tenant_id):
        async with session_scope() as session:
            await session.execute(
                text(
                    "UPDATE service_requests SET claimed_by_user_id = :u,"
                    " claimed_by_display_name = :n, closed_by_user_id = :u,"
                    " closed_by_display_name = :n, paid_by_user_id = :u, paid_by_display_name = :n,"
                    " directed_to_user_id = :u, directed_to_display_name = :n"
                    " WHERE id = ANY(:ids)"
                ),
                {**values, "ids": requests},
            )
            for sql in (
                "INSERT INTO room_turnovers (id, tenant_id, room_number, status, reported_at,"
                " created_at, updated_at, reported_by_user_id, reported_by_display_name,"
                " cleaned_by_user_id, cleaned_by_display_name)"
                " VALUES (gen_random_uuid(), :t, '305', 'accepted', :now, :now, :now,"
                " :u, :n, :u, :n)",
                "INSERT INTO table_bookings (id, tenant_id, request_id, client_key, restaurant_key,"
                " restaurant_names, booking_at, party_size, guest_language, created_at, updated_at,"
                " answered_by_user_id, answered_by_display_name) VALUES (gen_random_uuid(), :t,"
                " gen_random_uuid(), 'k1', 'main', '{}'::jsonb, :now, 2, 'ru', :now, :now, :u, :n)",
                "INSERT INTO act_requests (id, tenant_id, request_id, request_created, stay_id,"
                " guest_identity_id, client_key, guest_language, room_number, check_in_at,"
                " check_out_at, edited_fields, extraction_state, created_at, checked_by_user_id,"
                " checked_by_display_name) VALUES (:act, :t, gen_random_uuid(), true,"
                " gen_random_uuid(), gen_random_uuid(), 'k2', 'ru', '305', :now, :now, '{}',"
                " 'done', :now, :u, :n)",
                "INSERT INTO work_completion_acts (id, tenant_id, act_request_id, number,"
                " composed_on, total, created_at, created_by_user_id, created_by_display_name)"
                " VALUES (gen_random_uuid(), :t, :act, '1', current_date, 100, :now, :u, :n)",
                "INSERT INTO housekeeping_floor_assignments"
                " (tenant_id, user_id, floor, assigned_at) VALUES (:t, :u, 2, :now)",
                "INSERT INTO mentor_quiz_answers (id, tenant_id, user_id, article_number,"
                " chapter_number, chapter_title, grade, created_at)"
                " VALUES (gen_random_uuid(), :t, :u, '1.1', 1, 'Глава', 'correct', :now)",
                "INSERT INTO mentor_conversations (id, tenant_id, user_id, mode, created_at,"
                " updated_at) VALUES (gen_random_uuid(), :t, :u, 'lesson', :now, :now)",
                "INSERT INTO mentor_lesson_items (id, tenant_id, user_id, article_number,"
                " article_digest, step, correct_streak, due_on, last_shown_on, updated_at)"
                " VALUES (gen_random_uuid(), :t, :u, '1', '', 'new', 0, current_date,"
                " current_date, :now)",
                "INSERT INTO mentor_lesson_days (id, tenant_id, user_id, lesson_on, articles)"
                " VALUES (gen_random_uuid(), :t, :u, current_date, '[]'::jsonb)",
            ):
                await session.execute(text(sql), values)
            session.add(
                StaffActionLog(
                    actor_user_id=user_id,
                    actor_login="ANNA",
                    action=StaffAction.REQUEST_CLAIMED,
                    subject_user_id=user_id,
                    subject_name=NAME,
                    subject_name_to="Анна С.",
                )
            )
    async with platform_session_scope() as session:
        session.add(
            StaffInvite(
                tenant_id=tenant_id,
                role_key=StaffRole.STAFF,
                invited_name=NAME,
                login="ANNA",
                token_hash=secrets.token_hex(32),
                invited_by=user_id,
                expires_at=now,
                accepted_at=now,
                accepted_user_id=user_id,
            )
        )
    return requests


async def _left(tenant_id: uuid.UUID) -> tuple[int, ...]:
    """Сколько следов с именем, логином или строкой осталось в отеле — по таблицам FOOTPRINT."""
    queries = (
        "SELECT count(*) FROM service_requests WHERE claimed_by_display_name IS NOT NULL"
        " OR closed_by_display_name IS NOT NULL OR paid_by_display_name IS NOT NULL"
        " OR directed_to_display_name IS NOT NULL",
        "SELECT count(*) FROM room_turnovers WHERE reported_by_display_name IS NOT NULL"
        " OR cleaned_by_display_name IS NOT NULL",
        "SELECT count(*) FROM table_bookings WHERE answered_by_display_name IS NOT NULL",
        "SELECT count(*) FROM act_requests WHERE checked_by_display_name IS NOT NULL",
        "SELECT count(*) FROM work_completion_acts WHERE created_by_display_name IS NOT NULL",
        "SELECT count(*) FROM staff_action_log WHERE actor_login IS NOT NULL"
        " OR subject_name IS NOT NULL OR subject_name_to IS NOT NULL",
        "SELECT count(*) FROM staff_invites WHERE tenant_id = :t"
        " AND (login IS NOT NULL OR invited_name <> :former)",
        "SELECT count(*) FROM housekeeping_floor_assignments",
        "SELECT count(*) FROM mentor_quiz_answers",
        "SELECT count(*) FROM mentor_conversations",
        "SELECT count(*) FROM mentor_lesson_items",
        "SELECT count(*) FROM mentor_lesson_days",
    )
    with tenant_context(tenant_id):
        async with session_scope() as session:
            return tuple(
                [
                    (await session.scalar(text(sql), {"t": tenant_id, "former": FORMER_STAFF_NAME}))
                    or 0
                    for sql in queries
                ]
            )


async def _account(user_id: uuid.UUID) -> tuple[str, list[str]]:
    async with platform_session_scope() as session:
        user = await session.get(User, user_id)
        assert user is not None
        logins = await session.scalars(
            select(UserIdentity.external_id)
            .where(UserIdentity.user_id == user_id)
            .order_by(UserIdentity.external_id)
        )
        return user.display_name, list(logins)


async def _staff(tenant_id: uuid.UUID) -> uuid.UUID:
    return await create_staff_user(
        unique_login(), tenant_id=tenant_id, role=StaffRole.STAFF, display_name=NAME
    )


@pytest.mark.parametrize(
    ("hotel_days", "erased_days_ago", "anonymized"),
    [(90, 91, True), (90, 89, False), (30, 31, True)],
)
async def test_erased_staff_is_anonymized_after_the_hotel_term(
    demo_tenant: uuid.UUID, hotel_days: int, erased_days_ago: int, anonymized: bool
) -> None:
    """Срок отеля истёк — имена и логины ушли отовсюду, учётка «Бывший сотрудник», логин вне
    формата и свободен; не истёк — ничего не тронуто. Повторный прогон — нули (P-8)."""
    await _configure(demo_tenant, hotel_days)
    user_id = await _staff(demo_tenant)
    await _footprint(demo_tenant, user_id)
    await _erase(user_id, days_ago=erased_days_ago)

    stats = await enforce_guest_text_retention(RETENTION_DAYS)

    name, logins = await _account(user_id)
    if not anonymized:
        assert await _left(demo_tenant) == FOOTPRINT
        assert name == NAME and parse_password_external_id(logins[0]) is not None
        assert (stats.erased_staff_records_cleared, stats.erased_accounts_anonymized) == (0, 0)
        return
    assert await _left(demo_tenant) == NONE_LEFT
    assert (name, logins) == (
        FORMER_STAFF_NAME,
        [released_password_external_id(demo_tenant, user_id)],
    )
    assert parse_password_external_id(logins[0]) is None
    assert stats.erased_staff_records_cleared > 0 and stats.erased_accounts_anonymized == 1
    assert stats.tenants_failed == 0
    again = await enforce_guest_text_retention(RETENTION_DAYS)
    assert (again.erased_staff_records_cleared, again.erased_accounts_anonymized) == (0, 0)


async def test_hotel_without_config_is_skipped(demo_tenant: uuid.UUID) -> None:
    """Срок отеля неизвестен — короче него не стираем (§2.1): ни снимков, ни учётки."""
    user_id = await _staff(demo_tenant)
    await _footprint(demo_tenant, user_id)
    await _erase(user_id, days_ago=400)

    with capture_logs() as logs:
        stats = await enforce_guest_text_retention(RETENTION_DAYS)

    assert await _left(demo_tenant) == FOOTPRINT
    assert (await _account(user_id))[0] == NAME
    assert stats.tenants_failed == 0
    assert any(log["event"] == "erased_staff_config_unavailable" for log in logs)


async def test_dispute_hold_keeps_names_on_that_request_only(demo_tenant: uuid.UUID) -> None:
    """Удержание держит имена своей заявки, пока не истекло; соседняя обезличена (§2.4)."""
    await _configure(demo_tenant)
    user_id = await _staff(demo_tenant)
    held, other = await _footprint(demo_tenant, user_id)
    await _erase(user_id, days_ago=91)
    with tenant_context(demo_tenant):
        async with session_scope() as session:
            await session.execute(
                text("UPDATE service_requests SET staff_names_hold_until = :until WHERE id = :id"),
                {"until": utc_now() + timedelta(days=30), "id": held},
            )

    await enforce_guest_text_retention(RETENTION_DAYS)

    with tenant_context(demo_tenant):
        async with session_scope() as session:
            rows = await session.execute(
                text("SELECT id, claimed_by_display_name FROM service_requests")
            )
            kept = {request_id: claimed for request_id, claimed in rows}
    assert (kept[held], kept[other]) == (NAME, None)
    assert await _left(demo_tenant) == (1,) + NONE_LEFT[1:]

    with tenant_context(demo_tenant):
        async with session_scope() as session:
            await session.execute(
                text("UPDATE service_requests SET staff_names_hold_until = :until WHERE id = :id"),
                {"until": utc_now() - timedelta(minutes=1), "id": held},
            )
    await enforce_guest_text_retention(RETENTION_DAYS)
    assert await _left(demo_tenant) == NONE_LEFT


async def test_memo_participation_holds_the_account_not_the_snapshots(
    demo_tenant: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Записка с участием держит имя и логин учётки, но не снимки в истории (§2.3)."""
    await _configure(demo_tenant)
    user_id = await _staff(demo_tenant)
    await _footprint(demo_tenant, user_id)
    await _erase(user_id, days_ago=91)

    async def held(user_ids: object) -> set[uuid.UUID]:
        return {user_id}

    monkeypatch.setattr(memos_api, "staff_held_by_memos", held)
    stats = await enforce_guest_text_retention(RETENTION_DAYS)

    assert await _left(demo_tenant) == NONE_LEFT
    assert (await _account(user_id))[0] == NAME
    assert stats.erased_accounts_anonymized == 0


async def test_each_hotel_counts_its_own_term(two_tenants: tuple[uuid.UUID, uuid.UUID]) -> None:
    """Изоляция отелей (P-4): у A срок истёк — снимки A обезличены, у B нет — снимки B целы, и
    учётку держит B; активное членство где-либо держит учётку и после всех сроков."""
    hotel_a, hotel_b = two_tenants
    await _configure(hotel_a, 30)
    await _configure(hotel_b, 365)
    user_id = await _staff(hotel_a)
    await _also_member(user_id, hotel_b)
    await _footprint(hotel_a, user_id)
    await _footprint(hotel_b, user_id)
    await _erase(user_id, days_ago=31)

    await enforce_guest_text_retention(RETENTION_DAYS)

    assert await _left(hotel_a) == NONE_LEFT
    assert await _left(hotel_b) == FOOTPRINT
    assert (await _account(user_id))[0] == NAME

    await _erase(user_id, days_ago=400)
    await _also_member(user_id, (await _third_hotel()), active=True)
    await enforce_guest_text_retention(RETENTION_DAYS)
    assert await _left(hotel_b) == NONE_LEFT
    assert (await _account(user_id))[0] == NAME


async def _third_hotel() -> uuid.UUID:
    async with platform_session_scope() as session:
        tenant = Tenant(slug="hotel-c", name="Hotel C")
        session.add(tenant)
        await session.flush()
        tenant_id = tenant.id
    await _configure(tenant_id)
    return tenant_id


async def _broken(*_args: object, **_kwargs: object) -> NoReturn:
    raise RuntimeError("relation does not exist")


async def test_failed_module_step_does_not_stop_the_others(
    demo_tenant: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Шаг заявок падает: остальные таблицы обезличены, сбой назван по шагу, отель упавший."""
    await _configure(demo_tenant)
    user_id = await _staff(demo_tenant)
    await _footprint(demo_tenant, user_id)
    await _erase(user_id, days_ago=91)
    monkeypatch.setattr(requests_api, "clear_erased_staff_names", _broken)

    with capture_logs() as logs:
        stats = await enforce_guest_text_retention(RETENTION_DAYS)

    assert await _left(demo_tenant) == (2,) + NONE_LEFT[1:]
    assert (stats.steps_failed, stats.tenants_failed) == (1, 1)
    failures = [log for log in logs if log["event"] == "guest_text_retention_failed"]
    assert [(log["step"], log["error_code"]) for log in failures] == [
        ("erased_staff:requests", ERR_CHANNEL_RETENTION_FAILED)
    ]


async def test_failed_account_step_is_logged_and_withholds_the_heartbeat(
    demo_tenant: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Шаг учётки падает после обхода отелей: снимки обезличены, сбой назван `erased_accounts`
    без отеля, пульса прогона нет — следующий прогон повторит (§2.5)."""
    await _configure(demo_tenant)
    user_id = await _staff(demo_tenant)
    await _footprint(demo_tenant, user_id)
    await _erase(user_id, days_ago=91)
    monkeypatch.setattr(retention_staff, "anonymize_erased_accounts", _broken)

    with capture_logs() as logs:
        stats = await enforce_guest_text_retention(RETENTION_DAYS)

    assert await _left(demo_tenant) == NONE_LEFT
    assert (await _account(user_id))[0] == NAME
    assert (stats.steps_failed, stats.tenants_failed, stats.erased_accounts_anonymized) == (1, 0, 0)
    failures = [log for log in logs if log["event"] == "guest_text_retention_failed"]
    assert [(log["step"], log["error_code"]) for log in failures] == [
        ("erased_accounts", ERR_CHANNEL_RETENTION_FAILED)
    ]
    assert await read_heartbeat_age_seconds(RETENTION_HEARTBEAT) is None
