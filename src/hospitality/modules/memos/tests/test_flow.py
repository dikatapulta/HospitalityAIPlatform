"""Ход записки по этапам (spec 0077 §3, §12, #1278): черновик → этап за этапом → согласована;
«на переделку» и отказ закрывают; каждый лишний переход — ERR-MEMO-002."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable

import pytest

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos import reading
from hospitality.modules.memos.tests.conftest import (
    STROKES,
    TITLE,
    Hotel,
    act,
    draft,
    sent_memo,
    stage_of,
)
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_confirm import ConfirmationMethod, ProofStatus
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context
from tests.test_staff_auth import PASSWORD

Status = memos_api.MemoStatus
Response = memos_api.SignatureResponse
SIGN = memos_api.SignIntent()


async def _code(call: Awaitable[object]) -> str:
    with pytest.raises(AppError) as error:
        await call
    return error.value.code


async def _card(hotel: Hotel, memo_id: uuid.UUID) -> memos_api.MemoCard:
    with tenant_context(hotel.tenant_id):
        return await memos_api.get_memo(hotel.author, memo_id)


async def _ids(staff: StaffContext, box: memos_api.MemoBox) -> set[uuid.UUID]:
    return {row.id for row in await memos_api.list_memos(staff, box)}


async def test_memo_goes_stage_by_stage_to_approval(hotel: Hotel) -> None:
    """Этап 1 → 2 → 3; подписал последний — согласована, каждая подпись с подтверждением."""
    memo_id = await sent_memo(hotel)
    card = await _card(hotel, memo_id)
    assert (card.status, card.current_stage) == (Status.SIGNING, 1)
    assert card.number is not None and card.number.startswith("СЗ-") and card.number.endswith("/1")
    assert card.title == TITLE and card.content_intact and card.addressee_id is None
    assert card.final_recipient_ids == [hotel.boss.user_id]

    assert await act(hotel, hotel.signer_a, memo_id, SIGN) is Status.SIGNING
    assert (await _card(hotel, memo_id)).current_stage == 2
    assert await act(hotel, hotel.signer_b, memo_id, SIGN) is Status.SIGNING
    assert await act(hotel, hotel.boss, memo_id, SIGN) is Status.APPROVED

    card = await _card(hotel, memo_id)
    assert card.decided_at is not None and card.current_stage == 3
    sheet = {(row.user_id, row.role): row for row in card.signatures}
    author = sheet[(hotel.author.user_id, memos_api.SignatureRole.AUTHOR)]
    assert author.method is ConfirmationMethod.PASSKEY
    assert author.proof_status is ProofStatus.VERIFIED
    assert author.sample is not None and author.sample.strokes == STROKES
    stages = {
        row.user_id: (row.stage, row.response, row.proof_status)
        for row in card.signatures
        if row.role is memos_api.SignatureRole.SIGNER
    }
    assert stages == {
        hotel.signer_a.user_id: (1, Response.SIGNED, ProofStatus.PASSWORD_ONLY),
        hotel.signer_b.user_id: (2, Response.SIGNED, ProofStatus.PASSWORD_ONLY),
        hotel.boss.user_id: (3, Response.SIGNED, ProofStatus.PASSWORD_ONLY),
    }


async def test_next_stage_waits_for_everyone_on_the_current_one(hotel: Hotel) -> None:
    """Двое на этапе 1: этап 2 начинается после обоих (§3.3)."""
    await stage_of(hotel, hotel.senior, 1)
    with tenant_context(hotel.tenant_id):
        await memos_api.set_signature_sample(hotel.senior, STROKES)
    memo_id = await sent_memo(hotel, signers=(hotel.signer_a, hotel.senior, hotel.boss))
    with tenant_context(hotel.tenant_id):
        assert await _ids(hotel.senior, memos_api.MemoBox.WAITING) == {memo_id}
        assert await _ids(hotel.signer_a, memos_api.MemoBox.WAITING) == {memo_id}
    await act(hotel, hotel.signer_a, memo_id, SIGN)
    assert (await _card(hotel, memo_id)).current_stage == 1
    with tenant_context(hotel.tenant_id):
        assert await _ids(hotel.boss, memos_api.MemoBox.WAITING) == set()
    await act(hotel, hotel.senior, memo_id, SIGN)
    assert (await _card(hotel, memo_id)).current_stage == 3


async def test_later_stage_does_not_see_the_memo_before_its_turn(hotel: Hotel) -> None:
    """До своего этапа получатель записки не видит и подписать не может (§3.5)."""
    memo_id = await sent_memo(hotel)
    with tenant_context(hotel.tenant_id):
        assert await _ids(hotel.boss, memos_api.MemoBox.ALL) == set()
        not_found = memos_api.ERR_MEMO_NOT_FOUND
        assert await _code(memos_api.get_memo(hotel.boss, memo_id)) == not_found
        assert await _code(memos_api.begin_action(hotel.boss, memo_id, SIGN)) == not_found
    await act(hotel, hotel.signer_a, memo_id, SIGN)
    await act(hotel, hotel.signer_b, memo_id, SIGN)
    with tenant_context(hotel.tenant_id):
        assert await _ids(hotel.boss, memos_api.MemoBox.WAITING) == {memo_id}


async def test_return_and_reject_close_the_memo_with_a_comment(hotel: Hotel) -> None:
    """«На переделку» и «Отказ» закрывают записку: дальше она не идёт (§3.4)."""
    returned_id = await sent_memo(hotel)
    back = memos_api.ReturnIntent(comment="Добавьте смету")
    assert await act(hotel, hotel.signer_a, returned_id, back) is Status.RETURNED
    card = await _card(hotel, returned_id)
    row = next(row for row in card.signatures if row.user_id == hotel.signer_a.user_id)
    assert (row.response, row.comment) == (Response.RETURNED, "Добавьте смету")
    assert row.proof_status is ProofStatus.PASSWORD_ONLY and card.decided_at is not None
    with tenant_context(hotel.tenant_id):
        assert await _ids(hotel.signer_b, memos_api.MemoBox.ALL) == set()

    rejected_id = await sent_memo(hotel)
    await act(hotel, hotel.signer_a, rejected_id, SIGN)
    no = memos_api.RejectIntent(comment="Нет бюджета")
    assert await act(hotel, hotel.signer_b, rejected_id, no) is Status.REJECTED
    assert await _code(act(hotel, hotel.boss, rejected_id, SIGN)) == memos_api.ERR_MEMO_NOT_FOUND
    with pytest.raises(ValueError, match="at least 1"):
        memos_api.RejectIntent(comment="")


async def test_question_stops_the_memo_until_the_author_answers(hotel: Hotel) -> None:
    """Вопрос: записка стоит, автору — в «Ждут меня»; ответ возвращает её тому же (§3.4)."""
    memo_id = await sent_memo(hotel)
    asked = memos_api.MemoText(text="Какой поставщик?")
    with tenant_context(hotel.tenant_id):
        await memos_api.ask_question(hotel.signer_a, memo_id, asked)
        assert await _ids(hotel.author, memos_api.MemoBox.WAITING) == {memo_id}
        assert await _ids(hotel.signer_a, memos_api.MemoBox.WAITING) == set()
        wrong = memos_api.ERR_MEMO_WRONG_STATE
        assert await _code(memos_api.begin_action(hotel.signer_a, memo_id, SIGN)) == wrong
        assert await _code(memos_api.ask_question(hotel.signer_a, memo_id, asked)) == wrong
        not_author = memos_api.answer_question(hotel.signer_a, memo_id, asked)
        assert await _code(not_author) == memos_api.ERR_MEMO_NOT_FOUND
        asker = await memos_api.answer_question(
            hotel.author, memo_id, memos_api.MemoText(text="ТОО «Текстиль»")
        )
        assert asker == hotel.signer_a.user_id
        assert await _ids(hotel.signer_a, memos_api.MemoBox.WAITING) == {memo_id}
    card = await _card(hotel, memo_id)
    assert card.status is Status.SIGNING
    [question] = card.questions
    assert (question.asked_by_id, question.question, question.answer) == (
        hotel.signer_a.user_id,
        "Какой поставщик?",
        "ТОО «Текстиль»",
    )
    assert await act(hotel, hotel.signer_a, memo_id, SIGN) is Status.SIGNING


async def test_route_is_fixed_by_sending(hotel: Hotel) -> None:
    """Правка этапов в «Сотрудниках» после отправки маршрут не меняет (§3.2)."""
    memo_id = await sent_memo(hotel)
    await stage_of(hotel, hotel.signer_a, 5)
    await stage_of(hotel, hotel.outsider, 1, required=True)
    card = await _card(hotel, memo_id)
    assert [(row.user_id, row.stage) for row in card.signatures if row.stage] == [
        (hotel.signer_a.user_id, 1),
        (hotel.signer_b.user_id, 2),
        (hotel.boss.user_id, 3),
    ]
    assert card.content_intact and card.current_stage == 1


async def test_required_stages_join_only_above_the_author(hotel: Hotel) -> None:
    """Обязательный встаёт сам, если его этап выше этапа автора; ниже и равный — нет (§3.1)."""
    await stage_of(hotel, hotel.boss, 3, required=True)
    await stage_of(hotel, hotel.signer_a, 1, required=True)
    await stage_of(hotel, hotel.author, 2)
    with tenant_context(hotel.tenant_id):
        memo_id = await memos_api.create_draft(hotel.author, draft(hotel, signers=()))
    card = await _card(hotel, memo_id)
    assert [row.user_id for row in card.signatures] == [hotel.boss.user_id]
    await stage_of(hotel, hotel.author, None)
    with tenant_context(hotel.tenant_id):
        memo_id = await memos_api.create_draft(hotel.author, draft(hotel, signers=()))
    card = await _card(hotel, memo_id)
    assert {row.user_id for row in card.signatures} == {hotel.boss.user_id, hotel.signer_a.user_id}


async def test_recipients_are_checked(hotel: Hotel) -> None:
    """Получатель — действующий сотрудник с этапом, не автор; пусто — не отправить (§3.1)."""
    no_stage = draft(hotel, signers=(hotel.outsider,))
    self_recipient = draft(hotel, signers=(hotel.author,))
    unknown_template = draft(hotel).model_copy(update={"template_key": "nope"})
    with tenant_context(hotel.tenant_id):
        for bad in (no_stage, self_recipient, unknown_template):
            with pytest.raises(AppError) as error:
                await memos_api.create_draft(hotel.author, bad)
            assert error.value.status_code == 422
        empty_id = await memos_api.create_draft(hotel.author, draft(hotel, signers=()))
        with pytest.raises(AppError) as error:
            await memos_api.begin_action(hotel.author, empty_id, memos_api.SendIntent())
        assert (error.value.details or [{}])[0]["reason"] == "empty"
        draft_id = await memos_api.create_draft(hotel.author, draft(hotel))
    await stage_of(hotel, hotel.signer_b, None)
    with tenant_context(hotel.tenant_id):
        with pytest.raises(AppError) as error:
            await memos_api.begin_action(hotel.author, draft_id, memos_api.SendIntent())
        assert (error.value.details or [{}])[0]["reason"] == "no_stage"


async def test_every_extra_transition_is_wrong_state(hotel: Hotel) -> None:
    """Повтор из второй вкладки и действие не по статусу — ERR-MEMO-002 (§3)."""
    wrong = memos_api.ERR_MEMO_WRONG_STATE
    with tenant_context(hotel.tenant_id):
        draft_id = await memos_api.create_draft(hotel.author, draft(hotel))
        assert await _code(memos_api.create_based_on(hotel.author, draft_id)) == wrong
    memo_id = await sent_memo(hotel)
    with tenant_context(hotel.tenant_id):
        assert await _code(memos_api.update_draft(hotel.author, memo_id, draft(hotel))) == wrong
        send = memos_api.SendIntent()
        assert await _code(memos_api.begin_action(hotel.author, memo_id, send)) == wrong
        text = memos_api.MemoText(text="ответ")
        assert await _code(memos_api.answer_question(hotel.author, memo_id, text)) == wrong
    await act(hotel, hotel.signer_a, memo_id, SIGN)
    assert await _code(act(hotel, hotel.signer_a, memo_id, SIGN)) == wrong
    await act(hotel, hotel.signer_b, memo_id, SIGN)
    await act(hotel, hotel.boss, memo_id, SIGN)
    with tenant_context(hotel.tenant_id):
        assert await _code(memos_api.withdraw(hotel.author, memo_id)) == wrong
    assert await _code(act(hotel, hotel.boss, memo_id, SIGN)) == wrong


async def test_second_tab_confirmation_is_refused(hotel: Hotel) -> None:
    """Две вкладки открыли окно подтверждения подписи: вторая получает ERR-MEMO-002."""
    memo_id = await sent_memo(hotel)
    with tenant_context(hotel.tenant_id):
        first = await memos_api.begin_action(hotel.signer_a, memo_id, SIGN)
        second = await memos_api.begin_action(hotel.signer_a, memo_id, SIGN)
        for request, expected in ((first, None), (second, memos_api.ERR_MEMO_WRONG_STATE)):
            answer = memos_api.PasswordAnswer(
                challenge_id=request.challenge_id, password=PASSWORD, client_ip="ip-tab"
            )
            call = memos_api.complete_action(hotel.signer_a, memo_id, SIGN, answer)
            if expected is None:
                assert await call is Status.SIGNING
            else:
                assert await _code(call) == expected


async def test_returned_memo_is_rewritten_as_a_new_draft(hotel: Hotel) -> None:
    """«На переделку» запись не открывает: новая — с тем же текстом, получателями и «взамен»."""
    memo_id = await sent_memo(hotel, signers=(hotel.signer_a, hotel.boss))
    back = memos_api.ReturnIntent(comment="Добавьте смету")
    assert await act(hotel, hotel.signer_a, memo_id, back) is Status.RETURNED
    with tenant_context(hotel.tenant_id):
        new_id = (await memos_api.create_based_on(hotel.author, memo_id)).id
    card = await _card(hotel, new_id)
    assert (card.status, card.based_on_id, card.number) == (Status.DRAFT, memo_id, None)
    assert card.body == (await _card(hotel, memo_id)).body
    assert [row.user_id for row in card.signatures] == [hotel.signer_a.user_id, hotel.boss.user_id]


async def test_withdrawn_memo_keeps_its_number(hotel: Hotel) -> None:
    first = await sent_memo(hotel)
    with tenant_context(hotel.tenant_id):
        await memos_api.ask_question(hotel.signer_a, first, memos_api.MemoText(text="?"))
        await memos_api.withdraw(hotel.author, first)
    second = await sent_memo(hotel)
    numbers = [(await _card(hotel, memo_id)).number for memo_id in (first, second)]
    assert [number.rsplit("/", 1)[1] for number in numbers if number] == ["1", "2"]
    assert (await _card(hotel, first)).status is Status.WITHDRAWN


async def test_action_without_signature_sample_does_not_start(hotel: Hotel) -> None:
    memo_id = await sent_memo(hotel)
    with tenant_context(hotel.tenant_id):
        assert await memos_api.revoke_signature_sample(hotel.signer_a.user_id)
        code = await _code(memos_api.begin_action(hotel.signer_a, memo_id, SIGN))
        assert code == memos_api.ERR_MEMO_NO_SIGNATURE_SAMPLE
        assert await memos_api.current_signature_sample(hotel.signer_a) is None
        await memos_api.set_signature_sample(hotel.signer_a, STROKES)
    assert await act(hotel, hotel.signer_a, memo_id, SIGN) is Status.SIGNING


async def test_boxes_show_what_waits_for_me(hotel: Hotel) -> None:
    memo_id = await sent_memo(hotel)
    with tenant_context(hotel.tenant_id):
        draft_id = await memos_api.create_draft(hotel.author, draft(hotel))
        assert await _ids(hotel.signer_a, memos_api.MemoBox.WAITING) == {memo_id}
        assert await _ids(hotel.signer_b, memos_api.MemoBox.WAITING) == set()
        assert await _ids(hotel.author, memos_api.MemoBox.MINE) == {memo_id, draft_id}
        # Черновик получателю не виден.
        assert await _ids(hotel.signer_a, memos_api.MemoBox.ALL) == {memo_id}
    await act(hotel, hotel.signer_a, memo_id, SIGN)
    with tenant_context(hotel.tenant_id):
        assert await _ids(hotel.signer_a, memos_api.MemoBox.WAITING) == set()
        assert await _ids(hotel.signer_b, memos_api.MemoBox.WAITING) == {memo_id}
        titles = [
            row.title for row in await memos_api.list_memos(hotel.signer_b, memos_api.MemoBox.ALL)
        ]
        assert titles == [TITLE]


async def test_opening_a_sent_memo_is_logged_for_participants(
    hotel: Hotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Одна строка журнала на сотрудника в сутки отеля; карточка читает последние строки
    и их число (sec#35: открытие циклом журнал не раздувает)."""
    memo_id = await sent_memo(hotel)
    await act(hotel, hotel.signer_a, memo_id, SIGN)
    with tenant_context(hotel.tenant_id):
        for _ in range(3):
            await memos_api.get_memo(hotel.signer_a, memo_id)
        card = await memos_api.get_memo(hotel.signer_b, memo_id)
        assert [view.user_id for view in card.views] == [
            hotel.signer_a.user_id,
            hotel.signer_b.user_id,
        ]
        assert card.views_total == 2
        monkeypatch.setattr(reading, "MAX_VIEWS_READ", 1)
        latest = await memos_api.get_memo(hotel.signer_a, memo_id)
    assert [view.user_id for view in latest.views] == [hotel.signer_b.user_id]
    assert latest.views_total == 2
