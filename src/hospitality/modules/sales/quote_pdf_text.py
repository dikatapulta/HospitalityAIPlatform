"""Надписи PDF коммерческого предложения на трёх языках (spec 0106 §5): ru, kk, en — по языку
контактного лица, иначе по языку отеля, иначе ru. Тексты — founder-review, запись 17.12
«sales-quotes».
"""

from __future__ import annotations

from typing import Final

from pydantic import BaseModel, ConfigDict


class QuoteLabels(BaseModel):
    model_config = ConfigDict(frozen=True)

    title: str  # {label}, {date}
    client: str
    payer: str
    recipient: str
    contact: str
    number: str
    description: str
    quantity: str
    price: str
    discount: str
    amount: str
    rooms_line: str  # {room_type}, {rooms}, {nights}, {dates}
    comp_rooms: str  # {comp}
    included: str  # {included}
    total: str
    vat_included: str
    vat_excluded: str
    payment_terms: str
    cancellation_terms: str
    valid_until: str  # {date}
    manager: str
    phone: str
    email: str
    draft: str


LABELS: Final[dict[str, QuoteLabels]] = {
    "ru": QuoteLabels(
        title="Коммерческое предложение {label} от {date}",
        client="Клиент",
        payer="Плательщик",
        recipient="Получатель услуг",
        contact="Контактное лицо",
        number="№",
        description="Наименование",
        quantity="Кол-во",
        price="Цена",
        discount="Скидка",
        amount="Сумма",
        rooms_line="{room_type}: {rooms} ном. × {nights} ноч., {dates}",
        comp_rooms="в том числе бесплатных номеров: {comp}",
        included="Включено: {included}",
        total="Итого",
        vat_included="Цены указаны с НДС",
        vat_excluded="Цены указаны без НДС",
        payment_terms="Условия оплаты",
        cancellation_terms="Условия отмены",
        valid_until="Предложение действует до {date}",
        manager="Менеджер",
        phone="Телефон",
        email="Почта",
        draft="Черновик — не отправлять клиенту",
    ),
    "kk": QuoteLabels(
        title="Коммерциялық ұсыныс {label}, {date}",
        client="Клиент",
        payer="Төлеуші",
        recipient="Қызмет алушы",
        contact="Байланыс тұлғасы",
        number="№",
        description="Атауы",
        quantity="Саны",
        price="Бағасы",
        discount="Жеңілдік",
        amount="Сомасы",
        rooms_line="{room_type}: {rooms} нөмір × {nights} түн, {dates}",
        comp_rooms="оның ішінде тегін нөмірлер: {comp}",
        included="Бағаға кіреді: {included}",
        total="Барлығы",
        vat_included="Бағалар ҚҚС-ты қоса алғанда көрсетілген",
        vat_excluded="Бағалар ҚҚС-сыз көрсетілген",
        payment_terms="Төлем шарттары",
        cancellation_terms="Бас тарту шарттары",
        valid_until="Ұсыныс {date} дейін жарамды",
        manager="Менеджер",
        phone="Телефон",
        email="Пошта",
        draft="Жоба — клиентке жібермеңіз",
    ),
    "en": QuoteLabels(
        title="Commercial proposal {label} of {date}",
        client="Client",
        payer="Payer",
        recipient="Service recipient",
        contact="Contact person",
        number="No.",
        description="Description",
        quantity="Qty",
        price="Price",
        discount="Discount",
        amount="Amount",
        rooms_line="{room_type}: {rooms} rooms × {nights} nights, {dates}",
        comp_rooms="including complimentary rooms: {comp}",
        included="Included: {included}",
        total="Total",
        vat_included="Prices include VAT",
        vat_excluded="Prices exclude VAT",
        payment_terms="Payment terms",
        cancellation_terms="Cancellation terms",
        valid_until="This proposal is valid until {date}",
        manager="Manager",
        phone="Phone",
        email="Email",
        draft="Draft — do not send to the client",
    ),
}


def labels_for(*languages: str | None) -> tuple[str, QuoteLabels]:
    """Первый из языков, на котором есть надписи; иначе ru."""
    for language in languages:
        if language is not None and language in LABELS:
            return language, LABELS[language]
    return "ru", LABELS["ru"]
