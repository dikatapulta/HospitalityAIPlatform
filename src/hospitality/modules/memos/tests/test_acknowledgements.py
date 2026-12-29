"""«На ознакомление» (spec 0077 §13.9, #1371): выдача, отметка, напоминание, список в хэше.

Ознакомляемые — `outsider` (staff без этапа) и `senior`: этапа у них нет, образца подписи
тоже. Флаг отеля включается в каждом тесте; выключенный — свой тест.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable
from datetime import datetime, timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, func, select, update

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.models import Memo, MemoAcknowledgement
from hospitality.modules.memos.tests.conftest import (
    BODY,
    IP,
    TITLE,
    Hotel,
    act,
    configure,
    make_hotel,
)
from hospitality.modules.memos.tests.test_archive import (
    MARCH_START,
    _download,
    _make_keeper,
    _shift,
)
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_confirm import ConfirmationMethod, ProofStatus
from hospitality.platform.staff_passkey_binding import begin_binding, finish_binding
from hospitality.platform.staff_team import change_member_access, deactivate_member
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context
from tests.passkey_authenticator import IPHONE_SAFARI_UA, SoftAuthenticator
from tests.test_staff_auth import PASSWORD

Status = memos_api.MemoStatus
Box = memos_api.MemoBox
SIGN = memos_api.SignIntent()
NOT_FOUND = memos_api.ERR_MEMO_NOT_FOUND
WRONG = memos_api.ERR_MEMO_WRONG_STATE


@pytest.fixture
async def acks_on(hotel: Hotel) -> Hotel:
    await configure(hotel.tenant_id, memo_acknowledgements_enabled=True)
    return hotel


async def _code(call: Awaitable[object]) -> str:
    with pytest.raises(AppError) as error:
        await call
    return error.value.code


async def _reason(call: Awaitable[object]) -> str:
    with pytest.raises(AppError) as error:
        await call
    return str((error.value.details or [{}])[0]["reason"])


def _draft(
    *,
    signers: tuple[StaffContext, ...] = (),
    people: tuple[StaffContext, ...] = (),
    services: tuple[str, ...] = (),
) -> memos_api.MemoDraftInput:
    return memos_api.MemoDraftInput(
        title=TITLE,
        body=BODY,
        recipient_ids=tuple(staff.user_id for staff in signers),
        ack_user_ids=tuple(staff.user_id for staff in people),
        ack_service_keys=services,
    )


async def _sent(hotel: Hotel, draft: memos_api.MemoDraftInput) -> uuid.UUID:
    with tenant_context(hotel.tenant_id):
        memo_id = await memos_api.create_draft(hotel.author, draft)
    await act(hotel, hotel.author, memo_id, memos_api.SendIntent(), device=hotel.author_device)
    return memo_id


async def _mark(
    hotel: Hotel,
    staff: StaffContext,
    memo_id: uuid.UUID,
    *,
    device: SoftAuthenticator | None = None,
) -> datetime:
    """«Ознакомлен(а)» через окно подтверждения: ключом, если он дан, иначе паролем."""
    with tenant_context(hotel.tenant_id):
        request = await memos_api.begin_acknowledgement(staff, memo_id)
        answer: memos_api.PasskeyAnswer | memos_api.PasswordAnswer
        if device is not None:
            answer = memos_api.PasskeyAnswer(
                challenge_id=request.challenge_id,
                credential_json=device.sign(request.options_json),
            )
        else:
            answer = memos_api.PasswordAnswer(
                challenge_id=request.challenge_id, password=PASSWORD, client_ip=IP
            )
        return await memos_api.acknowledge(staff, memo_id, answer)


async def _device(staff: StaffContext) -> SoftAuthenticator:
    device = SoftAuthenticator()
    options = await begin_binding(
        staff, PASSWORD, client_ip=IP, device_token=None, user_agent=IPHONE_SAFARI_UA
    )
    await finish_binding(
        staff, device.register(options), user_agent=IPHONE_SAFARI_UA, notice_url="/"
    )
    return device


async def _card(hotel: Hotel, staff: StaffContext, memo_id: uuid.UUID) -> memos_api.MemoCard:
    with tenant_context(hotel.tenant_id):
        return await memos_api.get_memo(staff, memo_id)


async def _box(hotel: Hotel, staff: StaffContext, box: Box) -> set[uuid.UUID]:
    with tenant_context(hotel.tenant_id):
        return {row.id for row in await memos_api.list_memos(staff, box)}


async def test_without_signers_the_memo_is_issued_at_once(acks_on: Hotel) -> None:
    """Без подписантов — сразу `issued`; отметка паролем без образца подписи; ознакомляемый
    видит текст и свою отметку — без чужих отметок, просмотров и вопросов (§13.3–13.4)."""
    hotel = acks_on
    memo_id = await _sent(hotel, _draft(people=(hotel.outsider, hotel.senior)))
    card = await _card(hotel, hotel.author, memo_id)
    assert card.status is Status.ISSUED and card.decided_at is None and card.content_intact
    assert [row.user_id for row in card.acknowledgements] == sorted(
        [hotel.outsider.user_id, hotel.senior.user_id]
    )
    assert await _box(hotel, hotel.outsider, Box.WAITING) == {memo_id}
    with tenant_context(hotel.tenant_id):
        who = await memos_api.memo_participants(hotel.author, memo_id)
    assert set(who.ack_waiting_ids) == {hotel.outsider.user_id, hotel.senior.user_id}

    marked_at = await _mark(hotel, hotel.outsider, memo_id)
    assert await _box(hotel, hotel.outsider, Box.WAITING) == set()
    assert await _box(hotel, hotel.outsider, Box.ALL) == {memo_id}
    own = await _card(hotel, hotel.outsider, memo_id)
    assert own.body == BODY and own.questions == [] and own.views == []
    assert own.ack_user_ids == [] and own.ack_service_keys == []
    [row] = own.acknowledgements
    assert (row.user_id, row.acknowledged_at) == (hotel.outsider.user_id, marked_at)
    assert row.method is ConfirmationMethod.PASSWORD
    assert row.proof_status is ProofStatus.PASSWORD_ONLY and row.signer_name

    sheet = {
        row.user_id: row for row in (await _card(hotel, hotel.author, memo_id)).acknowledgements
    }
    assert sheet[hotel.outsider.user_id].opened_at is not None
    assert sheet[hotel.senior.user_id].acknowledged_at is None
    assert sheet[hotel.senior.user_id].opened_at is None
    assert await _code(_mark(hotel, hotel.outsider, memo_id)) == WRONG
    with tenant_context(hotel.tenant_id):
        assert await _code(memos_api.withdraw(hotel.author, memo_id)) == WRONG


async def test_list_is_issued_after_the_last_signature(acks_on: Hotel) -> None:
    """До последней подписи ознакомляемый записки не видит; после — пуш и «Ждут меня»."""
    hotel = acks_on
    memo_id = await _sent(hotel, _draft(signers=(hotel.signer_a,), people=(hotel.outsider,)))
    with tenant_context(hotel.tenant_id):
        assert await _code(memos_api.get_memo(hotel.outsider, memo_id)) == NOT_FOUND
        assert await _code(memos_api.begin_acknowledgement(hotel.outsider, memo_id)) == NOT_FOUND
        assert (await memos_api.memo_participants(hotel.author, memo_id)).ack_waiting_ids == []
    assert await _box(hotel, hotel.outsider, Box.ALL) == set()
    assert await act(hotel, hotel.signer_a, memo_id, SIGN) is Status.APPROVED
    with tenant_context(hotel.tenant_id):
        who = await memos_api.memo_participants(hotel.signer_a, memo_id)
    assert who.ack_waiting_ids == [hotel.outsider.user_id]
    assert await _box(hotel, hotel.outsider, Box.WAITING) == {memo_id}
    await _mark(hotel, hotel.outsider, memo_id)


@pytest.mark.parametrize("ending", ["reject", "return", "withdraw"])
async def test_no_issue_when_the_memo_does_not_pass(acks_on: Hotel, ending: str) -> None:
    hotel = acks_on
    memo_id = await _sent(hotel, _draft(signers=(hotel.signer_a,), people=(hotel.outsider,)))
    if ending == "withdraw":
        with tenant_context(hotel.tenant_id):
            await memos_api.withdraw(hotel.author, memo_id)
    else:
        intent: memos_api.MemoIntent = (
            memos_api.RejectIntent(comment="Нет")
            if ending == "reject"
            else memos_api.ReturnIntent(comment="Переделать")
        )
        await act(hotel, hotel.signer_a, memo_id, intent)
    with tenant_context(hotel.tenant_id):
        assert await _code(memos_api.get_memo(hotel.outsider, memo_id)) == NOT_FOUND
    assert await _box(hotel, hotel.outsider, Box.ALL) == set()


async def test_whole_service_is_fixed_by_sending(acks_on: Hotel) -> None:
    """«Вся служба» раскрывается отправкой: пришедший позже не получает; автор и подписант
    выпадают сами (§13.1–13.2)."""
    hotel = acks_on
    for staff in (hotel.outsider, hotel.author, hotel.signer_a):
        await change_member_access(
            staff.user_id,
            hotel.tenant_id,
            StaffRole.STAFF,
            service_keys=["housekeeping"],
            actor_user_id=hotel.boss.user_id,
        )
    draft = _draft(signers=(hotel.signer_a,), services=("housekeeping",))
    memo_id = await _sent(hotel, draft)
    await change_member_access(
        hotel.senior.user_id,
        hotel.tenant_id,
        StaffRole.SENIOR,
        service_keys=["housekeeping"],
        actor_user_id=hotel.boss.user_id,
    )
    await act(hotel, hotel.signer_a, memo_id, SIGN)
    card = await _card(hotel, hotel.author, memo_id)
    assert [row.user_id for row in card.acknowledgements] == [hotel.outsider.user_id]
    assert card.ack_service_keys == ["housekeeping"] and card.ack_user_ids == []
    with tenant_context(hotel.tenant_id):
        assert await _code(memos_api.get_memo(hotel.senior, memo_id)) == NOT_FOUND
        assert await _code(memos_api.begin_acknowledgement(hotel.author, memo_id)) == NOT_FOUND
        assert await _code(memos_api.begin_acknowledgement(hotel.signer_a, memo_id)) == NOT_FOUND


async def test_sending_checks_the_people(acks_on: Hotel, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ушедший из отеля — отказ отправки; больше предела — отказ; пусто всё — `empty`."""
    hotel = acks_on
    with tenant_context(hotel.tenant_id):
        draft_id = await memos_api.create_draft(hotel.author, _draft(people=(hotel.outsider,)))
        empty_id = await memos_api.create_draft(hotel.author, _draft())
        assert (
            await _reason(memos_api.begin_action(hotel.author, empty_id, memos_api.SendIntent()))
            == "empty"
        )
    await deactivate_member(
        hotel.outsider.user_id, hotel.tenant_id, actor_user_id=hotel.boss.user_id
    )
    with tenant_context(hotel.tenant_id):
        send = memos_api.begin_action(hotel.author, draft_id, memos_api.SendIntent())
        assert await _reason(send) == "not_a_member"
        monkeypatch.setattr("hospitality.modules.memos.acks.MAX_ACKNOWLEDGERS", 1)
        too_many = _draft(people=(hotel.senior, hotel.other_manager))
        assert await _reason(memos_api.create_draft(hotel.author, too_many)) == "too_many"


async def test_flag_off_refuses_the_list_but_issued_marks_work(hotel: Hotel) -> None:
    """Флаг выключен — черновик и отправка со списком отказаны; выданное отмечается (§13.7)."""
    with tenant_context(hotel.tenant_id):
        refused = memos_api.create_draft(hotel.author, _draft(people=(hotel.outsider,)))
        assert await _reason(refused) == "disabled"
    await configure(hotel.tenant_id, memo_acknowledgements_enabled=True)
    issued_id = await _sent(hotel, _draft(people=(hotel.outsider,)))
    with tenant_context(hotel.tenant_id):
        draft_id = await memos_api.create_draft(hotel.author, _draft(people=(hotel.senior,)))
    await configure(hotel.tenant_id)
    with tenant_context(hotel.tenant_id):
        send = memos_api.begin_action(hotel.author, draft_id, memos_api.SendIntent())
        assert await _reason(send) == "disabled"
    await _mark(hotel, hotel.outsider, issued_id)


async def test_mark_by_key_and_list_edited_in_database(acks_on: Hotel) -> None:
    """Отметка ключом сходится; правка списка в базе ломает доказательства — и отправки,
    и отметки (§13.2). Чужой отметить не может."""
    hotel = acks_on
    memo_id = await _sent(hotel, _draft(people=(hotel.outsider, hotel.senior)))
    with tenant_context(hotel.tenant_id):
        assert (
            await _code(memos_api.begin_acknowledgement(hotel.other_manager, memo_id)) == NOT_FOUND
        )
    device = await _device(hotel.outsider)
    await _mark(hotel, hotel.outsider, memo_id, device=device)
    [row] = (await _card(hotel, hotel.outsider, memo_id)).acknowledgements
    assert (row.method, row.proof_status) == (ConfirmationMethod.PASSKEY, ProofStatus.VERIFIED)

    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(
                delete(MemoAcknowledgement).where(
                    MemoAcknowledgement.memo_id == memo_id,
                    MemoAcknowledgement.user_id == hotel.senior.user_id,
                )
            )
    card = await _card(hotel, hotel.author, memo_id)
    assert card.content_intact is False
    [author] = card.signatures
    assert author.proof_status is ProofStatus.MISMATCH
    assert card.acknowledgements[0].proof_status is ProofStatus.MISMATCH


async def test_reminder_only_by_the_author_once_an_hour(acks_on: Hotel) -> None:
    """«Напомнить» — автору, тем, кто не отметил, не чаще раза в час (§13.5)."""
    hotel = acks_on
    memo_id = await _sent(hotel, _draft(people=(hotel.outsider, hotel.senior)))
    await _mark(hotel, hotel.senior, memo_id)
    with tenant_context(hotel.tenant_id):
        assert await _code(memos_api.remind_acknowledgements(hotel.outsider, memo_id)) == NOT_FOUND
        assert await memos_api.remind_acknowledgements(hotel.author, memo_id) == [
            hotel.outsider.user_id
        ]
        assert (await memos_api.get_memo(hotel.author, memo_id)).ack_reminded_at is not None
        assert await _code(memos_api.remind_acknowledgements(hotel.author, memo_id)) == WRONG
        async with session_scope() as session:
            await session.execute(
                update(Memo)
                .where(Memo.id == memo_id)
                .values(ack_reminded_at=utc_now() - timedelta(minutes=61))
            )
        assert await memos_api.remind_acknowledgements(hotel.author, memo_id) == [
            hotel.outsider.user_id
        ]
    await _mark(hotel, hotel.outsider, memo_id)
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(
                update(Memo).where(Memo.id == memo_id).values(ack_reminded_at=None)
            )
        assert await _code(memos_api.remind_acknowledgements(hotel.author, memo_id)) == WRONG


async def test_based_on_carries_the_choice(acks_on: Hotel) -> None:
    """«На основе» переносит выбор черновика — службы и людей; ушедших — нет (§13.5)."""
    hotel = acks_on
    draft = _draft(
        signers=(hotel.signer_a,), people=(hotel.outsider, hotel.senior), services=("kitchen",)
    )
    memo_id = await _sent(hotel, draft)
    await act(hotel, hotel.signer_a, memo_id, memos_api.ReturnIntent(comment="Переделать"))
    await deactivate_member(hotel.senior.user_id, hotel.tenant_id, actor_user_id=hotel.boss.user_id)
    with tenant_context(hotel.tenant_id):
        new_id = (await memos_api.create_based_on(hotel.author, memo_id)).id
    card = await _card(hotel, hotel.author, new_id)
    assert (card.ack_service_keys, card.ack_user_ids) == (["kitchen"], [hotel.outsider.user_id])
    assert card.acknowledgements == []


async def test_other_hotel_does_not_see_the_list(acks_on: Hotel) -> None:
    """RLS (P-4): строк листа ознакомления чужой отель не видит."""
    await _sent(acks_on, _draft(people=(acks_on.outsider,)))
    other = await make_hotel("hotel-memos-acks-b")
    with tenant_context(other.tenant_id):
        async with session_scope() as session:
            count = await session.scalar(select(func.count()).select_from(MemoAcknowledgement))
    assert count == 0


async def test_archive_holds_the_issued_memo_with_its_sheet(acks_on: Hotel) -> None:
    """`issued` — в месяце отправки; доказательства несут части «ack:» и отметки: ключом —
    с устройством, не отметивший — без действия (§13.6, spec 0088 §4.1 формат 4)."""
    hotel = acks_on
    memo_id = await _sent(hotel, _draft(people=(hotel.outsider, hotel.senior)))
    await _mark(hotel, hotel.outsider, memo_id, device=await _device(hotel.outsider))
    sent_at = MARCH_START + timedelta(days=3)
    await _shift(hotel, memo_id, sent_at=sent_at)
    await _make_keeper(hotel, hotel.other_manager)
    archive = await _download(hotel, hotel.other_manager)
    [memo] = archive.memos
    assert (memo.id, memo.status, memo.completed_at) == (memo_id, Status.ISSUED, sent_at)
    readers = sorted([hotel.outsider.user_id, hotel.senior.user_id])
    assert list(memo.evidence.content[6:]) == [f"ack:{user_id}" for user_id in readers]
    proofs = {row.user_id: row for row in memo.evidence.acknowledgements}
    marked, unmarked = proofs[hotel.outsider.user_id], proofs[hotel.senior.user_id]
    assert marked.action == "memo_acknowledge" and marked.device is not None
    assert (unmarked.action, unmarked.proof) == (None, None)
    statuses = {row.user_id: row.proof_status for row in memo.acknowledgements}
    assert statuses == {hotel.outsider.user_id: ProofStatus.VERIFIED, hotel.senior.user_id: None}
    assert all(row.opened_at is None for row in memo.acknowledgements)


def test_service_key_is_a_request_category_key() -> None:
    """Служба — ключ категории заявок: с дефисом (`it-support`), без подчёркивания."""
    draft = memos_api.MemoDraftInput(title=TITLE, body=BODY, ack_service_keys=("it-support",))
    assert draft.ack_service_keys == ("it-support",)
    for bad in ("IT", "it_support", "-it", "it-", "x" * 64):
        with pytest.raises(ValidationError):
            memos_api.MemoDraftInput(title=TITLE, body=BODY, ack_service_keys=(bad,))
