"""Черновик письма «Продаж» (spec 0098 §7, ADR-030 п. 6): что уходит модели и что подставляет
программа. Провайдер — Fake-адаптер (ADR-007); карточки — выдуманные из набора evals.
"""

from __future__ import annotations

import json
import uuid
from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from hospitality.ai.evals.sales_draft import (
    CASES,
    CLIENT,
    CONTACT,
    HOTEL,
    OPEN,
    SENDER,
    _quote,
    make_card,
    request_of,
    room_line,
)
from hospitality.ai.gateway.api import (
    ERR_AI_INCOMPLETE_ANSWER,
    ERR_AI_PROVIDER_ERROR,
    MockTurn,
    ScriptedLlmProvider,
)
from hospitality.ai.prompts import load_prompt
from hospitality.ai.sales import draft as sales_draft
from hospitality.ai.sales.draft import DraftRequest, Language, Length, Letter
from hospitality.ai.sales.tests.conftest import SALES_MODEL
from hospitality.modules.sales import api as sales_api
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

GROUP = next(case for case in CASES if case.key == "group")


def _build(card: sales_api.DraftCard, **choice: Any) -> DraftRequest:
    values: dict[str, Any] = {
        "letter": Letter.REPLY,
        "language": Language.RU,
        "length": Length.NORMAL,
        "hotel": HOTEL,
        "private": (SENDER,),
    }
    return sales_draft.build_request(card, **{**values, **choice})


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.key)
@pytest.mark.parametrize("language", list(Language))
def test_no_names_no_client_words_no_sums_in_the_request(case: Any, language: Language) -> None:
    """Главный запрет ADR-030: в запросе нет ни полей с именами, ни слов запроса, ни цен."""
    draft = request_of(case, language)
    sent = json.dumps(draft.request.model_dump(mode="json"), ensure_ascii=False)

    for secret in (CLIENT, "Ромашка", CONTACT, "Образцов", "client.test", HOTEL, SENDER):
        assert secret not in sent
    assert case.card.inquiry.summary not in sent and "просят цену" not in sent
    for sum_text in ("25000", "25 000", "1500000", "1 500 000", "300000", "₸"):
        assert sum_text not in sent
    # Номер запроса и ключи базы — тоже карточка отеля, а не факт для письма.
    assert "П-12" not in sent and str(case.card.inquiry.id) not in sent


def test_request_is_the_card_and_the_prompt() -> None:
    draft = _build(GROUP.card)

    assert draft.request.system == load_prompt("sales_draft_v1")
    assert (draft.request.purpose, draft.request.tools) == ("sales", [])
    [message] = draft.request.messages
    assert message.content == f"<card>\n{draft.seen}\n</card>"
    assert "Строка расчёта 1: Стандарт двухместный; номеров 20;" in draft.seen
    assert "Условия оплаты: Предоплата 30% за 10 дней" in draft.seen
    assert draft.fills["цена 1"] == "25\u00a0000\u00a0₸"
    assert draft.fills["итог"] == "1\u00a0500\u00a0000\u00a0₸"


def test_words_with_a_name_become_a_place_and_come_back_in_the_letter() -> None:
    """Условия, где названа компания или человек, модель не видит — их подставит программа."""
    terms = "Оплачивает Ромашка Трэвел, согласовано с Образцовым"
    card = make_card(
        quote=_quote([room_line(room_type="Люкс для Образцова")], payment_terms=terms),
        price=OPEN,
    )
    draft = _build(card)

    assert "Условия оплаты: {условия оплаты}" in draft.seen
    assert "Строка расчёта 1: {номер 1};" in draft.seen
    letter = sales_draft.finish(
        draft, "Номер: {номер 1}. {Условия оплаты}.", language=Language.RU, sender=SENDER
    )
    assert letter.text.startswith(f"Номер: Люкс для Образцова. {terms}.")
    assert letter.unfilled == ()


def test_letter_gets_names_sums_and_signature() -> None:
    draft = _build(GROUP.card)
    answer = "Здравствуйте, { контакт }!\n\n\n\nИтого для {клиент}: {итог}."

    letter = sales_draft.finish(draft, answer, language=Language.RU, sender=SENDER)

    assert letter.text == (
        f"Здравствуйте, {CONTACT}!\n\nИтого для {CLIENT}: 1\u00a0500\u00a0000\u00a0₸.\n\n"
        f"С уважением,\n{SENDER}\n{HOTEL}"
    )
    assert (letter.doubtful, letter.unfilled) == ((), ())


def test_english_letter_has_english_sums_and_closing() -> None:
    draft = _build(GROUP.card, language=Language.EN)
    letter = sales_draft.finish(draft, "Total: {итог}.", language=Language.EN, sender=SENDER)
    assert letter.text.startswith("Total: 1,500,000\u00a0KZT.\n\nKind regards,")


def test_own_sum_and_invented_place_are_marked() -> None:
    draft = _build(GROUP.card)
    answer = "Цена {цена 9}, а для вас 20 000 ₸ и скидка 15 %. Телефон {телефон}, {телефон}."

    letter = sales_draft.finish(draft, answer, language=Language.RU, sender=SENDER)

    assert letter.doubtful == ("15 %", "20 000 ₸")
    assert letter.unfilled == ("{цена 9}", "{телефон}")


@pytest.mark.parametrize(
    "price",
    [price for price in sales_api.DraftPrice if price is not sales_api.DraftPrice.OPEN],
)
def test_sums_and_terms_wait_until_the_offer_may_be_sent(price: sales_api.DraftPrice) -> None:
    """Цена, которую ещё не утвердили, не попадает в письмо ни моделью, ни подстановкой."""
    draft = _build(GROUP.card.model_copy(update={"price": price}))

    assert "цен и сумм в письме нет" in draft.seen
    assert "Итого" not in draft.seen and "Условия" not in draft.seen
    assert "действует до" not in draft.seen
    assert not any(key.startswith(("цена", "сумма", "итог", "скидка")) for key in draft.fills)
    # Причина — внутреннее дело отдела: клиенту её не пишут, и модель её не знает.
    assert "утвержд" not in draft.seen and "PMS" not in draft.seen


def test_agreement_terms_go_without_its_number_and_rates() -> None:
    agreement = sales_api.AgreementRead(
        id=uuid.uuid4(),
        client_id=uuid.uuid4(),
        number="77-секрет",
        valid_from=date(2027, 1, 1),
        valid_to=date(2027, 12, 31),
        rates=[sales_api.AgreementRate(room_type="Стандарт", rate=Decimal(21000))],
        included="завтрак",
        payment_terms="по счёту за 5 дней",
    )
    seen = _build(make_card().model_copy(update={"agreement": agreement})).seen

    assert "Действует договор с клиентом: с 01.01.2027 по 31.12.2027" in seen
    assert "По договору включено: завтрак" in seen and "Условия оплаты: по счёту" in seen
    assert "77-секрет" not in seen and "21000" not in seen and "21 000" not in seen


def test_missing_details_follow_the_card() -> None:
    assert sales_draft.missing_details(make_card()) == [
        "даты заезда и выезда",
        "сколько нужно номеров",
        "какие нужны номера: одноместные или двухместные",
        "сколько будет гостей",
    ]
    assert sales_draft.missing_details(GROUP.card) == []
    event = make_card(kind=sales_api.InquiryKind.EVENT, guests_count=80)
    assert sales_draft.missing_details(event) == ["дата мероприятия"]
    assert sales_draft.missing_details(make_card(kind=sales_api.InquiryKind.AGREEMENT)) == []


def test_first_letter_neither_asks_nor_promises_a_calculation() -> None:
    seen = _build(make_card(), letter=Letter.FIRST).seen
    assert "Чего не хватает" not in seen and "расчёт ещё готовится" not in seen


def test_suggested_letter_and_language() -> None:
    linkedin = make_card(source=sales_api.InquirySource.LINKEDIN)
    waiting = make_card(status=sales_api.InquiryStatus.WAITING_CLIENT)
    sent = make_card(quote=_quote([room_line()], status=sales_api.QuoteStatus.SENT), price=OPEN)
    assert [sales_draft.suggest_letter(c) for c in (make_card(), linkedin, waiting, sent)] == [
        Letter.REPLY,
        Letter.FIRST,
        Letter.REMINDER,
        Letter.REMINDER,
    ]
    languages = [
        sales_draft.suggest_language(make_card().model_copy(update={"contact_language": code}))
        for code in (None, "kk", "en", "de")
    ]
    assert languages == [Language.RU, Language.KK, Language.EN, Language.RU]


@pytest.mark.usefixtures("sales_model")
async def test_draft_is_one_gateway_call(hotel: uuid.UUID) -> None:
    provider = ScriptedLlmProvider(
        [MockTurn(text="\nЗдравствуйте, {контакт}!\n")], model=SALES_MODEL
    )
    with tenant_context(hotel):
        letter = await sales_draft.write_draft(
            _build(GROUP.card), language=Language.RU, sender=SENDER, provider=provider
        )
    assert letter.text.startswith(f"Здравствуйте, {CONTACT}!")
    assert len(provider.calls) == 1


@pytest.mark.parametrize(
    ("turns", "code"),
    [
        ([MockTurn(text="Здрав", stop_reason="max_tokens")] * 2, ERR_AI_INCOMPLETE_ANSWER),
        ([MockTurn(text=" \n ")], ERR_AI_PROVIDER_ERROR),
    ],
    ids=["truncated", "empty"],
)
@pytest.mark.usefixtures("sales_model")
async def test_unusable_answer_is_not_a_draft(
    hotel: uuid.UUID, turns: list[MockTurn], code: str
) -> None:
    provider = ScriptedLlmProvider(list(turns), model=SALES_MODEL)
    with tenant_context(hotel), pytest.raises(AppError) as error:
        await sales_draft.write_draft(
            _build(GROUP.card), language=Language.RU, sender=SENDER, provider=provider
        )
    assert error.value.code == code
