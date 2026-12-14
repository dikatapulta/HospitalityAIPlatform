"""«Напомнить» и утренняя выборка (spec 0077 §14.3–§14.4, #1381).

«Напомнить» — автору на подписи (кому — не подписавшие этапа) и спросившему на вопросе (кому —
автор); раз в сутки отеля на шаг, новый шаг — можно снова; не участнику — ERR-MEMO-001, участнику
не на своём шаге — ERR-MEMO-002. Утренняя выборка — то же, что «Ждут меня»: число и самое старое.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.tests.conftest import BODY, TITLE, Hotel, act, configure, sent_memo
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

SIGN = memos_api.SignIntent()
ALMATY = ZoneInfo("Asia/Almaty")


async def _remind(hotel: Hotel, staff: StaffContext, memo_id: uuid.UUID) -> memos_api.MemoReminder:
    with tenant_context(hotel.tenant_id):
        return await memos_api.remind(staff, memo_id)


async def _refused(hotel: Hotel, staff: StaffContext, memo_id: uuid.UUID) -> str:
    with pytest.raises(AppError) as refused:
        await _remind(hotel, staff, memo_id)
    return refused.value.code


async def _card(hotel: Hotel, memo_id: uuid.UUID) -> memos_api.MemoCard:
    with tenant_context(hotel.tenant_id):
        return await memos_api.get_memo(hotel.author, memo_id)


def _shift_clock(monkeypatch: pytest.MonkeyPatch, delta: timedelta) -> None:
    """Часы модуля вперёд: «завтра» без ожидания."""
    moment = utc_now() + delta
    monkeypatch.setattr("hospitality.modules.memos.reminding.utc_now", lambda: moment)


async def test_author_reminds_waiting_signers_once_per_hotel_day(
    hotel: Hotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    memo_id = await sent_memo(hotel)
    before = await _card(hotel, memo_id)
    sent = await _remind(hotel, hotel.author, memo_id)
    assert sent.user_ids == [hotel.signer_a.user_id] and not sent.to_author
    assert sent.number == before.number
    card = await _card(hotel, memo_id)
    assert card.reminded_at is not None
    assert card.updated_at == before.updated_at  # напоминание — не шаг: «Мои» не сдвигаются
    assert await _refused(hotel, hotel.author, memo_id) == "ERR-MEMO-002"
    _shift_clock(monkeypatch, timedelta(days=1))
    assert (await _remind(hotel, hotel.author, memo_id)).user_ids == [hotel.signer_a.user_id]


async def test_new_stage_can_be_reminded_the_same_day(hotel: Hotel) -> None:
    memo_id = await sent_memo(hotel)
    await _remind(hotel, hotel.author, memo_id)
    await act(hotel, hotel.signer_a, memo_id, SIGN)
    assert (await _card(hotel, memo_id)).reminded_at is None  # прошлое — до начала шага
    assert (await _remind(hotel, hotel.author, memo_id)).user_ids == [hotel.signer_b.user_id]


async def test_asker_reminds_author_and_answer_opens_a_new_step(hotel: Hotel) -> None:
    memo_id = await sent_memo(hotel)
    with tenant_context(hotel.tenant_id):
        await memos_api.ask_question(hotel.signer_a, memo_id, memos_api.MemoText(text="Сколько?"))
    assert await _refused(hotel, hotel.author, memo_id) == "ERR-MEMO-002"  # ждут его самого
    sent = await _remind(hotel, hotel.signer_a, memo_id)
    assert sent.user_ids == [hotel.author.user_id] and sent.to_author
    assert await _refused(hotel, hotel.signer_a, memo_id) == "ERR-MEMO-002"
    with tenant_context(hotel.tenant_id):
        await memos_api.answer_question(hotel.author, memo_id, memos_api.MemoText(text="40"))
    # Напоминание автору о вопросе не отнимает у него напоминание подписанту после ответа.
    assert (await _remind(hotel, hotel.author, memo_id)).user_ids == [hotel.signer_a.user_id]


async def test_only_author_or_asker_may_remind(hotel: Hotel) -> None:
    memo_id = await sent_memo(hotel)
    assert await _refused(hotel, hotel.outsider, memo_id) == "ERR-MEMO-001"
    assert await _refused(hotel, hotel.signer_a, memo_id) == "ERR-MEMO-002"  # его этап, не его шаг
    await act(hotel, hotel.signer_a, memo_id, SIGN)
    await act(hotel, hotel.signer_b, memo_id, SIGN)
    await act(hotel, hotel.boss, memo_id, SIGN)
    assert await _refused(hotel, hotel.author, memo_id) == "ERR-MEMO-002"  # закрыта


def test_same_hotel_day_follows_hotel_calendar() -> None:
    evening = datetime(2026, 12, 9, 18, 30, tzinfo=ALMATY)
    assert memos_api.same_hotel_day(evening, evening + timedelta(hours=5), ALMATY)
    assert not memos_api.same_hotel_day(evening, evening + timedelta(hours=6), ALMATY)


async def test_waiting_digest_counts_what_waits_and_names_the_oldest(hotel: Hotel) -> None:
    first = await sent_memo(hotel)
    await sent_memo(hotel)
    second = await sent_memo(hotel, signers=(hotel.signer_b,))
    with tenant_context(hotel.tenant_id):
        await memos_api.ask_question(hotel.signer_b, second, memos_api.MemoText(text="Когда?"))
    people = [hotel.author, hotel.signer_a, hotel.signer_b, hotel.outsider]
    with tenant_context(hotel.tenant_id):
        digest = {
            row.user_id: row
            for row in await memos_api.waiting_digest([staff.user_id for staff in people])
        }
        menu = await memos_api.list_memos(hotel.signer_a, memos_api.MemoBox.WAITING)
    oldest = (await _card(hotel, first)).sent_at
    assert set(digest) == {hotel.author.user_id, hotel.signer_a.user_id}
    assert digest[hotel.signer_a.user_id].count == len(menu) == 2
    assert digest[hotel.signer_a.user_id].oldest_since == oldest
    assert digest[hotel.author.user_id].count == 1  # вопрос ждёт автора


async def test_digest_day_mark(hotel: Hotel) -> None:
    today = date(2026, 12, 9)
    with tenant_context(hotel.tenant_id):
        assert not await memos_api.digest_sent(today)
        await memos_api.mark_digest_sent(today)
        assert await memos_api.digest_sent(today)
        assert not await memos_api.digest_sent(today + timedelta(days=1))
        await memos_api.mark_digest_sent(today + timedelta(days=1))
        assert await memos_api.digest_sent(today + timedelta(days=1))


async def test_waiting_digest_counts_open_acknowledgements(hotel: Hotel) -> None:
    """Ознакомление ждёт с выдачи (§14.1): утреннее число его тоже считает, отметил — нет."""
    await configure(hotel.tenant_id, memo_acknowledgements_enabled=True)
    with tenant_context(hotel.tenant_id):
        memo_id = await memos_api.create_draft(
            hotel.author,
            memos_api.MemoDraftInput(
                template_key=None,
                title=TITLE,
                body=BODY,
                recipient_ids=(),
                ack_user_ids=(hotel.outsider.user_id,),
            ),
        )
    await act(hotel, hotel.author, memo_id, memos_api.SendIntent(), device=hotel.author_device)
    with tenant_context(hotel.tenant_id):
        [row] = await memos_api.waiting_digest([hotel.outsider.user_id])
    assert row.count == 1 and row.oldest_since == (await _card(hotel, memo_id)).sent_at
