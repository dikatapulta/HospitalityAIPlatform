"""«Исполнено» (spec 0117 §5, §11; #1883): кто и когда отмечает, номер документа, исправление и
снятие с пределами каждого, две отметки разом, «Ждут меня» с утренним уведомлением и «Напомнить»,
кто видит записку; `approved` не сдвинут."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import delete, func, select, text, update

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.execution_models import MemoExecution
from hospitality.modules.memos.models import Memo
from hospitality.modules.memos.tests.conftest import Hotel, act, guards_off, make_hotel
from hospitality.modules.memos.tests.payment import (
    INVOICE,
    SIGN,
    approved,
    card,
    chains,
    execution,
    ids,
    mark,
    refusal,
    sent,
    set_up,
    waiting_ids,
)
from hospitality.modules.memos.tests.test_acknowledgements import _device
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_confirm import ProofStatus
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.tenancy import tenant_context

State = memos_api.ExecutionState
Box = memos_api.MemoBox
PAID = memos_api.DoneIntent(step_key="kassa", number="118")
REPORTED = memos_api.DoneIntent(step_key="report")
FIX = memos_api.CorrectIntent(step_key="kassa", number="181", reason="Описка")
UNDO = memos_api.ReopenIntent(step_key="kassa", reason="Не та записка")
OFF = memos_api.CancelIntent(step_key="kassa", reason="Купили дешевле")
GONE = (memos_api.ERR_MEMO_NOT_FOUND, "")
CHANGED = (memos_api.ERR_MEMO_WRONG_STATE, "")
ALREADY = (memos_api.ERR_MEMO_WRONG_STATE, "already_marked")


async def _refused(
    hotel: Hotel, staff: StaffContext, memo_id: uuid.UUID, intent: memos_api.ExecutionIntent
) -> tuple[str, str]:
    return await refusal(hotel, memos_api.begin_execution(staff, memo_id, intent))


async def test_cash_goes_through_both_steps(hotel: Hotel) -> None:
    """Касса с номером ордера → авансовый отчёт → исполнена; статус записки прежний, автор видит
    шаги, кто и когда, у кого сейчас."""
    await set_up(hotel)
    memo_id = await approved(hotel)
    opened = await execution(hotel, memo_id)
    decided_at = (await card(hotel, hotel.author, memo_id)).decided_at
    assert (opened.state, opened.step_key, opened.waiting_since) == (
        State.OPEN,
        "kassa",
        decided_at,
    )
    assert opened.steps[0].executor_ids == list(ids(hotel.outsider, hotel.senior))
    paid = await mark(hotel, hotel.outsider, memo_id, PAID)
    assert (paid.state, paid.step_title, paid.executor_ids) == (
        State.OPEN,
        "Авансовый отчёт",
        [hotel.senior.user_id],
    )
    assert paid.marked_step_title == "Касса" and paid.author_id == hotel.author.user_id
    done = await mark(hotel, hotel.senior, memo_id, REPORTED)
    assert (done.state, done.step_key, done.executor_ids) == (State.DONE, None, [])
    shown = await card(hotel, hotel.author, memo_id)
    assert shown.status is memos_api.MemoStatus.APPROVED and shown.decided_at == decided_at
    found = await execution(hotel, memo_id)
    assert found.intact and [step.number for step in found.steps] == ["118", None]
    first = found.steps[0].done
    assert first is not None and first.user_id == hotel.outsider.user_id
    assert first.proof_status is ProofStatus.PASSWORD_ONLY and first.signer_name


async def test_invoice_has_its_own_chain(hotel: Hotel) -> None:
    await set_up(hotel)
    memo_id = await approved(hotel, INVOICE)
    paid = memos_api.DoneIntent(step_key="bank", number="55")
    assert await _refused(hotel, hotel.outsider, memo_id, PAID) == GONE
    assert (await mark(hotel, hotel.other_manager, memo_id, paid)).state is State.DONE


async def test_only_people_of_the_open_step_mark_it(hotel: Hotel) -> None:
    """Автор, подписант, посторонний и человек следующего шага — ERR-MEMO-001; следующий шаг раньше
    открытого — ERR-MEMO-002; до последней подписи исполнения нет ни у кого."""
    await set_up(hotel, memo_execution_chains=chains(hotel, cashiers=(hotel.outsider,)))
    signing = await sent(hotel)
    assert await _refused(hotel, hotel.outsider, signing, PAID) == GONE
    assert await _refused(hotel, hotel.author, signing, PAID) == GONE
    memo_id = await approved(hotel)
    for stranger in (hotel.author, hotel.boss, hotel.other_manager, hotel.senior):
        assert await _refused(hotel, stranger, memo_id, PAID) == GONE
    await set_up(hotel)  # senior — и на кассе, и на отчёте
    assert await _refused(hotel, hotel.senior, memo_id, REPORTED) == CHANGED


async def test_document_number_is_asked_only_where_it_belongs(hotel: Hotel) -> None:
    await set_up(hotel)
    memo_id = await approved(hotel)
    missing = memos_api.DoneIntent(step_key="kassa")
    assert await _refused(hotel, hotel.outsider, memo_id, missing) == (
        VALIDATION_ERROR_CODE,
        "number_required",
    )
    await mark(hotel, hotel.outsider, memo_id, PAID)
    extra = memos_api.DoneIntent(step_key="report", number="1")
    assert await _refused(hotel, hotel.senior, memo_id, extra) == (
        VALIDATION_ERROR_CODE,
        "number_not_expected",
    )
    for bad in ("", " ", "1" * 41, "1\n2"):
        with pytest.raises(ValueError, match="number"):
            memos_api.DoneIntent(step_key="kassa", number=bad)


async def test_two_marks_at_once_leave_one(hotel: Hotel) -> None:
    """Оба кассира открыли записку и отметили разом: одна отметка, второму — ERR-MEMO-002, хотя
    записка у него уже ушла, и названо, кто и когда отметил; сам отметивший коллегой не назван."""
    await set_up(hotel)
    memo_id = await approved(hotel)
    results = await asyncio.gather(
        mark(hotel, hotel.outsider, memo_id, PAID),
        mark(hotel, hotel.senior, memo_id, memos_api.DoneIntent(step_key="kassa", number="119")),
        return_exceptions=True,
    )
    [error] = [result for result in results if isinstance(result, BaseException)]
    assert isinstance(error, AppError) and error.code == memos_api.ERR_MEMO_WRONG_STATE
    [only] = (await execution(hotel, memo_id)).history
    # И тот, кто пришёл позже, получает то же, а не «записки нет».
    for late in (hotel.outsider, hotel.senior):
        expected = CHANGED if late.user_id == only.user_id else ALREADY
        assert await _refused(hotel, late, memo_id, PAID) == expected
    loser = hotel.senior if only.user_id == hotel.outsider.user_id else hotel.outsider
    with tenant_context(hotel.tenant_id), pytest.raises(AppError) as late_error:
        await memos_api.begin_execution(loser, memo_id, PAID)
    [detail] = late_error.value.details or []
    assert detail["who"] == only.signer_name and detail["at"] == only.marked_at.isoformat()


async def test_number_is_corrected_with_a_reason_and_the_old_one_stays(hotel: Hotel) -> None:
    await set_up(hotel)
    memo_id = await approved(hotel)
    assert await _refused(hotel, hotel.outsider, memo_id, FIX) == CHANGED  # исправлять нечего
    await mark(hotel, hotel.outsider, memo_id, PAID)
    same = FIX.model_copy(update={"number": "118"})
    assert await _refused(hotel, hotel.outsider, memo_id, same) == (
        VALIDATION_ERROR_CODE,
        "same_number",
    )
    await mark(hotel, hotel.senior, memo_id, REPORTED)
    # И после всей цепочки; ход исполнения исправление не двигает.
    assert (await mark(hotel, hotel.outsider, memo_id, FIX)).state is State.DONE
    found = await execution(hotel, memo_id)
    assert found.steps[0].number == "181" and found.steps[0].done is not None
    assert found.steps[0].done.number == "118"
    assert [(row.seq, row.kind.value, row.number, row.reason) for row in found.history] == [
        (1, "done", "118", None),
        (2, "done", None, None),
        (3, "corrected", "181", "Описка"),
    ]
    # Коллега по кассе не поправит: отметку ставил другой, и он всё ещё на шаге.
    assert await _refused(hotel, hotel.senior, memo_id, FIX) == GONE


async def test_mark_is_taken_back_until_the_next_step(hotel: Hotel) -> None:
    await set_up(hotel)
    memo_id = await approved(hotel)
    await mark(hotel, hotel.outsider, memo_id, PAID)
    reopened = await mark(hotel, hotel.outsider, memo_id, UNDO)
    assert (reopened.state, reopened.step_key) == (State.OPEN, "kassa")
    found = await execution(hotel, memo_id)
    assert found.waiting_since == found.history[-1].marked_at and found.steps[0].done is None
    assert memo_id in await waiting_ids(hotel, hotel.senior)
    await mark(hotel, hotel.senior, memo_id, PAID)
    await mark(hotel, hotel.senior, memo_id, REPORTED)
    assert await _refused(hotel, hotel.senior, memo_id, UNDO) == CHANGED
    last = memos_api.ReopenIntent(step_key="report", reason="Отчёт не принят")
    assert (await mark(hotel, hotel.senior, memo_id, last)).step_key == "report"


async def test_mark_of_a_removed_step_stays(hotel: Hotel) -> None:
    """Записка исполнена, и её последний шаг убрали из настройки: снять отметку нельзя — открытую на
    таком шаге записку не увидел бы никто; номер прежнего шага исправить можно."""
    await set_up(hotel)
    memo_id = await approved(hotel)
    await mark(hotel, hotel.outsider, memo_id, PAID)
    await mark(hotel, hotel.senior, memo_id, REPORTED)
    whole = chains(hotel)
    await set_up(hotel, memo_execution_chains=whole.model_copy(update={"cash": whole.cash[:1]}))
    last = memos_api.ReopenIntent(step_key="report", reason="Отчёт не принят")
    assert await _refused(hotel, hotel.senior, memo_id, last) == CHANGED
    assert (await mark(hotel, hotel.outsider, memo_id, FIX)).state is State.DONE


async def test_participants_name_the_people_of_the_open_step(hotel: Hotel) -> None:
    """Кому слать «ждёт исполнения»: люди открытого шага; у исполненной — никто."""
    await set_up(hotel)
    memo_id = await approved(hotel, INVOICE)

    async def executors() -> list[uuid.UUID]:
        with tenant_context(hotel.tenant_id):
            return (await memos_api.memo_participants(hotel.author, memo_id)).executor_ids

    assert await executors() == [hotel.other_manager.user_id]
    paid = memos_api.DoneIntent(step_key="bank", number="55")
    await mark(hotel, hotel.other_manager, memo_id, paid)
    assert await executors() == []


async def test_taken_off_only_before_the_money_and_for_good(hotel: Hotel) -> None:
    await set_up(hotel)
    memo_id = await approved(hotel)
    assert await _refused(hotel, hotel.author, memo_id, OFF) == GONE
    off = await mark(hotel, hotel.outsider, memo_id, OFF)
    assert (off.state, off.step_key, off.executor_ids) == (State.CANCELLED, None, [])
    for intent in (PAID, UNDO, FIX, OFF):
        assert await _refused(hotel, hotel.outsider, memo_id, intent) == CHANGED
    assert (await card(hotel, hotel.author, memo_id)).status is memos_api.MemoStatus.APPROVED

    paid = await approved(hotel)
    await mark(hotel, hotel.outsider, paid, PAID)
    late = memos_api.CancelIntent(step_key="report", reason="Поздно")
    assert await _refused(hotel, hotel.senior, paid, late) == CHANGED


async def test_replaced_cashier_hands_the_memo_over(hotel: Hotel) -> None:
    """Исполнители — из настройки в день отметки: новый кассир видит и открытую записку, и
    отмеченную прежним (исправить номер теперь его дело), прежний открытую — нет; чужую отметку
    коллеги, который на шаге остался, новый не видит."""
    await set_up(hotel)
    open_id, paid_id, by_senior = [await approved(hotel) for _ in range(3)]
    await mark(hotel, hotel.outsider, paid_id, PAID)
    await mark(hotel, hotel.senior, by_senior, PAID)
    replaced = chains(hotel, cashiers=(hotel.signer_a, hotel.senior))
    await set_up(hotel, memo_execution_chains=replaced)
    assert await waiting_ids(hotel, hotel.signer_a) == {open_id}
    with tenant_context(hotel.tenant_id):
        seen = {row.id for row in await memos_api.list_memos(hotel.signer_a, Box.ALL)}
        before = {row.id for row in await memos_api.list_memos(hotel.outsider, Box.ALL)}
    assert seen == {open_id, paid_id} and before == {paid_id}
    assert await _refused(hotel, hotel.outsider, open_id, PAID) == GONE
    assert await _refused(hotel, hotel.signer_a, by_senior, FIX) == GONE
    await mark(hotel, hotel.signer_a, paid_id, FIX)
    assert (await execution(hotel, paid_id, hotel.signer_a)).steps[0].number == "181"


async def test_executor_sees_the_memo_only_on_the_open_step(hotel: Hotel) -> None:
    """Касса видит записку с последней подписи, отметивший — и дальше, коллега по шагу — уже нет;
    человек следующего шага — только со своего."""
    await set_up(
        hotel, memo_execution_chains=chains(hotel, cashiers=(hotel.outsider, hotel.signer_a))
    )
    memo_id = await sent(hotel)
    get = memos_api.get_memo
    assert await refusal(hotel, get(hotel.outsider, memo_id)) == GONE
    await act(hotel, hotel.signer_b, memo_id, SIGN)
    await act(hotel, hotel.boss, memo_id, SIGN)
    assert (await card(hotel, hotel.outsider, memo_id)).attachments
    assert await refusal(hotel, get(hotel.senior, memo_id)) == GONE
    await mark(hotel, hotel.outsider, memo_id, PAID)
    assert await refusal(hotel, get(hotel.signer_a, memo_id)) == GONE
    assert (await execution(hotel, memo_id, hotel.outsider)).step_key == "report"
    assert (await execution(hotel, memo_id, hotel.senior)).step_key == "report"


async def test_waiting_list_digest_and_reminder_name_the_same(hotel: Hotel) -> None:
    """«Ждут меня», утреннее уведомление и «Напомнить» говорят об одних и тех же людях и записках;
    возраст — с открытия шага, хотя список «На ознакомление» выдан раньше."""
    await set_up(hotel, memo_acknowledgements_enabled=True)
    memo_id = await approved(hotel, acks=(hotel.senior,))

    async def counted() -> dict[uuid.UUID, int]:
        with tenant_context(hotel.tenant_id):
            people = [hotel.outsider.user_id, hotel.senior.user_id, hotel.author.user_id]
            return {row.user_id: row.count for row in await memos_api.waiting_digest(people)}

    assert await waiting_ids(hotel, hotel.outsider) == {memo_id}
    assert await counted() == {hotel.outsider.user_id: 1, hotel.senior.user_id: 1}
    with tenant_context(hotel.tenant_id):
        sent_to = await memos_api.remind(hotel.author, memo_id)
        assert sent_to.to_execute and set(sent_to.user_ids) == set(
            ids(hotel.outsider, hotel.senior)
        )
    remind = memos_api.remind
    assert await refusal(hotel, remind(hotel.author, memo_id)) == CHANGED  # раз в день на шаг
    assert await refusal(hotel, remind(hotel.boss, memo_id)) == CHANGED
    await mark(hotel, hotel.outsider, memo_id, PAID)
    with tenant_context(hotel.tenant_id):
        [row] = await memos_api.list_memos(hotel.senior, Box.WAITING)
        paid = (await execution(hotel, memo_id)).history[0].marked_at
        assert row.waiting_since == paid and row.execution is not None
        assert row.execution.step_title == "Авансовый отчёт"
        # Новый шаг — новое напоминание в тот же день.
        assert (await memos_api.remind(hotel.author, memo_id)).user_ids == [hotel.senior.user_id]
    await mark(hotel, hotel.senior, memo_id, REPORTED)
    assert await refusal(hotel, remind(hotel.author, memo_id)) == CHANGED
    assert await waiting_ids(hotel, hotel.outsider) == set()


async def test_author_on_the_step_marks_own_memo(hotel: Hotel) -> None:
    """Кассир написал записку сам: платить ли, решили подписавшие, и отметить он вправе."""
    await set_up(hotel, memo_execution_chains=chains(hotel, cashiers=(hotel.author,)))
    memo_id = await approved(hotel)
    assert (await mark(hotel, hotel.author, memo_id, PAID)).step_key == "report"


async def test_execution_outlives_the_flag(hotel: Hotel) -> None:
    await set_up(hotel)
    memo_id = await approved(hotel)
    await set_up(hotel, memo_routes_enabled=False)
    assert memo_id in await waiting_ids(hotel, hotel.outsider)
    assert (await mark(hotel, hotel.outsider, memo_id, PAID)).step_key == "report"


async def test_acknowledger_does_not_see_the_execution(hotel: Hotel) -> None:
    await set_up(hotel, memo_acknowledgements_enabled=True)
    memo_id = await approved(hotel, acks=(hotel.signer_a,))
    await mark(hotel, hotel.outsider, memo_id, PAID)
    shown = await card(hotel, hotel.signer_a, memo_id)
    assert shown.acknowledgements and shown.execution is None
    assert (await card(hotel, hotel.outsider, memo_id)).execution is not None

    async def listed(staff: StaffContext, box: Box = Box.ALL) -> memos_api.ExecutionSummary | None:
        with tenant_context(hotel.tenant_id):
            [row] = await memos_api.list_memos(staff, box)
        return row.execution

    # И строкой списка: участникам хода и бухгалтерии — да, ознакомляемому — нет.
    for box in (Box.ALL, Box.WAITING):
        assert await listed(hotel.signer_a, box) is None
    for staff in (hotel.author, hotel.signer_b, hotel.boss, hotel.outsider, hotel.senior):
        assert await listed(staff) is not None
    # Ознакомляемого поставили на кассу: он исполнитель открытого шага — теперь видит.
    await mark(hotel, hotel.outsider, memo_id, UNDO)
    await set_up(
        hotel,
        memo_acknowledgements_enabled=True,
        memo_execution_chains=chains(hotel, cashiers=(hotel.signer_a,)),
    )
    assert await listed(hotel.signer_a) is not None


async def test_edited_history_is_seen(hotel: Hotel) -> None:
    """Отметка ключом: подменённый вид, номер или причина — «не сходится» и у пароля; удалённая
    строка и чужой открытый шаг — `intact` False."""
    device = await _device(hotel.outsider)
    await set_up(hotel)
    memo_id = await approved(hotel)
    await mark(hotel, hotel.outsider, memo_id, PAID, device=device)
    await mark(hotel, hotel.senior, memo_id, REPORTED)
    history = (await execution(hotel, memo_id)).history
    assert [row.proof_status for row in history] == [
        ProofStatus.VERIFIED,
        ProofStatus.PASSWORD_ONLY,
    ]

    async def change(statement: object) -> memos_api.ExecutionRead:
        with tenant_context(hotel.tenant_id):
            async with guards_off(), session_scope() as session:
                await session.execute(statement)  # type: ignore[call-overload]
        return await execution(hotel, memo_id)

    second = MemoExecution.seq == 2
    changed = await change(update(MemoExecution).where(second).values(step_key="kassa"))
    assert changed.history[1].proof_status is ProofStatus.MISMATCH
    changed = await change(
        update(MemoExecution).where(MemoExecution.seq == 1).values(number_ciphertext=None)
    )
    assert changed.history[0].proof_status is ProofStatus.MISMATCH
    assert (await change(delete(MemoExecution).where(MemoExecution.seq == 1))).intact is False


async def test_deleted_last_mark_is_seen(hotel: Hotel) -> None:
    await set_up(hotel)
    memo_id = await approved(hotel)
    await mark(hotel, hotel.outsider, memo_id, PAID)
    with tenant_context(hotel.tenant_id):
        async with guards_off(), session_scope() as session:
            await session.execute(delete(MemoExecution))
    assert (await execution(hotel, memo_id)).intact is False


async def test_rows_hold_ciphertext_and_other_hotel_sees_nothing(hotel: Hotel) -> None:
    await set_up(hotel)
    memo_id = await approved(hotel)
    await mark(
        hotel, hotel.outsider, memo_id, memos_api.DoneIntent(step_key="kassa", number="НОМЕР-7")
    )
    await mark(hotel, hotel.outsider, memo_id, FIX.model_copy(update={"reason": "ПРИЧИНА"}))
    columns = "number_ciphertext, reason_ciphertext, proof_ciphertext"
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            rows = (await session.execute(text(f"SELECT {columns} FROM memo_executions"))).all()  # noqa: S608
            form = await session.scalar(select(Memo.form_ciphertext).where(Memo.id == memo_id))
    stored = b"".join(blob for row in rows for blob in row if blob is not None) + (form or b"")
    for plain in ("НОМЕР-7", "ПРИЧИНА", "181", "Касса", '"method"'):
        assert plain.encode() not in stored
    other = await make_hotel("hotel-memos-b")
    assert await refusal(other, memos_api.begin_execution(other.boss, memo_id, PAID)) == GONE
    with tenant_context(other.tenant_id):
        async with session_scope() as session:
            assert await session.scalar(select(func.count()).select_from(MemoExecution)) == 0


async def test_marks_leave_with_the_memo_and_hold_the_name(hotel: Hotel) -> None:
    """Отметки уходят сроком записки, а пока она есть, имя отметившего не обезличивают."""
    await set_up(hotel)
    memo_id = await approved(hotel)
    await mark(hotel, hotel.outsider, memo_id, PAID)
    with tenant_context(hotel.tenant_id):
        assert await memos_api.staff_held_by_memos(ids(hotel.outsider)) == {hotel.outsider.user_id}
        async with session_scope() as session:
            old = utc_now() - timedelta(days=4000)
            await session.execute(update(Memo).where(Memo.id == memo_id).values(sent_at=old))
        assert await memos_api.delete_expired_memos(drafts_before=old) == 1
        async with session_scope() as session:
            assert await session.scalar(select(func.count()).select_from(MemoExecution)) == 0
