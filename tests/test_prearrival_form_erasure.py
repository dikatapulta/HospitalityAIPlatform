"""Стирание ответов анкеты до заезда (spec 0104 §4, #1554): пять событий, квитанция, сторож.

Каждое событие убирает шифртекст и оставляет квитанцию без ответов; что срок не наступил —
анкета цела. Квитанция — только вставка; с приглашением уходят и анкета, и квитанции.
"""

# ruff: noqa: F811

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Iterator
from datetime import UTC, datetime, time, timedelta
from typing import Any

import pytest
from prometheus_client import REGISTRY
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import DBAPIError

from hospitality.channels.common.retention import enforce_guest_text_retention
from hospitality.integrations.pms import FakePmsAdapter
from hospitality.modules.guests import api as guests_api
from hospitality.modules.prearrival import api as prearrival_api
from hospitality.modules.prearrival.form_models import (
    FormExpiry,
    PreRegistration,
    PreRegistrationOutcome,
    PreRegistrationReceipt,
    PreRegistrationState,
)
from hospitality.modules.prearrival.models import ArrivalInvite
from hospitality.platform.models import Tenant, User
from hospitality.platform.staff_confirm import ConfirmationMethod, ConfirmationProof
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.metrics import set_prearrival_form_overdue
from hospitality.shared.tenancy import tenant_context
from tests.conftest import (  # noqa: F401  (реимпорт общих фикстур для pytest)
    TEST_FILE_ENCRYPTION_KEY,
    _clean_log_context,
    canonical_database,
    migrated_database_name,
)
from tests.prearrival_hotel import (  # noqa: F401  (фикстуры для pytest)
    FORM_STAGE,
    ZONE,
    add_hotel,
    check_in_booking,
    invites,
    issue,
    pms,
    report,
    today,
)


@pytest.fixture(autouse=True)
def _encryption_key(canonical_database: None) -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("FILE_ENCRYPTION_KEY", TEST_FILE_ENCRYPTION_KEY)
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


@pytest.fixture
async def hotel(canonical_database: None) -> uuid.UUID:
    return await add_hotel("hotel-prearrival", prearrival=FORM_STAGE)


@pytest.fixture
async def invite_id(pms: FakePmsAdapter, hotel: uuid.UUID) -> uuid.UUID:
    """Бронь A1 с заездом завтра и отправленной анкетой."""
    await report(pms, hotel, ("A1", today() + timedelta(days=1)))
    await send(hotel)
    return (await invites(hotel))["A1"].id


@pytest.fixture
async def clerk(canonical_database: None) -> uuid.UUID:
    async with platform_session_scope() as session:
        user = User(display_name="Ресепшен")
        session.add(user)
        await session.flush()
        return user.id


async def send(hotel: uuid.UUID, token: str | None = None) -> None:
    link = token or await issue(hotel, "A1")
    with tenant_context(hotel):
        result = await prearrival_api.submit_pre_registration(
            prearrival_api.PreRegistrationSubmit(
                token=link,
                consent_version="v-test",
                answers=prearrival_api.PrearrivalAnswers(
                    arrival_time=prearrival_api.ArrivalTime.AFTER_22
                ),
            )
        )
    assert result is prearrival_api.PreRegistrationResult.ACCEPTED


async def form_of(hotel: uuid.UUID, invite_id: uuid.UUID) -> PreRegistration:
    with tenant_context(hotel):
        async with session_scope() as session:
            row = await session.get(PreRegistration, invite_id)
    assert row is not None
    return row


async def receipts(hotel: uuid.UUID) -> list[PreRegistrationReceipt]:
    with tenant_context(hotel):
        async with session_scope() as session:
            return list(
                await session.scalars(
                    select(PreRegistrationReceipt).order_by(PreRegistrationReceipt.created_at)
                )
            )


async def erase(hotel: uuid.UUID, now: datetime | None = None) -> int:
    with tenant_context(hotel):
        return await prearrival_api.erase_due_forms(now)


def end_of_day_after_arrival() -> datetime:
    """Конец дня `arrival + 1` брони с заездом завтра — полночь отеля через три дня."""
    return datetime.combine(today() + timedelta(days=3), time.min, tzinfo=ZONE).astimezone(UTC)


def proof() -> ConfirmationProof:
    return ConfirmationProof(
        method=ConfirmationMethod.PASSWORD, nonce="proof-nonce", confirmed_at=utc_now()
    )


async def _erased(
    hotel: uuid.UUID,
    invite_id: uuid.UUID,
    outcome: PreRegistrationOutcome,
    because: FormExpiry | None = None,
) -> PreRegistrationReceipt:
    row = await form_of(hotel, invite_id)
    assert (row.payload_ciphertext, row.state.value) == (None, outcome.value)
    assert row.closed_at is not None
    [receipt] = await receipts(hotel)
    assert (receipt.outcome, receipt.expired_because) == (outcome, because)
    assert receipt.content_sha256 == row.content_sha256
    return receipt


# --- Пять событий ---


async def test_cancelled_booking_erases_answers(
    pms: FakePmsAdapter, hotel: uuid.UUID, invite_id: uuid.UUID
) -> None:
    other = today() + timedelta(days=1)
    await report(pms, hotel, ("B1", other))
    assert await erase(hotel) == 0  # одного отчёта без брони мало
    await report(pms, hotel, ("B1", other))

    assert await erase(hotel) == 1
    await _erased(hotel, invite_id, PreRegistrationOutcome.EXPIRED, FormExpiry.BOOKING_GONE)
    assert await erase(hotel) == 0  # повтор шага — ни второго стирания, ни второй квитанции
    assert len(await receipts(hotel)) == 1


async def test_end_of_the_day_after_arrival_erases_answers(
    hotel: uuid.UUID, invite_id: uuid.UUID
) -> None:
    deadline = end_of_day_after_arrival()
    assert await erase(hotel, deadline - timedelta(seconds=1)) == 0
    assert (await form_of(hotel, invite_id)).payload_ciphertext is not None

    assert await erase(hotel, deadline) == 1
    await _erased(hotel, invite_id, PreRegistrationOutcome.EXPIRED, FormExpiry.DAY_PASSED)


async def test_a_day_after_the_guest_entered_the_chat_erases_answers(
    pms: FakePmsAdapter, hotel: uuid.UUID, invite_id: uuid.UUID
) -> None:
    await report(pms, hotel, ("A1", today()))  # заезд перенесли на сегодня
    token = await issue(hotel, "A1")
    await check_in_booking(pms, hotel, "305", "A1")
    with tenant_context(hotel):
        entered = await prearrival_api.enter_by_arrival_link(
            prearrival_api.ArrivalLinkEntry(
                token=token,
                room_number="305",
                identity_kind=guests_api.WEB_IDENTITY_KIND,
                identity_external_id=str(uuid.uuid4()),
                consent_version="v-test",
            )
        )
    assert entered.outcome is prearrival_api.ArrivalEntryOutcome.OK
    attached_at = (await invites(hotel))["A1"].attached_at
    assert attached_at is not None

    assert await erase(hotel, attached_at + timedelta(hours=23, minutes=59)) == 0
    assert await erase(hotel, attached_at + timedelta(hours=24)) == 1
    await _erased(hotel, invite_id, PreRegistrationOutcome.EXPIRED, FormExpiry.STAY_ATTACHED)


async def test_transfer_erases_answers_and_keeps_the_proof(
    hotel: uuid.UUID, invite_id: uuid.UUID, clerk: uuid.UUID
) -> None:
    shown = (await form_of(hotel, invite_id)).content_sha256
    with tenant_context(hotel):
        await prearrival_api.transfer_pre_registration(
            invite_id, shown_sha256=shown, actor_user_id=clerk, proof=proof()
        )

    receipt = await _erased(hotel, invite_id, PreRegistrationOutcome.TRANSFERRED)
    assert receipt.actor_user_id == clerk
    # Доказательство — шифртекстом, как у подписей кабинета.
    assert receipt.proof_ciphertext is not None
    assert b"proof-nonce" not in receipt.proof_ciphertext


async def test_discard_erases_answers(
    hotel: uuid.UUID, invite_id: uuid.UUID, clerk: uuid.UUID
) -> None:
    shown = (await form_of(hotel, invite_id)).content_sha256
    with tenant_context(hotel):
        await prearrival_api.discard_pre_registration(
            invite_id, shown_sha256=shown, actor_user_id=clerk
        )

    receipt = await _erased(hotel, invite_id, PreRegistrationOutcome.DISCARDED)
    assert (receipt.actor_user_id, receipt.proof_ciphertext) == (clerk, None)


# --- Подтверждают то, что видели ---


async def test_form_sent_again_after_it_was_shown_is_not_transferred(
    hotel: uuid.UUID, invite_id: uuid.UUID, clerk: uuid.UUID
) -> None:
    shown = (await form_of(hotel, invite_id)).content_sha256
    await send(hotel)

    with tenant_context(hotel), pytest.raises(AppError) as error:
        await prearrival_api.transfer_pre_registration(
            invite_id, shown_sha256=shown, actor_user_id=clerk, proof=proof()
        )
    assert error.value.code == prearrival_api.ERR_PREARRIVAL_FORM_CHANGED
    assert (await form_of(hotel, invite_id)).payload_ciphertext is not None
    assert await receipts(hotel) == []


async def test_closed_form_is_not_closed_twice_and_guest_may_send_again(
    hotel: uuid.UUID, invite_id: uuid.UUID, clerk: uuid.UUID
) -> None:
    shown = (await form_of(hotel, invite_id)).content_sha256
    with tenant_context(hotel):
        await prearrival_api.discard_pre_registration(
            invite_id, shown_sha256=shown, actor_user_id=clerk
        )
        with pytest.raises(AppError) as error:
            await prearrival_api.discard_pre_registration(
                invite_id, shown_sha256=shown, actor_user_id=clerk
            )
    assert error.value.code == prearrival_api.ERR_PREARRIVAL_FORM_CLOSED

    await send(hotel)
    row = await form_of(hotel, invite_id)
    assert (row.state, row.submissions) == (PreRegistrationState.SUBMITTED, 2)
    assert row.payload_ciphertext is not None and row.closed_at is None
    assert await erase(hotel, end_of_day_after_arrival()) == 1
    assert len(await receipts(hotel)) == 2


# --- Замки: закрытие встретилось с новой отправкой и со сроком ---


async def _queued(*calls: Awaitable[Any]) -> list[Any]:
    """Пока анкету держит чужая транзакция, вызовы по очереди встают за ней; отпустить её —
    вернуть их исходы. Каждый успевает взять всё, что берёт до строки анкеты."""
    async with session_scope() as holder:
        await holder.execute(select(PreRegistration).with_for_update())
        tasks = []
        for call in calls:
            tasks.append(asyncio.ensure_future(call))
            await asyncio.sleep(0.5)
        assert not any(task.done() for task in tasks)
    return await asyncio.gather(*tasks, return_exceptions=True)


async def test_guest_sends_again_while_the_desk_closes_the_form(
    hotel: uuid.UUID, invite_id: uuid.UUID, clerk: uuid.UUID
) -> None:
    """Приём берёт приглашение, потом анкету; закрытие в обратном порядке вставало бы с ним
    во взаимную блокировку, и одна из сторон получала бы 500."""
    shown = (await form_of(hotel, invite_id)).content_sha256
    token = await issue(hotel, "A1")
    with tenant_context(hotel):
        closed, sent = await _queued(
            prearrival_api.discard_pre_registration(
                invite_id, shown_sha256=shown, actor_user_id=clerk
            ),
            send(hotel, token),
        )

    assert (closed, sent) == (None, None)
    [receipt] = await receipts(hotel)
    assert receipt.outcome is PreRegistrationOutcome.DISCARDED
    row = await form_of(hotel, invite_id)
    assert (row.state, row.submissions) == (PreRegistrationState.SUBMITTED, 2)


async def test_term_and_the_desk_close_the_form_at_once(
    hotel: uuid.UUID, invite_id: uuid.UUID, clerk: uuid.UUID
) -> None:
    """Стирание по сроку держит анкету раньше приглашения — закрытию у стойки оно не помеха."""
    shown = (await form_of(hotel, invite_id)).content_sha256
    with tenant_context(hotel):
        erased, refused = await _queued(
            prearrival_api.erase_due_forms(end_of_day_after_arrival()),
            prearrival_api.discard_pre_registration(
                invite_id, shown_sha256=shown, actor_user_id=clerk
            ),
        )

    assert erased == 1
    assert isinstance(refused, AppError)
    assert refused.code == prearrival_api.ERR_PREARRIVAL_FORM_CLOSED
    assert len(await receipts(hotel)) == 1


# --- Квитанция ---


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE pre_registration_receipts SET content_sha256 = 'x'",
        "DELETE FROM pre_registration_receipts",
    ],
)
async def test_receipt_is_insert_only(
    hotel: uuid.UUID, invite_id: uuid.UUID, statement: str
) -> None:
    await erase(hotel, end_of_day_after_arrival())
    with tenant_context(hotel), pytest.raises(DBAPIError, match="insert-only"):
        async with session_scope() as session:
            await session.execute(text(statement))
    assert len(await receipts(hotel)) == 1


async def test_database_does_not_let_a_closed_form_keep_answers(
    hotel: uuid.UUID, invite_id: uuid.UUID
) -> None:
    with tenant_context(hotel), pytest.raises(DBAPIError, match="only_submitted_has_answers"):
        async with session_scope() as session:
            await session.execute(text("UPDATE pre_registrations SET state = 'transferred'"))


@pytest.mark.parametrize("root", ["invite", "hotel"])
async def test_form_and_receipts_leave_with_the_invite_and_the_hotel(
    hotel: uuid.UUID, invite_id: uuid.UUID, root: str
) -> None:
    await erase(hotel, end_of_day_after_arrival())
    if root == "invite":
        with tenant_context(hotel):
            async with session_scope() as session:
                await session.execute(delete(ArrivalInvite))
    else:
        async with platform_session_scope() as session:
            await session.execute(delete(Tenant).where(Tenant.id == hotel))
    with tenant_context(hotel):
        async with session_scope() as session:
            for table in (PreRegistration, PreRegistrationReceipt):
                assert await session.scalar(select(func.count()).select_from(table)) == 0


# --- Шаг воркера и сторож ---


async def _late(hotel: uuid.UUID, days: int) -> None:
    """Заезд был `days` дней назад: срок анкеты вышел сам собой, часы теста ни при чём."""
    with tenant_context(hotel):
        async with session_scope() as session:
            for invite in await session.scalars(select(ArrivalInvite)):
                invite.arrival_date = today() - timedelta(days=days)


@pytest.mark.parametrize("config", ["form_off", "unreadable"])
async def test_retention_pass_erases_whatever_the_hotel_settings_are(
    hotel: uuid.UUID, invite_id: uuid.UUID, config: str
) -> None:
    """Отель выключил анкету или его конфиг не читается — обещание гостю держится."""
    await _late(hotel, 4)
    async with platform_session_scope() as session:
        tenant = await session.get(Tenant, hotel)
        assert tenant is not None and tenant.config is not None
        tenant.config = (
            {"schema_version": 1}
            if config == "unreadable"
            else {**tenant.config, "prearrival": {}, "pms_source": "manual"}
        )

    stats = await enforce_guest_text_retention()

    assert (stats.prearrival_forms_erased, stats.steps_failed) == (1, 0)
    assert (await form_of(hotel, invite_id)).payload_ciphertext is None


async def test_overdue_metric_counts_from_the_deadline(
    hotel: uuid.UUID, invite_id: uuid.UUID
) -> None:
    def value() -> float | None:
        return REGISTRY.get_sample_value(
            "prearrival_form_overdue_seconds", {"tenant_id": str(hotel)}
        )

    try:
        await prearrival_api.refresh_form_overdue_metrics()
        assert value() == 0.0  # анкета есть, срок не вышел

        await _late(hotel, 5)
        await prearrival_api.refresh_form_overdue_metrics()
        # Заезд 5 дней назад — срок вышел в полночь отеля три дня назад.
        deadline = datetime.combine(today() - timedelta(days=3), time.min, tzinfo=ZONE)
        assert value() == pytest.approx((utc_now() - deadline).total_seconds(), abs=60)

        await erase(hotel)
        await prearrival_api.refresh_form_overdue_metrics()
        assert value() == 0.0
    finally:
        set_prearrival_form_overdue({})
