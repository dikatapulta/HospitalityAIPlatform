"""«Изменить» и «Отменить мероприятие» (spec 0117 §6, §11; #1902): заменяются все три записки, ни
одна прежняя не остаётся на подписи или на исполнении, после выдачи денег не меняется ничего;
гонки — с вынужденным чередованием."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

import pytest
from sqlalchemy import func, select, update

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos import banquet_changing, executing, service, signing
from hospitality.modules.memos.banquet_change_plan import CHANGED_REASON
from hospitality.modules.memos.banquet_models import MemoBanquet, MemoBanquetChange
from hospitality.modules.memos.execution_models import MemoExecution
from hospitality.modules.memos.models import Memo
from hospitality.modules.memos.tests import banquet
from hospitality.modules.memos.tests.banquet import (
    CANCEL,
    DAY,
    KITCHEN,
    SERVICE,
    SUPPLY,
    TITLES,
    approved,
    begun,
    change,
    close,
    created,
    event,
    first_signer,
    sent,
    set_up,
    sign,
)
from hospitality.modules.memos.tests.conftest import Hotel, act, guards_off
from hospitality.modules.memos.tests.payment import (
    SEND,
    SIGN,
    card,
    execution,
    mark,
    refusal,
    waiting_ids,
)
from hospitality.modules.memos.tests.payout import ACCRUED, PAID
from hospitality.modules.memos.tests.test_attachments import PDF, FakeFileStorageAdapter
from hospitality.platform.memo_routes_config import MemoBanquetSettings
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_confirm import ProofStatus
from hospitality.shared.db import session_scope
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.tenancy import tenant_context

Status = memos_api.MemoStatus
State = memos_api.ExecutionState
KINDS = (SERVICE, KITCHEN, SUPPLY)
NOT_FOUND = (memos_api.ERR_MEMO_NOT_FOUND, "")
CHANGED = (memos_api.ERR_MEMO_WRONG_STATE, "")
PAYOUT_DONE = (VALIDATION_ERROR_CODE, "payout_done")
RETURN = memos_api.ReturnIntent(comment="Нет меню")
REJECT = memos_api.RejectIntent(comment="Дорого")


async def _live(hotel: Hotel) -> list[tuple[uuid.UUID, Status]]:
    """Записки отеля, по которым ещё можно подписать или заплатить."""
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            rows = await session.execute(
                select(Memo.id, Memo.status, Memo.execution_step).order_by(Memo.created_at)
            )
    open_ones = (Status.DRAFT, Status.SIGNING, Status.QUESTION)
    return [(memo_id, status) for memo_id, status, step in rows if status in open_ones or step]


async def _nobody_waits(hotel: Hotel, memo_ids: Iterable[uuid.UUID]) -> None:
    for staff in (
        *(hotel.signer_a, hotel.signer_b, hotel.senior, hotel.boss),
        *(hotel.other_manager, hotel.outsider, hotel.author),
    ):
        assert not set(memo_ids) & await waiting_ids(hotel, staff)


async def test_three_new_drafts_replace_the_old_before_any_signature(hotel: Hotel) -> None:
    """Подтверждено один раз — отозваны все три, взамен — черновики с новыми числами и прежним
    текстом автора."""
    await set_up(hotel)
    memos = await created(hotel)
    text = memos_api.MemoDraftInput(title="x", body="Просим с 16:00")
    with tenant_context(hotel.tenant_id):
        await memos_api.update_draft(hotel.author, memos[SERVICE], text)
    for memo_id in memos.values():
        await act(hotel, hotel.author, memo_id, SEND)

    done = await close(hotel, memos[KITCHEN], change(day="2027-03-01", hall="Терраса"))

    assert done.kind is memos_api.BanquetChangeKind.CHANGED
    assert await _live(hotel) == [(memo_id, Status.DRAFT) for memo_id in done.memo_ids]
    for place, (kind, old_id) in enumerate(memos.items()):
        old = await card(hotel, hotel.author, old_id)
        new = await card(hotel, hotel.author, done.memo_ids[place])
        assert old.status is Status.WITHDRAWN and new.route_kind is kind
        assert (new.title, new.based_on_id) == (f"{TITLES[kind]} · 01.03.2027", old_id)
        assert old.banquet is not None and old.banquet.event.guests == 101  # подписанное — прежнее
        assert new.banquet is not None and new.banquet.event == memos_api.BanquetEvent(
            title=banquet.EVENT, day=DAY.replace(month=3, day=1), start="18:00", hall="Терраса",
            guests=150,
        )  # fmt: skip
        assert [item.memo_id for item in new.banquet.memos] == done.memo_ids
        assert old.banquet_closed is not None and new.banquet_closed is None
        assert old.banquet_closed.replacement == new.banquet.memos[place]
    assert (await card(hotel, hotel.author, done.memo_ids[0])).body == "Просим с 16:00"
    # Подписать успел только автор: узнать должны те, у кого записка стояла.
    assert [(item.taken_off, item.user_ids) for item in done.closed] == [
        (False, [first_signer(hotel, kind).user_id]) for kind in KINDS
    ]
    await _nobody_waits(hotel, memos.values())


async def test_change_after_one_signature(hotel: Hotel) -> None:
    await set_up(hotel)
    memos = await sent(hotel)
    await act(hotel, hotel.senior, memos[KITCHEN], SIGN)
    done = await close(hotel, memos[SERVICE], change())
    assert await _live(hotel) == [(memo_id, Status.DRAFT) for memo_id in done.memo_ids]
    kitchen = done.closed[1]
    assert set(kitchen.user_ids) == {hotel.senior.user_id, hotel.boss.user_id}
    # Подпись осталась на листе прежней записки, и сходится она с прежним.
    shown = await card(hotel, hotel.senior, memos[KITCHEN])
    assert shown.status is Status.WITHDRAWN and shown.content_intact
    assert [row.response for row in shown.signatures][:2] == ["signed", "signed"]
    assert shown.banquet_closed is not None and shown.banquet_closed.replacement is None


async def test_change_after_three_approvals_takes_them_off(hotel: Hotel) -> None:
    """Согласованные сняты с исполнения, начисление, сделанное до того, видно; ключ подписал одно
    подтверждение, а сходится каждая отметка. Дальше подписывают и платят по новым."""
    await set_up(hotel)
    memos = await approved(hotel)
    await mark(hotel, hotel.signer_b, memos[SERVICE], ACCRUED)
    done = await close(hotel, memos[SUPPLY], change(), device=hotel.author_device)
    assert await _live(hotel) == [(memo_id, Status.DRAFT) for memo_id in done.memo_ids]
    for kind, memo_id in memos.items():
        shown = await card(hotel, hotel.author, memo_id)
        off = shown.execution
        assert shown.status is Status.APPROVED and shown.content_intact
        assert off is not None and off.state is State.CANCELLED and off.intact
        last = off.history[-1]
        assert (last.kind, last.user_id) == ("cancelled", hotel.author.user_id)
        assert last.reason == CHANGED_REASON
        assert last.proof_status is ProofStatus.VERIFIED, kind
        assert last.step_key == {SERVICE: "till", KITCHEN: "accrual", SUPPLY: "kassa"}[kind]
        closed = shown.banquet_closed
        assert closed is not None and closed.proof_status is ProofStatus.VERIFIED
    # Кому сказать: все подписанты и бухгалтерия — и кто начислил, и у кого ждала касса.
    people = {hotel.signer_a, hotel.boss, hotel.other_manager, hotel.signer_b, hotel.outsider}
    assert set(done.closed[0].user_ids) == {staff.user_id for staff in people}
    assert all(item.taken_off for item in done.closed)
    # Касса ждала записку — карточка ей по-прежнему видна, «Исполнено» по ней уже не поставить.
    till = await card(hotel, hotel.outsider, memos[SERVICE])
    assert till.execution is not None and till.banquet_closed is not None
    call = memos_api.begin_execution(hotel.outsider, memos[SERVICE], PAID)
    assert await refusal(hotel, call) == CHANGED
    reopen = memos_api.ReopenIntent(step_key="accrual", reason="Вернуть")
    call = memos_api.begin_execution(hotel.signer_b, memos[SERVICE], reopen)
    assert await refusal(hotel, call) == CHANGED
    await _nobody_waits(hotel, memos.values())

    for kind, memo_id in zip(KINDS, done.memo_ids, strict=True):
        await act(hotel, hotel.author, memo_id, SEND)
        await sign(hotel, kind, memo_id)
    old, new = [
        await card(hotel, hotel.author, memo_id) for memo_id in (memos[SERVICE], done.memo_ids[0])
    ]
    assert (old.replaced_by_number, new.based_on_number) == (new.number, old.number)
    await mark(hotel, hotel.signer_b, done.memo_ids[0], ACCRUED)
    await mark(hotel, hotel.outsider, done.memo_ids[0], PAID)


@pytest.mark.parametrize("intent", [change(), CANCEL])
async def test_nothing_changes_once_money_is_paid(
    hotel: Hotel, intent: memos_api.BanquetIntent
) -> None:
    await set_up(hotel)
    memos = await approved(hotel)
    await mark(hotel, hotel.signer_b, memos[KITCHEN], ACCRUED)
    await mark(hotel, hotel.outsider, memos[KITCHEN], PAID)
    before = await _live(hotel)
    for memo_id in memos.values():
        call = memos_api.begin_banquet_change(hotel.author, memo_id, intent)
        assert await refusal(hotel, call) == PAYOUT_DONE
        shown = await card(hotel, hotel.author, memo_id)
        assert shown.banquet is not None and shown.banquet.paid and shown.banquet_closed is None
    assert await _live(hotel) == before and len(before) == 2
    # Отметку поставили по ошибке и сняли — денег не выдали, и менять снова можно.
    wrong = memos_api.ReopenIntent(step_key="till", reason="Не выдали")
    await mark(hotel, hotel.outsider, memos[KITCHEN], wrong)
    await close(hotel, memos[KITCHEN], intent)
    assert not {memo_id for memo_id, _ in await _live(hotel)} & set(memos.values())


async def test_money_paid_and_report_still_open(hotel: Hotel) -> None:
    """Касса выдала снабжению наличные, авансового отчёта ещё нет: шаг открыт, а деньги уже ушли."""
    await set_up(hotel)
    memos = await approved(hotel)
    paid = memos_api.DoneIntent(step_key="kassa", number="118")
    assert (await mark(hotel, hotel.outsider, memos[SUPPLY], paid)).state is State.OPEN
    for intent in (change(), CANCEL):
        call = memos_api.begin_banquet_change(hotel.author, memos[SERVICE], intent)
        assert await refusal(hotel, call) == PAYOUT_DONE
    assert len(await _live(hotel)) == 3


async def test_cancel_closes_everything_and_says_why(hotel: Hotel) -> None:
    """Утверждённая, на подписи и возвращённая: первую снимают, вторую отзывают, третья закрыта и
    так. Черновиков нет, причина видна участникам, заново на том же месте записку не завести."""
    await set_up(hotel)
    memos = await sent(hotel)
    await sign(hotel, SERVICE, memos[SERVICE])
    await act(hotel, hotel.signer_b, memos[SUPPLY], RETURN)
    done = await close(hotel, memos[SERVICE], CANCEL)
    assert (done.kind, done.memo_ids) == (memos_api.BanquetChangeKind.CANCELLED, [])
    assert [(item.memo_id, item.taken_off) for item in done.closed] == [
        (memos[SERVICE], True),
        (memos[KITCHEN], False),
    ]
    assert await _live(hotel) == []
    off = await execution(hotel, memos[SERVICE])
    assert off.state is State.CANCELLED and off.history[-1].reason == CANCEL.reason
    for staff, kind in ((hotel.boss, SERVICE), (hotel.senior, KITCHEN), (hotel.signer_b, SUPPLY)):
        closed = (await card(hotel, staff, memos[kind])).banquet_closed
        assert closed is not None and closed.reason == CANCEL.reason
        assert closed.replacement is None and closed.proof_status is ProofStatus.PASSWORD_ONLY
    for memo_id in memos.values():
        for intent in (CANCEL, change()):
            call = memos_api.begin_banquet_change(hotel.author, memo_id, intent)
            assert await refusal(hotel, call) == CHANGED
    for kind in (KITCHEN, SUPPLY):
        again = memos_api.create_based_on(hotel.author, memos[kind])
        assert await refusal(hotel, again) == CHANGED


async def test_only_the_author_and_only_the_latest_version(hotel: Hotel) -> None:
    """Подписант, менеджер и чужой мероприятия не меняют; страница прежней версии — тоже."""
    await set_up(hotel)
    memos = await sent(hotel)
    for staff in (hotel.signer_a, hotel.boss, hotel.other_manager, hotel.outsider):
        for intent in (change(), CANCEL):
            call = memos_api.begin_banquet_change(staff, memos[SERVICE], intent)
            assert await refusal(hotel, call) == NOT_FOUND
    ordinary = memos_api.MemoDraftInput(title="О шторах", body="Текст")
    with tenant_context(hotel.tenant_id):
        plain = await memos_api.create_draft(hotel.author, ordinary)
    call = memos_api.begin_banquet_change(hotel.author, plain, CANCEL)
    assert await refusal(hotel, call) == NOT_FOUND
    await close(hotel, memos[SERVICE], change())
    call = memos_api.begin_banquet_change(hotel.author, memos[SERVICE], change(guests=10))
    assert await refusal(hotel, call) == CHANGED


async def test_what_the_form_must_refuse(hotel: Hotel) -> None:
    """Те же данные подписей не стоят; без порядков и стандарта новых записок не завести, а отменить
    мероприятие можно и тогда."""
    await set_up(hotel)
    memos = await sent(hotel)

    async def refused(intent: memos_api.BanquetIntent) -> tuple[str, str]:
        call = memos_api.begin_banquet_change(hotel.author, memos[SERVICE], intent)
        return await refusal(hotel, call)

    same = memos_api.ChangeBanquetIntent(event=event())
    assert await refused(same) == (VALIDATION_ERROR_CODE, "unchanged")
    base = change(amount_base="prime_cost")
    assert await refused(base) == (VALIDATION_ERROR_CODE, "base_changed")
    # По отказу те же данные подают заново.
    await act(hotel, hotel.senior, memos[KITCHEN], REJECT)
    memos = dict(zip(KINDS, (await close(hotel, memos[SERVICE], same)).memo_ids, strict=True))
    nobody = MemoBanquetSettings(standard_approver_id=hotel.boss.user_id)
    await banquet.configured(hotel, memo_banquets=nobody)
    assert await refused(change()) == (VALIDATION_ERROR_CODE, "route_not_configured")
    assert (await close(hotel, memos[SERVICE], CANCEL)).closed == []  # черновиков никто не видел
    assert await _live(hotel) == []


async def test_replaced_twice_before_sending(hotel: Hotel) -> None:
    """Черновики замены поменяли ещё раз, не отправив: «взамен» ведёт на отправленную, а прежние
    черновики данных нового мероприятия своими не показывают."""
    await set_up(hotel)
    memos = await sent(hotel)
    second = (await close(hotel, memos[SERVICE], change())).memo_ids
    third = (await close(hotel, second[1], change(guests=80))).memo_ids
    for place, kind in enumerate(KINDS):
        assert (await card(hotel, hotel.author, third[place])).based_on_id == memos[kind]
        thrown = await card(hotel, hotel.author, second[place])
        assert thrown.status is Status.WITHDRAWN and thrown.banquet is None
        assert thrown.banquet_closed is not None
        call = memos_api.create_based_on(hotel.author, second[place])
        assert await refusal(hotel, call) == CHANGED
    assert len(await _live(hotel)) == 3


async def test_files_follow_the_memo(
    hotel: Hotel, fake_file_storage: FakeFileStorageAdapter
) -> None:
    """Вложения переезжают копиями, как у «на основе этой»; у отозванного черновика файлы уходят
    вместе с ним (#1927), и изменения подряд потолок неотправленных не копят. Копии отправленной
    записки сверх потолка — отказ до подтверждения."""
    await set_up(hotel, memo_attachments_enabled=True)
    memos = await created(hotel)
    with tenant_context(hotel.tenant_id):
        await memos_api.attach_file(hotel.author, memos[SUPPLY], PDF, "меню.pdf")
    [old] = (await card(hotel, hotel.author, memos[SUPPLY])).attachments
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("hospitality.modules.memos.attachments.UNSENT_MAX_BYTES", len(PDF))
        done = await close(hotel, memos[SUPPLY], change())
        done = await close(hotel, done.memo_ids[2], change(guests=90))
    assert (await card(hotel, hotel.author, memos[SUPPLY])).attachments == []
    [new] = (await card(hotel, hotel.author, done.memo_ids[2])).attachments
    assert (new.name, new.sha256) == (old.name, old.sha256) and new.id != old.id
    assert len(fake_file_storage.keys()) == 1

    await act(hotel, hotel.author, done.memo_ids[2], SEND)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("hospitality.modules.memos.attachments.UNSENT_MAX_BYTES", len(PDF) - 1)
        call = memos_api.begin_banquet_change(hotel.author, done.memo_ids[0], change(guests=80))
        assert await refusal(hotel, call) == (VALIDATION_ERROR_CODE, "unsent_attachments_full")
    done = await close(hotel, done.memo_ids[0], CANCEL)
    [sent_file] = (await card(hotel, hotel.author, done.closed[0].memo_id)).attachments
    assert sent_file.sha256 == old.sha256 and len(fake_file_storage.keys()) == 1


async def test_edited_change_does_not_match(hotel: Hotel) -> None:
    """Подтверждение одно на три записки: переставленная из другой отметка, другая причина или
    версия — «не сходится», хотя подтверждали паролем."""
    await set_up(hotel)
    memos = await approved(hotel)
    other = await approved(hotel)
    await close(hotel, memos[SERVICE], CANCEL)
    await close(hotel, other[SERVICE], CANCEL)

    async def rows(session: Any, memo_id: uuid.UUID) -> MemoExecution:
        found: MemoExecution = await session.scalar(
            select(MemoExecution).where(MemoExecution.memo_id == memo_id)
        )
        return found

    assert (await execution(hotel, memos[SERVICE])).history[0].proof_status == "password_only"
    with tenant_context(hotel.tenant_id):
        async with guards_off(), session_scope() as session:
            mine = await rows(session, memos[SERVICE])
            mine.step_key = "till"
        async with guards_off(), session_scope() as session:
            await session.execute(
                update(MemoBanquetChange).values(version=1, reason_ciphertext=None)
            )
    assert (await execution(hotel, memos[SERVICE])).history[0].proof_status is ProofStatus.MISMATCH
    assert (await execution(hotel, memos[KITCHEN])).history[0].proof_status == "password_only"


class Hold:
    """Первый вызов функции модуля выполняется и держит транзакцию, пока соперник не упрётся в
    блокировку (канон `test_budgets_purchase_races.Hold`)."""

    def __init__(self, patch: pytest.MonkeyPatch, module: Any, name: str) -> None:
        self.inside, self.rival = asyncio.Event(), asyncio.Event()
        self._real: Callable[..., Awaitable[Any]] = getattr(module, name)
        patch.setattr(module, name, self._call)

    async def _call(self, *args: Any, **kwargs: Any) -> Any:
        result = await self._real(*args, **kwargs)
        if not self.inside.is_set():
            self.inside.set()
            await asyncio.wait_for(self.rival.wait(), timeout=10)
            await asyncio.sleep(0.3)
        return result

    async def race(self, first: Awaitable[Any], second: Awaitable[Any]) -> tuple[Any, Any]:
        async def follow() -> Any:
            await asyncio.wait_for(self.inside.wait(), timeout=10)
            self.rival.set()
            return await second

        return await asyncio.gather(first, follow(), return_exceptions=True)


def _code(result: object) -> tuple[str, str]:
    assert isinstance(result, AppError), result
    return result.code, str((result.details or [{}])[0].get("reason", ""))


async def _signed(hotel: Hotel, staff: StaffContext, memo_id: uuid.UUID) -> memos_api.MemoStatus:
    return await act(hotel, staff, memo_id, SIGN)


async def _versions(hotel: Hotel) -> tuple[int, int]:
    """Версия мероприятия и сколько раз его закрывали."""
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            version = await session.scalar(select(func.max(MemoBanquet.version)))
            changes = await session.scalar(select(func.count()).select_from(MemoBanquetChange))
    return version or 0, changes or 0


@pytest.mark.parametrize("second", [change(guests=80), CANCEL])
async def test_two_changes_at_once_leave_three_memos(
    hotel: Hotel, monkeypatch: pytest.MonkeyPatch, second: memos_api.BanquetIntent
) -> None:
    """Мероприятие меняют разом из двух окон: второе видит, что его уже изменили."""
    await set_up(hotel)
    memos = await approved(hotel)
    answers = [
        (memos[SERVICE], change(), await begun(hotel, memos[SERVICE], change())),
        (memos[SUPPLY], second, await begun(hotel, memos[SUPPLY], second)),
    ]
    with tenant_context(hotel.tenant_id):
        one, two = [
            memos_api.complete_banquet_change(hotel.author, memo_id, intent, answer)
            for memo_id, intent, answer in answers
        ]
        first, late = await Hold(monkeypatch, banquet_changing, "_replace").race(one, two)
    assert _code(late) == CHANGED
    assert await _live(hotel) == [(memo_id, Status.DRAFT) for memo_id in first.memo_ids]
    assert await _versions(hotel) == (2, 1)


async def test_signature_during_the_change(hotel: Hotel, monkeypatch: pytest.MonkeyPatch) -> None:
    """Подпись пришла, пока меняли: записка уже отозвана — подписывать нечего."""
    await set_up(hotel)
    memos = await sent(hotel)
    answer = await begun(hotel, memos[SERVICE], change())
    hold = Hold(monkeypatch, banquet_changing, "_replace")
    with tenant_context(hotel.tenant_id):
        call = memos_api.complete_banquet_change(hotel.author, memos[SERVICE], change(), answer)
        done, late = await hold.race(call, _signed(hotel, hotel.senior, memos[KITCHEN]))
    assert _code(late) == CHANGED
    assert await _live(hotel) == [(memo_id, Status.DRAFT) for memo_id in done.memo_ids]


async def test_change_during_a_signature(hotel: Hotel, monkeypatch: pytest.MonkeyPatch) -> None:
    """Подпись успела раньше: промежуточная замене не мешает и остаётся на листе, а последняя
    делает записку утверждённой — подтверждали не это."""
    await set_up(hotel)
    memos = await sent(hotel)
    answer = await begun(hotel, memos[SERVICE], change())
    with tenant_context(hotel.tenant_id), pytest.MonkeyPatch.context() as patch:
        call = memos_api.complete_banquet_change(hotel.author, memos[SERVICE], change(), answer)
        status, done = await Hold(patch, signing, "_hold_chain").race(
            _signed(hotel, hotel.senior, memos[KITCHEN]), call
        )
    assert status is Status.SIGNING
    assert await _live(hotel) == [(memo_id, Status.DRAFT) for memo_id in done.memo_ids]
    assert (await card(hotel, hotel.senior, memos[KITCHEN])).status is Status.WITHDRAWN

    kitchen = done.memo_ids[1]
    await act(hotel, hotel.author, kitchen, SEND)
    for staff in (hotel.senior, hotel.boss):
        await act(hotel, staff, kitchen, SIGN)
    answer = await begun(hotel, kitchen, CANCEL)
    with tenant_context(hotel.tenant_id):
        call = memos_api.complete_banquet_change(hotel.author, kitchen, CANCEL, answer)
        status, late = await Hold(monkeypatch, signing, "_hold_chain").race(
            _signed(hotel, hotel.other_manager, kitchen), call
        )
    assert status is Status.APPROVED and _code(late) == CHANGED
    assert await _versions(hotel) == (2, 1)


async def test_done_and_change_never_both_happen(
    hotel: Hotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Касса отмечает выдачу, пока автор меняет мероприятие, — в обе стороны: либо деньги выданы и
    не изменилось ничего, либо записка снята и платить по ней нельзя."""
    await set_up(hotel)
    memos = await approved(hotel)
    await mark(hotel, hotel.signer_b, memos[SERVICE], ACCRUED)
    answer = await begun(hotel, memos[SERVICE], change())
    with tenant_context(hotel.tenant_id), pytest.MonkeyPatch.context() as patch:
        call = memos_api.complete_banquet_change(hotel.author, memos[SERVICE], change(), answer)
        done, late = await Hold(patch, banquet_changing, "_replace").race(
            call, mark(hotel, hotel.outsider, memos[SERVICE], PAID)
        )
    assert _code(late) == CHANGED
    off = await execution(hotel, memos[SERVICE])
    assert off.state is State.CANCELLED and [row.kind for row in off.history] == [
        "done",
        "cancelled",
    ]

    service_id = done.memo_ids[0]
    await act(hotel, hotel.author, service_id, SEND)
    await sign(hotel, SERVICE, service_id)
    await mark(hotel, hotel.signer_b, service_id, ACCRUED)
    before = await _live(hotel)
    answer = await begun(hotel, service_id, change(guests=80))
    with tenant_context(hotel.tenant_id):
        call = memos_api.complete_banquet_change(
            hotel.author, service_id, change(guests=80), answer
        )
        paid, late = await Hold(monkeypatch, executing, "signer_identity").race(
            mark(hotel, hotel.outsider, service_id, PAID), call
        )
    assert paid.state is State.DONE and _code(late) == PAYOUT_DONE
    assert await _live(hotel) == [row for row in before if row[0] != service_id]
    assert await _versions(hotel) == (2, 1)


async def test_rewriting_one_memo_during_the_change(
    hotel: Hotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """«На основе этой» и изменение мероприятия разом: четвёртой записки не бывает ни при каком
    порядке."""
    await set_up(hotel)
    memos = await sent(hotel)
    await act(hotel, hotel.senior, memos[KITCHEN], RETURN)
    answer = await begun(hotel, memos[SERVICE], change())
    with tenant_context(hotel.tenant_id), pytest.MonkeyPatch.context() as patch:
        call = memos_api.complete_banquet_change(hotel.author, memos[SERVICE], change(), answer)
        done, late = await Hold(patch, banquet_changing, "_replace").race(
            call, memos_api.create_based_on(hotel.author, memos[KITCHEN])
        )
    assert _code(late) == CHANGED
    assert await _live(hotel) == [(memo_id, Status.DRAFT) for memo_id in done.memo_ids]

    kitchen = done.memo_ids[1]
    await act(hotel, hotel.author, kitchen, SEND)
    await act(hotel, hotel.senior, kitchen, RETURN)
    answer = await begun(hotel, kitchen, change(guests=80))
    with tenant_context(hotel.tenant_id):
        call = memos_api.complete_banquet_change(hotel.author, kitchen, change(guests=80), answer)
        copy, late = await Hold(monkeypatch, service, "put_on_place").race(
            memos_api.create_based_on(hotel.author, kitchen), call
        )
    assert _code(late) == CHANGED and copy.draft
    assert {memo_id for memo_id, _ in await _live(hotel)} == {
        done.memo_ids[0],
        copy.id,
        done.memo_ids[2],
    }
