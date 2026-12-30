"""Подтверждение коллеги паролем на общем экране (ADR-008 §8, ADR-034 п. 4, #1565).

Пароль подписанта вводят в чужой сессии: она остаётся прежней, в доказательстве — способ и
чья сессия; опечатки не запирают входы отеля, а запертый вход не запирает подпись;
недозволенное действие, посторонний и сам вошедший — отказ; подписант узнаёт пушем.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Awaitable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from prometheus_client import generate_latest
from sqlalchemy import func, select, update

from hospitality.integrations.web_push import FakeWebPushAdapter
from hospitality.platform import staff_push
from hospitality.platform.models import (
    MembershipStatus,
    StaffRole,
    StaffSession,
    Tenant,
    TenantMembership,
)
from hospitality.platform.staff_auth import deactivate_user, login
from hospitality.platform.staff_confirm import (
    ConfirmationMethod,
    ConfirmationProof,
    ConfirmationSubject,
    ProofStatus,
    begin_confirmation,
    confirm_with_password,
    content_sha256,
    take_challenge,
    verify_proof,
)
from hospitality.platform.staff_confirm_colleague import (
    COLLEAGUE_PUSH_TITLE,
    announce_colleague_confirmation,
    begin_colleague_confirmation,
    confirm_with_colleague_password,
)
from hospitality.platform.staff_credentials import (
    ERR_AUTH_LOGIN_RATE_LIMITED,
    reserve_login_attempt,
)
from hospitality.platform.staff_devices import StaffKnownDevice
from hospitality.platform.staff_passkeys import ERR_AUTH_CONFIRMATION_FAILED, prove_password
from hospitality.platform.staff_password_reset import accept_password_reset
from hospitality.platform.staff_superadmin import issue_password_reset
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.ports.web_push import b64url_encode, set_web_push, web_push_or_none
from hospitality.shared.tenancy import tenant_context
from hospitality.tools.alerter_login import read_login_rejected
from tests.conftest import FakeRateLimitRedis
from tests.passkey_authenticator import StaffMember, staff_member
from tests.test_staff_auth import PASSWORD, create_staff_user, unique_login
from tests.test_staff_superadmin import create_superadmin

HOTEL_IP = "ip-hotel"  # один внешний адрес на стойку, персонал и гостей
WRONG = "wrong-password!"


@pytest.fixture
def fake_redis(monkeypatch: pytest.MonkeyPatch) -> FakeRateLimitRedis:
    """Счётчики попыток — в памяти, часы бюджета стоят: граница 10-минутного окна посреди
    теста обнулила бы счёт, и тест падал бы раз в сотню прогонов."""
    fake = FakeRateLimitRedis()
    monkeypatch.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: fake)
    monkeypatch.setattr(
        "hospitality.platform.staff_credentials.time", SimpleNamespace(time=lambda: 1_800_000_000.0)
    )
    return fake


@pytest.fixture
def two_attempts(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("STAFF_LOGIN_RATE_LIMIT_ATTEMPTS", "2")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def fake_push() -> Iterator[FakeWebPushAdapter]:
    previous = web_push_or_none()
    adapter = FakeWebPushAdapter()
    set_web_push(adapter)
    yield adapter
    set_web_push(previous)


async def _hotel(slug: str) -> Tenant:
    async with platform_session_scope() as session:
        row = Tenant(slug=slug, name=slug)
        session.add(row)
        await session.flush()
        return row


@pytest.fixture
async def tenant(canonical_database: None, fake_redis: FakeRateLimitRedis) -> Tenant:
    return await _hotel("hotel-a")


def _subject(tenant: Tenant, text: str = "редакция 1", shared: bool = True) -> ConfirmationSubject:
    return ConfirmationSubject(
        tenant_id=tenant.id,
        record_id=uuid.UUID(int=14),
        action="handover_accept",
        content_sha256=content_sha256(text),
        shared_screen=shared,
    )


async def _confirm(
    desk: StaffMember,
    signer_user_id: uuid.UUID,
    subject: ConfirmationSubject,
    password: str = PASSWORD,
) -> ConfirmationProof:
    request = await begin_colleague_confirmation(desk.context, subject, signer_user_id)
    assert request.options_json is None  # ключ устройства — только в своей сессии
    return await confirm_with_colleague_password(
        desk.context,
        subject,
        signer_user_id=signer_user_id,
        challenge_id=request.challenge_id,
        password=password,
    )


async def _refusal(call: Awaitable[object]) -> tuple[str, str | None]:
    with pytest.raises(AppError) as error:
        await call
    return error.value.code, (error.value.details or [{}])[0].get("reason")


async def _count(model: type[StaffSession] | type[StaffKnownDevice], user_id: uuid.UUID) -> int:
    async with platform_session_scope() as session:
        return (
            await session.scalar(
                select(func.count()).select_from(model).where(model.user_id == user_id)
            )
        ) or 0


async def test_colleague_confirms_and_desk_session_stays(tenant: Tenant) -> None:
    """Вошедший тот же, у подписанта ни новой сессии, ни знакомого устройства; в
    доказательстве — пароль и чья сессия; вызов одноразовый."""
    desk = await staff_member(tenant.id, tenant.slug)
    signer_id = await create_staff_user(unique_login(), tenant_id=tenant.id, role=StaffRole.STAFF)
    subject = _subject(tenant)
    request = await begin_colleague_confirmation(desk.context, subject, signer_id)
    proof = await confirm_with_colleague_password(
        desk.context,
        subject,
        signer_user_id=signer_id,
        challenge_id=request.challenge_id,
        password=PASSWORD,
    )

    assert (proof.method, proof.session_user_id) == (
        ConfirmationMethod.PASSWORD,
        desk.context.user_id,
    )
    stored = ConfirmationProof.model_validate_json(proof.model_dump_json())
    assert stored == proof
    assert await verify_proof(subject, stored, signer_user_id=signer_id) is (
        ProofStatus.PASSWORD_ONLY
    )
    async with platform_session_scope() as session:
        row = await session.get(StaffSession, desk.context.session_id)
    assert row is not None and row.revoked_at is None and row.user_id == desk.context.user_id
    assert (await _count(StaffSession, signer_id), await _count(StaffKnownDevice, signer_id)) == (
        0,
        0,
    )
    again = confirm_with_colleague_password(
        desk.context,
        subject,
        signer_user_id=signer_id,
        challenge_id=request.challenge_id,
        password=PASSWORD,
    )
    assert await _refusal(again) == (ERR_AUTH_CONFIRMATION_FAILED, "expired")


async def test_typos_do_not_lock_hotel_logins(
    tenant: Tenant, fake_redis: FakeRateLimitRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Опечатки у стойки исчерпали свой бюджет — а все входы отеля с того же адреса открыты:
    подписанту, вошедшему и третьему; ни одного ключа бюджетов входа попытки не тронули."""
    limits = {
        "STAFF_LOGIN_RATE_LIMIT_ATTEMPTS": "2",
        "STAFF_LOGIN_IP_RATE_LIMIT_ATTEMPTS": "1",
        "STAFF_LOGIN_IP_FLOOD_RATE_LIMIT_ATTEMPTS": "1",
    }
    for name, value in limits.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    try:
        desk = await staff_member(tenant.id, tenant.slug)
        signer = await staff_member(tenant.id, tenant.slug)
        third = await staff_member(tenant.id, tenant.slug)
        fake_redis.counters.clear()
        subject = _subject(tenant)
        for _ in range(2):
            assert await _refusal(_confirm(desk, signer.context.user_id, subject, WRONG)) == (
                ERR_AUTH_CONFIRMATION_FAILED,
                "password",
            )
        # Верный пароль сверх бюджета уже не поможет — подбор остановлен.
        assert (await _refusal(_confirm(desk, signer.context.user_id, subject)))[0] == (
            ERR_AUTH_LOGIN_RATE_LIMITED
        )
        scopes = {key.split(":")[1] for key in fake_redis.counters}
        assert scopes == {"staff_colleague_account", "staff_colleague_session"}
        for member in (signer, desk, third):
            await login(tenant.id, member.login, PASSWORD, client_ip=HOTEL_IP)
        # И свой пароль подписанта в своей сессии — тоже.
        own = await begin_confirmation(signer.context, subject)
        await confirm_with_password(
            signer.context,
            subject,
            challenge_id=own.challenge_id,
            password=PASSWORD,
            client_ip=HOTEL_IP,
            device_token=None,
        )
    finally:
        get_settings.cache_clear()


async def test_attempts_count_by_signer_and_by_desk_session(
    tenant: Tenant, two_attempts: None
) -> None:
    """Одна сессия не перебирает пароли всей смены, а один пароль — с нескольких экранов;
    чужой перебор с формы входа (#402) подпись не запирает; успех бюджет не тратит."""
    desk = await staff_member(tenant.id, tenant.slug)
    other_desk = await staff_member(tenant.id, tenant.slug)
    first, second, third = [await staff_member(tenant.id, tenant.slug) for _ in range(3)]
    subject = _subject(tenant)
    for _ in range(3):
        await _confirm(desk, first.context.user_id, subject)

    await _refusal(_confirm(desk, first.context.user_id, subject, WRONG))
    await _refusal(_confirm(desk, second.context.user_id, subject, WRONG))
    assert (await _refusal(_confirm(desk, third.context.user_id, subject)))[0] == (
        ERR_AUTH_LOGIN_RATE_LIMITED
    )
    await _confirm(other_desk, third.context.user_id, subject)  # у другого экрана — свой

    await _refusal(_confirm(other_desk, first.context.user_id, subject, WRONG))
    fresh = await staff_member(tenant.id, tenant.slug)
    assert (await _refusal(_confirm(fresh, first.context.user_id, subject)))[0] == (
        ERR_AUTH_LOGIN_RATE_LIMITED
    )

    for _ in range(2):
        attempt = await reserve_login_attempt(tenant.id, third.login, "ip-guest")
        await attempt.failed(known_login=True)
    assert (await _refusal(reserve_login_attempt(tenant.id, third.login, HOTEL_IP)))[0] == (
        ERR_AUTH_LOGIN_RATE_LIMITED
    )
    await _confirm(fresh, third.context.user_id, subject)


async def test_only_declared_actions_and_real_colleagues(tenant: Tenant) -> None:
    desk = await staff_member(tenant.id, tenant.slug)
    manager = await staff_member(tenant.id, tenant.slug, role=StaffRole.MANAGER)
    signer = await staff_member(tenant.id, tenant.slug)
    gone = await staff_member(tenant.id, tenant.slug)
    await deactivate_user(gone.context.user_id, actor_user_id=manager.context.user_id)
    superadmin_id, _ = await create_superadmin(tenant.id, "ROOTADM")
    other = await _hotel("hotel-b")
    stranger = await staff_member(other.id, other.slug)
    # Из этого отеля убран, а учётку держит другой (#162): здесь он больше не коллега.
    moved = await staff_member(tenant.id, tenant.slug)
    async with platform_session_scope() as session:
        await session.execute(
            update(TenantMembership)
            .where(TenantMembership.user_id == moved.context.user_id)
            .values(status=MembershipStatus.REVOKED)
        )
        session.add(
            TenantMembership(
                user_id=moved.context.user_id, tenant_id=other.id, role_key=StaffRole.STAFF
            )
        )
    subject = _subject(tenant)

    undeclared = _subject(tenant, shared=False)
    assert ConfirmationSubject(**undeclared.model_dump(exclude={"shared_screen"})) == undeclared
    assert undeclared.digest() == subject.digest()  # правило способа, а не содержимое
    assert await _refusal(
        begin_colleague_confirmation(desk.context, undeclared, signer.context.user_id)
    ) == (ERR_AUTH_CONFIRMATION_FAILED, "shared_screen")
    foreign = subject.model_copy(update={"tenant_id": other.id})
    assert await _refusal(
        begin_colleague_confirmation(desk.context, foreign, signer.context.user_id)
    ) == (ERR_AUTH_CONFIRMATION_FAILED, "foreign_tenant")
    for refused in (
        desk.context.user_id,  # у вошедшего — своё подтверждение, под бюджетами входа
        gone.context.user_id,
        moved.context.user_id,
        superadmin_id,
        stranger.context.user_id,
        uuid.uuid4(),
    ):
        assert await _refusal(begin_colleague_confirmation(desk.context, subject, refused)) == (
            ERR_AUTH_CONFIRMATION_FAILED,
            "signer",
        )
    # Вызов открыт, но с тех пор подписанта отключили; действие без объявления — и здесь.
    request = await begin_colleague_confirmation(desk.context, subject, signer.context.user_id)

    def finish(shown: ConfirmationSubject) -> Awaitable[ConfirmationProof]:
        return confirm_with_colleague_password(
            desk.context,
            shown,
            signer_user_id=signer.context.user_id,
            challenge_id=request.challenge_id,
            password=PASSWORD,
        )

    assert (await _refusal(finish(undeclared)))[1] == "shared_screen"
    await deactivate_user(signer.context.user_id, actor_user_id=manager.context.user_id)
    assert (await _refusal(finish(subject)))[1] == "signer"


async def test_challenge_belongs_to_signer_session_and_content(tenant: Tenant) -> None:
    desk = await staff_member(tenant.id, tenant.slug)
    other_desk = await staff_member(tenant.id, tenant.slug)
    first, second = [await staff_member(tenant.id, tenant.slug) for _ in range(2)]
    shown = _subject(tenant)
    for session, signer, subject in (
        (other_desk, first, shown),
        (desk, second, shown),
        (desk, first, _subject(tenant, "редакция 2")),
    ):
        request = await begin_colleague_confirmation(desk.context, shown, first.context.user_id)
        assert await _refusal(
            confirm_with_colleague_password(
                session.context,
                subject,
                signer_user_id=signer.context.user_id,
                challenge_id=request.challenge_id,
                password=PASSWORD,
            )
        ) == (ERR_AUTH_CONFIRMATION_FAILED, "expired")


async def test_no_open_challenge_answers_same_for_any_password(
    tenant: Tenant, fake_redis: FakeRateLimitRedis
) -> None:
    """Вызова нет — выдуман, израсходован или открыт другой сессией: ответ один, пароль не
    сверяется, и бюджет попыток цел."""
    desk = await staff_member(tenant.id, tenant.slug)
    other_desk = await staff_member(tenant.id, tenant.slug)
    signer = await staff_member(tenant.id, tenant.slug)
    subject = _subject(tenant)

    def finish(challenge_id: str, password: str) -> Awaitable[ConfirmationProof]:
        return confirm_with_colleague_password(
            desk.context,
            subject,
            signer_user_id=signer.context.user_id,
            challenge_id=challenge_id,
            password=password,
        )

    fake_redis.counters.clear()
    for password in (PASSWORD, WRONG):
        foreign = await begin_colleague_confirmation(
            other_desk.context, subject, signer.context.user_id
        )
        for challenge_id in ("made-up", foreign.challenge_id):
            assert await _refusal(finish(challenge_id, password)) == (
                ERR_AUTH_CONFIRMATION_FAILED,
                "expired",
            )
    assert fake_redis.counters == {}

    # Неверный пароль расходует вызов: верный по нему уже не проходит, нужен новый.
    request = await begin_colleague_confirmation(desk.context, subject, signer.context.user_id)
    assert (await _refusal(finish(request.challenge_id, WRONG)))[1] == "password"
    assert (await _refusal(finish(request.challenge_id, PASSWORD)))[1] == "expired"
    await _confirm(desk, signer.context.user_id, subject)


async def test_challenge_is_spent_before_password_is_checked(
    tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """К началу сверки вызов уже погашен: параллельный ответ по нему её исход не меняет."""
    desk = await staff_member(tenant.id, tenant.slug)
    signer = await staff_member(tenant.id, tenant.slug)
    subject = _subject(tenant)
    request = await begin_colleague_confirmation(desk.context, subject, signer.context.user_id)
    parallel: list[str | None] = []

    async def prove_while_other_answer_comes(*args: Any) -> bool:
        spent = take_challenge(
            subject,
            request.challenge_id,
            user_id=signer.context.user_id,
            session_id=desk.context.session_id,
        )
        parallel.append((await _refusal(spent))[1])
        return await prove_password(*args)

    monkeypatch.setattr(
        "hospitality.platform.staff_confirm_colleague.prove_password",
        prove_while_other_answer_comes,
    )
    proof = await confirm_with_colleague_password(
        desk.context,
        subject,
        signer_user_id=signer.context.user_id,
        challenge_id=request.challenge_id,
        password=PASSWORD,
    )
    assert (parallel, proof.nonce) == (["expired"], request.challenge_id)


async def test_wrong_password_counts_as_rejected_login(tenant: Tenant) -> None:
    """Отказы у стойки видит линия подбора (ERR-OPS-020); верный пароль и истёкший вызов — нет."""
    desk = await staff_member(tenant.id, tenant.slug)
    signer = await staff_member(tenant.id, tenant.slug)
    subject = _subject(tenant)

    def rejected() -> float:
        return read_login_rejected(generate_latest().decode())

    before = rejected()
    await _confirm(desk, signer.context.user_id, subject)
    expired = confirm_with_colleague_password(
        desk.context,
        subject,
        signer_user_id=signer.context.user_id,
        challenge_id="made-up",
        password=WRONG,
    )
    await _refusal(expired)
    assert rejected() == before
    await _refusal(_confirm(desk, signer.context.user_id, subject, WRONG))
    assert rejected() == before + 1


async def test_store_down_means_no_confirmation(
    tenant: Tenant, fake_redis: FakeRateLimitRedis
) -> None:
    """Redis недоступен — бюджет попыток не считается, поэтому и вызова нет: 503."""
    desk = await staff_member(tenant.id, tenant.slug)
    signer = await staff_member(tenant.id, tenant.slug)
    fake_redis.fail = True
    with pytest.raises(AppError) as error:
        await begin_colleague_confirmation(desk.context, _subject(tenant), signer.context.user_id)
    assert (error.value.code, error.value.status_code) == (ERR_AUTH_CONFIRMATION_FAILED, 503)


async def test_password_set_by_reset_link_is_marked_in_proof(tenant: Tenant) -> None:
    """Время сброса — подписанта, а не вошедшего (spec 0077 §4)."""
    desk = await staff_member(tenant.id, tenant.slug)
    manager = await staff_member(tenant.id, tenant.slug, role=StaffRole.MANAGER)
    signer_id = await create_staff_user(unique_login(), tenant_id=tenant.id, role=StaffRole.STAFF)
    reset = await issue_password_reset(signer_id, tenant.id, actor_user_id=manager.context.user_id)
    await accept_password_reset(reset.reset_token, password="new-horse-battery-staple")
    proof = await _confirm(desk, signer_id, _subject(tenant), "new-horse-battery-staple")
    assert proof.password_reset_at is not None


async def _phone(tenant_id: uuid.UUID, user_id: uuid.UUID) -> str:
    public = (
        ec.generate_private_key(ec.SECP256R1())
        .public_key()
        .public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    )
    endpoint = f"https://fcm.googleapis.com/fcm/send/{uuid.uuid4().hex}"
    with tenant_context(tenant_id):
        await staff_push.save_subscription(
            user_id, endpoint, b64url_encode(public), b64url_encode(os.urandom(16))
        )
    return endpoint


async def test_signer_is_told_on_every_phone(tenant: Tenant, fake_push: FakeWebPushAdapter) -> None:
    """Пуш — подписанту, на телефоны всех его отелей, и никому больше; сбой не поднимается."""
    desk = await staff_member(tenant.id, tenant.slug)
    signer = await staff_member(tenant.id, tenant.slug)
    other = await _hotel("hotel-b")
    async with platform_session_scope() as session:
        session.add(
            TenantMembership(
                user_id=signer.context.user_id, tenant_id=other.id, role_key=StaffRole.STAFF
            )
        )
    phones = {
        await _phone(tenant.id, signer.context.user_id),
        await _phone(other.id, signer.context.user_id),
    }
    await _phone(tenant.id, desk.context.user_id)

    async def announce() -> int:
        return await announce_colleague_confirmation(
            tenant.id, signer.context.user_id, "Смена принята: Дневная, 10.12.2026", url="/staff/x"
        )

    assert await announce() == 2
    assert {sent.endpoint for sent in fake_push.sent} == phones
    payload = fake_push.sent[0].payload.decode()
    assert COLLEAGUE_PUSH_TITLE in payload
    assert "Смена принята: Дневная, 10.12.2026 — на общем экране" in payload
    assert "Это не вы?" in payload

    set_web_push(None)
    assert await announce() == 0


async def test_notice_failure_is_swallowed(
    tenant: Tenant, fake_push: FakeWebPushAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_: object) -> None:
        raise RuntimeError("push service is down")

    monkeypatch.setattr("hospitality.platform.staff_confirm_colleague.push_to_account", broken)
    assert await announce_colleague_confirmation(tenant.id, uuid.uuid4(), "x", url="/") == 0


def test_passkey_proof_cannot_name_other_session() -> None:
    proof = {
        "method": "passkey",
        "nonce": "n",
        "confirmed_at": "2026-12-25T00:00:00Z",
        "passkey_id": str(uuid.uuid4()),
        "credential_id": "c",
        "authenticator_data": "a",
        "client_data_json": "j",
        "signature": "s",
        "rp_id": "r",
        "origin": "o",
    }
    ConfirmationProof.model_validate(proof)
    with pytest.raises(ValueError, match="own session"):
        ConfirmationProof.model_validate({**proof, "session_user_id": str(uuid.uuid4())})
