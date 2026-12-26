"""Черновик письма клиенту по карточке запроса «Продаж» (spec 0098 §7, ADR-030, п. 6; #1517).

Один вызов `complete_whole(purpose="sales")` с промптом `sales_draft_v1`. Модели уходят поля
карточки: вид запроса, даты, строки расчёта, условия и «чего не хватает», — без имён, названий и
контактов; слова запроса не уходят вовсе. Вместо имён и сумм модель пишет места в фигурных
скобках ({контакт}, {клиент}, {итог}), а подставляет их программа — здесь, после ответа. Текст
условий или строки, где нашлось имя, название или контакт (`privacy.py`), тоже становится
местом. Сумм модель не видит; написала свою — пометка «Проверьте суммы» (`sums.py`).

«Ответ на письмо клиента» (spec 0100 §10, #1530): к карточке — последнее письмо клиента, только
обезличенное (`letter.py`); метку [ИМЯ_1] программа меняет на значение тем же проходом.

Ответ — предложение менеджеру: правит и отправляет он (P-9), инструмента «отправить» у модели
нет. «Короче» и «Подробнее» — новый черновик по той же карточке, а не правка прежнего: текст с
подставленными именами модели не возвращается. Запрос один на кабинет и на evals
(`ai/evals/sales_draft.py`). Ошибки шлюза уходят вызывающему, пустой ответ — ERR-AI-003.
"""

from __future__ import annotations

import enum
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Final

from hospitality.ai.gateway import api as gateway
from hospitality.ai.prompts import load_prompt
from hospitality.ai.sales.letter import SafeLetter
from hospitality.ai.sales.privacy import is_private
from hospitality.ai.sales.sums import doubtful_sums
from hospitality.modules.sales import api as sales_api
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

PROMPT_NAME: Final = "sales_draft_v1"
# Добавка к промпту, когда в запросе есть письмо клиента.
LETTER_PROMPT_NAME: Final = "sales_draft_letter_v1"
# Письмо — до ≈ 500 токенов, остальное — мышление Sonnet 5 из того же лимита (#1256); обрыв —
# один повтор вдвое и без мышления (`complete_whole`).
MAX_TOKENS: Final = 1500

Kind = sales_api.InquiryKind
Price = sales_api.DraftPrice


class Letter(enum.StrEnum):
    """Что писать: ответ на запрос, ответ на последнее письмо клиента (модель видит его текст
    обезличенным), напоминание о предложении, первое письмо от отеля."""

    REPLY = "reply"
    CLIENT_LETTER = "client_letter"
    REMINDER = "reminder"
    FIRST = "first"


class Language(enum.StrEnum):
    RU = "ru"
    KK = "kk"
    EN = "en"


class Length(enum.StrEnum):
    NORMAL = "normal"
    SHORTER = "shorter"
    LONGER = "longer"


_LETTERS: Final = {
    Letter.REPLY: "ответ на запрос клиента",
    Letter.CLIENT_LETTER: "ответ на письмо клиента, оно в блоке <letter>",
    Letter.REMINDER: "напоминание о предложении, на которое клиент не ответил",
    Letter.FIRST: "первое письмо: отель пишет первым, клиент ещё ничего не спрашивал",
}
_LANGUAGES: Final = {Language.RU: "русский", Language.KK: "казахский", Language.EN: "английский"}
_LENGTHS: Final = {
    Length.NORMAL: "обычная",
    Length.SHORTER: "короче обычной",
    Length.LONGER: "подробнее обычной",
}
_KINDS: Final = {
    Kind.GROUP: "проживание группы",
    Kind.BOOKING: "бронь номеров",
    Kind.AGREEMENT: "условия проживания на период",
    Kind.EVENT: "мероприятие в зале отеля",
}
_EVENT_LINES: Final = {
    sales_api.EventLineKind.RENT: "аренда",
    sales_api.EventLineKind.PER_GUEST: "на каждого гостя",
    sales_api.EventLineKind.ITEM: "позиция сметы",
    sales_api.EventLineKind.SERVICE_CHARGE: "сервисный сбор, процент от суммы строк",
}
# Сумм в письме не будет: менеджеру причину называет кабинет, клиенту её не пишут.
_NO_SUMS: Final = "расчёт ещё готовится, цен и сумм в письме нет"
_NO_SUMS_EXPIRED: Final = (
    "срок прежнего предложения прошёл, расчёт нужно обновить, цен и сумм в письме нет"
)
# Первое письмо: расчёт никто не просил, и обещать его нечего.
_FIRST_NO_SUMS: Final = "цен и сумм в письме нет, расчёт не обещай"
_REGARDS: Final = {
    Language.RU: "С уважением,",
    Language.KK: "Құрметпен,",
    Language.EN: "Kind regards,",
}
# Место карточки — {контакт}; метка письма — [ИМЯ_1], вторая группа. Выдуманную метку
# ([NAME_2]) ловит она же: подставить нечего — «Впишите сами».
_PLACE: Final = re.compile(r"\{\s*([^{}\n]{1,40}?)\s*\}|(\[\w{2,12}_\d{1,4}\])")
_BLANK_LINES: Final = re.compile(r"\n{3,}")


@dataclass(frozen=True)
class DraftRequest:
    """Запрос к модели и то, что программа подставит в ответ."""

    request: gateway.LlmRequest
    # Строки карточки — с ними сверяются проценты ответа.
    card: str
    fills: dict[str, str]
    letter: SafeLetter | None = None

    @property
    def seen(self) -> str:
        """Содержимое сообщения — «Что видела модель» на экране."""
        if self.letter is None:
            return self.card
        return f"{self.card}\n\nПисьмо клиента:\n{self.letter.text}"


@dataclass(frozen=True)
class Draft:
    text: str
    # Суммы, которых нет в расчёте, — «Проверьте суммы».
    doubtful: tuple[str, ...]
    # Места, которые модель придумала сама: программе подставить нечего.
    unfilled: tuple[str, ...]
    seen: str


def suggest_letter(card: sales_api.DraftCard) -> Letter:
    """Что писать по умолчанию: предложение у клиента — напомнить; запрос отдел нашёл сам
    (LinkedIn, новости) и ещё не писал — первое письмо; иначе — ответ."""
    sent = card.quote is not None and card.quote.status is sales_api.QuoteStatus.SENT
    if sent or card.inquiry.status is sales_api.InquiryStatus.WAITING_CLIENT:
        return Letter.REMINDER
    outbound = card.inquiry.source in sales_api.OUTBOUND_SOURCES
    if outbound and card.inquiry.first_reply_at is None:
        return Letter.FIRST
    return Letter.REPLY


def suggest_language(card: sales_api.DraftCard) -> Language:
    """Язык контактного лица; не назван или другой — русский."""
    try:
        return Language(card.contact_language or "")
    except ValueError:
        return Language.RU


def missing_details(card: sales_api.DraftCard) -> list[str]:
    """«Чего не хватает»: о чём спросить клиента — по пустым полям карточки."""
    read = card.inquiry
    if read.kind is Kind.AGREEMENT:
        return []
    lines = card.quote.lines if card.quote is not None else []
    rooms = [line for line in lines if line.kind is sales_api.QuoteLineKind.ROOM]
    missing = []
    if read.check_in is None and not rooms:
        missing.append("дата мероприятия" if read.kind is Kind.EVENT else "даты заезда и выезда")
    if read.kind is not Kind.EVENT and not rooms:
        if read.rooms_count is None:
            missing.append("сколько нужно номеров")
        missing.append("какие нужны номера: одноместные или двухместные")
    if read.guests_count is None:
        missing.append("сколько будет гостей")
    return missing


def build_request(  # noqa: PLR0913 — карточка и четыре выбора менеджера
    card: sales_api.DraftCard,
    *,
    letter: Letter,
    language: Language,
    length: Length,
    hotel: str,
    private: Iterable[str] = (),
    client_letter: SafeLetter | None = None,
) -> DraftRequest:
    """Запрос черновика — один на кабинет и на evals. `private` — имена, которых нет в
    карточке: сотрудники отеля. `client_letter` — обезличенное письмо, ровно у
    `Letter.CLIENT_LETTER`."""
    if (letter is Letter.CLIENT_LETTER) is not (client_letter is not None):
        raise ValueError("client letter goes with Letter.CLIENT_LETTER only")
    facts = _Facts(language, (hotel, *card.private, *private))
    facts.place("отель", hotel)
    facts.add("Письмо", _LETTERS[letter])
    facts.add("Язык письма", _LANGUAGES[language])
    facts.add("Длина", _LENGTHS[length])
    facts.add("Отель", "{отель}")
    if card.contact_name:
        facts.add("Обращение", facts.place("контакт", card.contact_name))
    else:
        facts.add("Обращение", "имя не известно, поздоровайся без имени")
    if card.client_name:
        facts.add("Клиент", facts.place("клиент", card.client_name))
    read = card.inquiry
    facts.add("Вид запроса", _KINDS[read.kind])
    if read.check_in is not None and read.check_out is not None:
        facts.add("Даты", _dates(read.check_in, read.check_out, nights=read.kind is not Kind.EVENT))
    if read.rooms_count:
        facts.add("Номеров", str(read.rooms_count))
    if read.guests_count:
        facts.add("Гостей", str(read.guests_count))
    if letter is Letter.FIRST and card.quote is None:
        facts.add("Цены", _FIRST_NO_SUMS)
    else:
        _add_offer(facts, card)
    if letter is not Letter.FIRST and (missing := missing_details(card)):
        facts.add("Чего не хватает, спроси", "; ".join(missing))
    text = facts.text()
    system, content = load_prompt(PROMPT_NAME), f"<card>\n{text}\n</card>"
    if client_letter is not None:
        system = f"{system.rstrip()}\n\n{load_prompt(LETTER_PROMPT_NAME)}"
        content = f"{content}\n\n<letter>\n{client_letter.text}\n</letter>"
    return DraftRequest(
        request=gateway.LlmRequest(
            system=system,
            messages=[gateway.LlmMessage(role="user", content=content)],
            max_tokens=MAX_TOKENS,
            purpose="sales",
        ),
        card=text,
        fills=facts.fills,
        letter=client_letter,
    )


async def write_draft(
    draft: DraftRequest,
    *,
    language: Language,
    sender: str,
    provider: gateway.LlmProvider | None = None,
) -> Draft:
    """Черновик с подставленными именами, суммами и подписью. Внутри `tenant_context`
    (бюджет отеля, P-4). `sender` — кто пишет: его имя модель не видит."""
    response = await gateway.complete_whole(draft.request, provider=provider)
    answer = response.text.strip()
    if not answer:
        logger.warning("sales_draft_empty_answer")
        raise AppError(
            code=gateway.ERR_AI_PROVIDER_ERROR,
            message="Model returned an empty answer",
            status_code=502,
        )
    result = finish(draft, answer, language=language, sender=sender)
    # Без текстов (§9 спеки): только размеры и счётчики пометок.
    logger.info(
        "sales_draft_done",
        chars_in=len(draft.seen),
        chars_out=len(result.text),
        doubtful=len(result.doubtful),
        unfilled=len(result.unfilled),
    )
    return result


def finish(draft: DraftRequest, answer: str, *, language: Language, sender: str) -> Draft:
    """Ответ модели → письмо: пометки, подстановка мест и подпись."""
    unfilled: list[str] = []

    def fill(match: re.Match[str]) -> str:
        """Один проход: место или метка внутри подставленного значения не раскрывается."""
        if match.group(1) is None:
            value = draft.letter.value_of(match.group(0)) if draft.letter else None
        else:
            value = draft.fills.get(" ".join(match.group(1).casefold().split()))
        if value is None:
            unfilled.append(match.group(0))
            return match.group(0)
        return value

    text = _BLANK_LINES.sub("\n\n", _PLACE.sub(fill, answer)).strip()
    signature = "\n".join((_REGARDS[language], sender, draft.fills["отель"]))
    return Draft(
        text=f"{text}\n\n{signature}",
        # Процент из письма клиента («просим скидку 20 %») — не условие отеля: он под вопросом.
        doubtful=doubtful_sums(answer, draft.card),
        unfilled=tuple(dict.fromkeys(unfilled)),
        seen=draft.seen,
    )


class _Facts:
    """Строки карточки для модели и места, которые программа подставит сама."""

    def __init__(self, language: Language, private: tuple[str, ...]) -> None:
        self.language = language
        self.fills: dict[str, str] = {}
        self._private = private
        self._lines: list[str] = []

    def add(self, label: str, value: str) -> None:
        self._lines.append(f"{label}: {value}")

    def place(self, name: str, value: str) -> str:
        self.fills[name] = value
        return f"{{{name}}}"

    def money(self, name: str, value: Decimal) -> str:
        return self.place(name, _money(value, self.language))

    def words(self, name: str, value: str, *, proper_names: bool = True) -> str:
        """Слова менеджера: как есть, а с именем, названием или контактом — местом."""
        text = " ".join(value.split())
        if "{" in text or "<" in text or is_private(text, self._private, proper_names=proper_names):
            return self.place(name, value)
        return text

    def text(self) -> str:
        return "\n".join(self._lines)


def _add_offer(facts: _Facts, card: sales_api.DraftCard) -> None:
    """Расчёт и условия. Версию, которую клиенту ещё нельзя отправить, модель видит без цен,
    срока и условий: они в ней не утверждены."""
    quote = card.quote
    is_open = card.price is Price.OPEN
    if quote is not None:
        for line in quote.lines:
            facts.add(f"Строка расчёта {line.position}", _line(facts, line, with_sums=is_open))
    if quote is not None and is_open:
        facts.add("Итого", facts.money("итог", quote.total))
        facts.add("Налог", "цены с НДС" if quote.prices_include_vat else "цены без НДС")
        if card.offer_sent_on is not None:
            facts.add("Предложение отправлено", _day(card.offer_sent_on))
        if quote.status is not sales_api.QuoteStatus.ACCEPTED:
            facts.add("Предложение действует до", _day(quote.valid_until))
    else:
        facts.add("Цены", _NO_SUMS_EXPIRED if card.price is Price.EXPIRED else _NO_SUMS)
    offer = quote if is_open else None
    agreement = card.agreement
    if agreement is not None:
        period = f"с {_day(agreement.valid_from)} по {_day(agreement.valid_to)}"
        facts.add("Действует договор с клиентом", period)
        if agreement.included:
            facts.add("По договору включено", facts.words("включено", agreement.included))
    payment = (offer and offer.payment_terms) or (agreement and agreement.payment_terms)
    if payment:
        facts.add("Условия оплаты", facts.words("условия оплаты", payment))
    cancellation = (offer and offer.cancellation_terms) or (
        agreement and agreement.cancellation_terms
    )
    if cancellation:
        facts.add("Условия отмены", facts.words("условия отмены", cancellation))


def _line(facts: _Facts, line: sales_api.QuoteLineRead, *, with_sums: bool) -> str:
    n = line.position
    if line.kind is sales_api.QuoteLineKind.ROOM:
        assert line.room_type is not None and line.check_in is not None
        assert line.check_out is not None
        parts = [
            facts.words(f"номер {n}", line.room_type, proper_names=False),
            f"номеров {line.rooms}",
            _dates(line.check_in, line.check_out),
        ]
        if line.comp_rooms:
            parts.append(f"из них бесплатно {line.comp_rooms}")
        if line.included:
            parts.append(f"включено: {facts.words(f'включено {n}', line.included)}")
        price_label = "цена за ночь"
    else:
        assert line.event_kind is not None and line.quantity is not None
        parts = [facts.words(f"строка {n}", line.title or ""), _EVENT_LINES[line.event_kind]]
        if line.event_kind is not sales_api.EventLineKind.SERVICE_CHARGE:
            parts.append(f"количество {line.quantity.normalize():f}")
        price_label = "цена"
    if with_sums and line.price is not None and line.amount is not None:
        if line.event_kind is sales_api.EventLineKind.SERVICE_CHARGE:
            price = facts.place(f"цена {n}", f"{line.price.normalize():f} %")
        else:
            price = facts.money(f"цена {n}", line.price)
        parts.append(f"{price_label} {price}")
        if line.discount:
            parts.append(f"скидка {facts.money(f'скидка {n}', line.discount)}")
        parts.append(f"сумма {facts.money(f'сумма {n}', line.amount)}")
    return "; ".join(parts)


def _day(value: date) -> str:
    return value.strftime("%d.%m.%Y")


def _dates(check_in: date, check_out: date, *, nights: bool = True) -> str:
    period = f"с {_day(check_in)} по {_day(check_out)}"
    return f"{period}, ночей {(check_out - check_in).days}" if nights else period


def _money(value: Decimal, language: Language) -> str:
    """«1 250 000 ₸», по-английски — «1,250,000 KZT»; тиыны — только когда они есть."""
    text = f"{value:,.0f}" if value == value.to_integral_value() else f"{value:,.2f}"
    if language is Language.EN:
        return f"{text}\u00a0KZT"
    return text.replace(",", "\u00a0").replace(".", ",") + "\u00a0₸"
