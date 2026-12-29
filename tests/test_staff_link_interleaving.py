"""Одноразовые ссылки входа против конкурентной транзакции (аудит #949, PR #960, В2).

`accept_invite` и `accept_password_reset` берут строку ссылки FOR UPDATE и проверяют её
заново: отзыв приглашения или первое принятие ссылки нового пароля, ещё не закоммиченные,
не должны «не успеть» между проверкой и принятием. Без блокировки и повторной проверки
прежние тесты зелёные — двойное принятие приглашения ловит лишь UNIQUE идентичности, а у
ссылки нового пароля второй линии нет. Здесь чередование принудительное: тест держит
строку в открытой транзакции, ждёт, пока принятие встанет на её блокировку, и только
тогда коммитит.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Iterator

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.platform.models import (
    StaffInvite,
    StaffPasswordReset,
    StaffRole,
    Tenant,
    User,
    UserIdentity,
)
from hospitality.platform.staff_invites import ERR_AUTH_INVITE_INVALID, accept_invite, create_invite
from hospitality.platform.staff_password_reset import (
    ERR_AUTH_RESET_INVALID,
    accept_password_reset,
)
from hospitality.platform.staff_superadmin import hash_token, issue_password_reset
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context
from tests.conftest import FakeRateLimitRedis
from tests.test_staff_auth import PASSWORD, RECEPTION, create_staff_user, unique_login

NEW_PASSWORD = "синий трактор поёт 7"  # noqa: S105 — пароль теста


@pytest.fixture(autouse=True)
def _rate_limit() -> Iterator[None]:
    patcher = pytest.MonkeyPatch()
    fake_redis = FakeRateLimitRedis()
    patcher.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: fake_redis)
    yield
    patcher.undo()


@pytest.fixture
async def hotel(canonical_database: None) -> tuple[Tenant, uuid.UUID]:
    async with platform_session_scope() as session:
        tenant = Tenant(slug="hotel-lock", name="Hotel Lock")
        session.add(tenant)
        await session.flush()
    manager_id = await create_staff_user(
        unique_login(), tenant_id=tenant.id, role=StaffRole.MANAGER
    )
    return tenant, manager_id


async def _waits_on[T](holder: AsyncSession, call: Awaitable[T]) -> asyncio.Task[T]:
    """Запустить `call` и дождаться, пока он встанет на блокировку транзакции `holder`."""
    xid = await holder.scalar(
        text("SELECT backend_xid::text FROM pg_stat_activity WHERE pid = pg_backend_pid()")
    )
    assert xid is not None  # у держателя уже есть запись — значит, и номер транзакции
    task = asyncio.ensure_future(call)
    async with platform_session_scope() as probe:
        for _ in range(200):
            waiting = await probe.scalar(
                text(
                    "SELECT count(*) FROM pg_locks WHERE locktype = 'transactionid'"
                    " AND transactionid::text = :xid AND NOT granted"
                ),
                {"xid": xid},
            )
            if waiting or task.done():
                break
            await asyncio.sleep(0.05)
    assert not task.done(), "принятие не ждало транзакцию — проверка без блокировки"
    return task


async def _refused(task: asyncio.Task[object]) -> str:
    with pytest.raises(AppError) as error:
        await task
    return error.value.code


async def _user_count() -> int:
    async with platform_session_scope() as session:
        return int(await session.scalar(select(func.count()).select_from(User)) or 0)


async def test_invite_revoked_while_accepting_is_refused(
    hotel: tuple[Tenant, uuid.UUID],
) -> None:
    """Отзыв держит строку (так её держит `revoke_invite`); принятие ждёт и видит отзыв."""
    tenant, manager_id = hotel
    grant = await create_invite(tenant.id, StaffRole.STAFF, "Ажар", "AZHAR", invited_by=manager_id)
    users_before = await _user_count()

    async with platform_session_scope() as holder:
        invite = await holder.get(StaffInvite, grant.invite_id, with_for_update=True)
        assert invite is not None
        invite.revoked_at = invite.expires_at = utc_now()
        await holder.flush()
        accepting = await _waits_on(holder, accept_invite(grant.invite_token, password=PASSWORD))

    assert await _refused(accepting) == ERR_AUTH_INVITE_INVALID
    assert await _user_count() == users_before
    async with platform_session_scope() as session:
        invite = await session.get(StaffInvite, grant.invite_id)
        assert invite is not None
        assert (invite.accepted_at, invite.accepted_user_id) == (None, None)


async def test_reset_link_used_while_accepting_is_refused(
    hotel: tuple[Tenant, uuid.UUID],
) -> None:
    """Первое принятие ссылки держит строку; второе ждёт и видит её использованной — пароль
    остаётся тем, что задало первое."""
    tenant, manager_id = hotel
    member_id = await create_staff_user(
        unique_login(), tenant_id=tenant.id, role=StaffRole.STAFF, service_keys=RECEPTION
    )
    reset = await issue_password_reset(member_id, tenant.id, actor_user_id=manager_id)

    with tenant_context(tenant.id):
        async with session_scope() as holder:
            row = await holder.scalar(
                select(StaffPasswordReset)
                .where(StaffPasswordReset.token_hash == hash_token(reset.reset_token))
                .with_for_update()
            )
            assert row is not None
            row.used_at = utc_now()
            identity = await holder.get(UserIdentity, row.identity_id)
            assert identity is not None
            first_hash = identity.secret_hash = "first-accept-hash"
            await holder.flush()
            accepting = await _waits_on(
                holder, accept_password_reset(reset.reset_token, password=NEW_PASSWORD)
            )

    assert await _refused(accepting) == ERR_AUTH_RESET_INVALID
    async with platform_session_scope() as session:
        stored = await session.scalar(
            select(UserIdentity.secret_hash).where(UserIdentity.user_id == member_id)
        )
    assert stored == first_hash
