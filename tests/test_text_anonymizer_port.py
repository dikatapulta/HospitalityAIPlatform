"""Контрактные тесты порта обезличивания текста (R-7, ADR-007, spec 0100 §10, §12).

Канон — `tests/test_file_storage_port.py`: один набор на ВСЕ адаптеры порта. У адаптера
в `ADAPTERS` — сам адаптер и способ его «положить». Новый адаптер — строкой в `ADAPTERS`.
Имена, адреса и номера выдуманы. Чего Fake не умеет — в конце файла: это не контракт.
"""

from __future__ import annotations

import logging
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass

import pytest

from hospitality.integrations.text_anonymizer import (
    FakeTextAnonymizerAdapter,
    build_text_anonymizer,
)
from hospitality.shared.config import Settings
from hospitality.shared.ports import text_anonymizer as port_module
from hospitality.shared.ports.mailbox import MAX_TEXT_LENGTH
from hospitality.shared.ports.text_anonymizer import (
    MAX_ANONYMIZE_CHARS,
    Anonymized,
    KnownValues,
    PlaceholderKind,
    Replacement,
    TextAnonymizerNotConfiguredError,
    TextAnonymizerPort,
    TextAnonymizerUnavailableError,
    get_text_anonymizer,
    set_text_anonymizer,
    text_anonymizer_or_none,
)

NOTHING = KnownValues()
CARD = KnownValues(
    people=("Петрова Анна Сергеевна", "Ким Олег"),
    organizations=("ТОО «Ромашка Трэвел»",),
    emails=("anna@romashka.example",),
    phones=("+7 701 123 45 67",),
)
LETTER = """Добрый день!

ТОО «Ромашка Трэвел» просит 15 номеров с 12.01.2027 по 15.01.2027, 28 гостей,
бюджет 1 250 000 тенге. Завтрак нужен с 7:00.

С уважением, Петрова Анна Сергеевна
anna@romashka.example, +7 701 123 45 67
"""


@dataclass(frozen=True)
class Harness:
    port: TextAnonymizerPort
    set_available: Callable[[bool], None]


def _fake() -> Harness:
    adapter = FakeTextAnonymizerAdapter()

    def set_available(available: bool) -> None:
        adapter.unavailable = not available

    return Harness(adapter, set_available)


ADAPTERS = {"fake": _fake}


@pytest.fixture(params=sorted(ADAPTERS))
def anonymizer(request: pytest.FixtureRequest) -> Harness:
    return ADAPTERS[request.param]()


def _originals(result: Anonymized, kind: PlaceholderKind) -> list[str]:
    return [item.original for item in result.replacements if item.kind is kind]


async def test_card_values_become_placeholders_and_come_back(anonymizer: Harness) -> None:
    result = await anonymizer.port.anonymize(LETTER, CARD)
    for secret in ("Петрова", "Анна", "Ромашка", "romashka", "701", "45 67"):
        assert secret not in result.text
    for kind in ("ИМЯ", "КОМПАНИЯ", "ПОЧТА", "ТЕЛЕФОН"):
        assert result.text.count(f"[{kind}_1]") == 1
    assert result.restore(result.text) == LETTER


async def test_facts_the_model_needs_stay(anonymizer: Harness) -> None:
    result = await anonymizer.port.anonymize(LETTER, CARD)
    for fact in ("15 номеров", "12.01.2027 по 15.01.2027", "28 гостей", "1 250 000 тенге", "7:00"):
        assert fact in result.text


@pytest.mark.parametrize(
    "text",
    [
        "Заезд 7.01.2027, выезд 10.01.2027, нужны 8 номеров",
        "Период 2027-01-15 — 2027-01-18, 30 человек",
        "Сумма 7 500 000 тенге, предоплата 30 %, счёт до 25-12-26",
        "Ждём ответа до 18:00, группа 120 человек, зал на 200 мест",
        "Бюджет 7 500 000 - 8 500 000 тенге",
        "Бюджет 7 500 000–8 500 000 ₸ или 7 700 000",
        "Предоплаты 120 000 150 000, по счёту 120000-150000",
        "7 500 000\n8 500 000\n7 100 000",
        "Комнаты 701 702 703 704, на этаже 8\n120\n30\n45\n12\n10",
        "",
    ],
)
async def test_text_without_personal_data_is_unchanged(anonymizer: Harness, text: str) -> None:
    result = await anonymizer.port.anonymize(text, CARD)
    assert (result.text, result.replacements) == (text, ())


@pytest.mark.parametrize(
    ("value", "kind"),
    [
        ("ivan.petrov+group@mail.example.kz", PlaceholderKind.EMAIL),
        ("INFO@EXAMPLE.KZ", PlaceholderKind.EMAIL),
        ("инфо@почта.қаз", PlaceholderKind.EMAIL),
        ("+77011234567", PlaceholderKind.PHONE),
        ("+7 (701) 123-45-67", PlaceholderKind.PHONE),
        ("8 701 123 45 67", PlaceholderKind.PHONE),
        ("87011234567", PlaceholderKind.PHONE),
        ("701 123 45 67", PlaceholderKind.PHONE),
        ("8 (7172) 12-34-56", PlaceholderKind.PHONE),
        ("+998 90 123 45 67", PlaceholderKind.PHONE),
        ("+44 20 7946 0958", PlaceholderKind.PHONE),
        ("250-12-34", PlaceholderKind.PHONE),
        # Почтовая программа перенесла строку посреди номера.
        ("8 701 123\n45 67", PlaceholderKind.PHONE),
        ("+7 701 123-\r\n> 45-67", PlaceholderKind.PHONE),
        ("+44 20 7946\n0958", PlaceholderKind.PHONE),
        ("150140012345", PlaceholderKind.BIN_IIN),
        ("150140 012345", PlaceholderKind.BIN_IIN),
        ("750 140 012 345", PlaceholderKind.BIN_IIN),
    ],
)
async def test_contacts_and_numbers_are_found_without_the_card(
    anonymizer: Harness, value: str, kind: PlaceholderKind
) -> None:
    text = f"Пишите: {value}, ждём 2 номера.\n12.01.2027 заезд"
    result = await anonymizer.port.anonymize(text, NOTHING)
    assert result.text == f"Пишите: [{kind.value}_1], ждём 2 номера.\n12.01.2027 заезд"
    assert _originals(result, kind) == [value]


@pytest.mark.parametrize(
    "phone", ["+7 701 123 45 67", "8 701 123-45-67", "7011234567", "+998 90 123 45 67"]
)
@pytest.mark.parametrize("tail", [" – 15 номеров", " - 15 номеров", "\n15 номеров", ", 15 номеров"])
async def test_number_next_to_a_phone_stays(anonymizer: Harness, phone: str, tail: str) -> None:
    """Модель отвечает по числу номеров и бюджету: телефон соседнее число не забирает."""
    result = await anonymizer.port.anonymize(f"Мой номер {phone}{tail}", NOTHING)
    assert result.text == f"Мой номер [ТЕЛЕФОН_1]{tail}"


@pytest.mark.parametrize(
    ("written", "known"),
    [
        ("ПЕТРОВА АННА СЕРГЕЕВНА", CARD),
        ("петрова анна сергеевна", CARD),
        ("Петрова\u00a0Анна  Сергеевна", CARD),
        (unicodedata.normalize("NFD", "Королёв Андрей"), KnownValues(people=("Королёв Андрей",))),
        ("Королев Андрей", KnownValues(people=("Королёв Андрей",))),
        ("Әлия Қасымова", KnownValues(people=("Әлия Қасымова",))),
        ("ромашка трэвел", CARD),
        ("РОМАШКА ТРЭВЕЛ", CARD),
        ("Anna@Romashka.Example", CARD),
        ("87011234567", CARD),
        ("8 (701) 123-45-67", CARD),
        ("250 12 34", KnownValues(phones=("250-12-34",))),
    ],
)
async def test_known_value_is_found_however_it_is_written(
    anonymizer: Harness, written: str, known: KnownValues
) -> None:
    result = await anonymizer.port.anonymize(f"Это {written}.", known)
    assert len(result.replacements) == 1
    assert result.text == f"Это {result.replacements[0].placeholder}."
    assert result.restore(result.text) == unicodedata.normalize("NFC", f"Это {written}.")


async def test_same_value_has_one_placeholder_and_different_values_differ(
    anonymizer: Harness,
) -> None:
    text = "Ким Олег: +7 701 123 45 67. КИМ ОЛЕГ, 87011234567 или 8 702 765 43 21."
    result = await anonymizer.port.anonymize(text, CARD)
    assert result.text == "[ИМЯ_1]: [ТЕЛЕФОН_1]. [ИМЯ_1], [ТЕЛЕФОН_1] или [ТЕЛЕФОН_2]."
    # Записано по-разному — возвращается так, как написано впервые.
    assert result.restore("[ИМЯ_1] [ТЕЛЕФОН_1]") == "Ким Олег +7 701 123 45 67"


async def test_calls_are_independent(anonymizer: Harness) -> None:
    first = await anonymizer.port.anonymize("a@example.kz и b@example.kz", NOTHING)
    second = await anonymizer.port.anonymize("c@example.kz", NOTHING)
    assert first.text == "[ПОЧТА_1] и [ПОЧТА_2]"
    assert second.text == "[ПОЧТА_1]"
    assert second.restore("[ПОЧТА_2]") == "[ПОЧТА_2]"
    assert await anonymizer.port.anonymize("a@example.kz и b@example.kz", NOTHING) == first


async def test_placeholder_written_by_the_client_is_not_reused(anonymizer: Harness) -> None:
    text = "В шаблоне стояло [ПОЧТА_1], моя почта a@example.kz"
    result = await anonymizer.port.anonymize(text, NOTHING)
    assert result.text == "В шаблоне стояло [ПОЧТА_1], моя почта [ПОЧТА_2]"
    assert result.restore(result.text) == text


async def test_model_answer_gets_values_back(anonymizer: Harness) -> None:
    result = await anonymizer.port.anonymize(LETTER, CARD)
    answer = "Здравствуйте, [ИМЯ_1]! Для [КОМПАНИЯ_1] держим 15 номеров. Копия — [ИМЯ_7]."
    assert result.restore(answer) == (
        "Здравствуйте, Петрова Анна Сергеевна! Для Ромашка Трэвел держим 15 номеров. "
        "Копия — [ИМЯ_7]."
    )


async def test_blank_card_fields_change_nothing(anonymizer: Harness) -> None:
    blank = KnownValues(
        people=("", " ", "—"), organizations=("", "«»"), emails=("", " "), phones=("", "—")
    )
    result = await anonymizer.port.anonymize(LETTER, blank)
    assert "Петрова Анна Сергеевна" in result.text
    assert {item.kind for item in result.replacements} == {
        PlaceholderKind.EMAIL,
        PlaceholderKind.PHONE,
    }


async def test_whole_letter_fits_and_longer_text_is_rejected(anonymizer: Harness) -> None:
    assert MAX_ANONYMIZE_CHARS >= MAX_TEXT_LENGTH
    tail = " a@example.kz"
    longest = "я" * (MAX_ANONYMIZE_CHARS - len(tail)) + tail
    assert (await anonymizer.port.anonymize(longest, CARD)).text.endswith("я [ПОЧТА_1]")
    with pytest.raises(ValueError):
        await anonymizer.port.anonymize(longest + "я", CARD)


async def test_unavailable_anonymizer_raises_and_returns_no_text(anonymizer: Harness) -> None:
    assert await anonymizer.port.check() is True
    anonymizer.set_available(False)
    assert await anonymizer.port.check() is False
    with pytest.raises(TextAnonymizerUnavailableError) as raised:
        await anonymizer.port.anonymize(LETTER, CARD)
    assert "Петрова" not in str(raised.value)
    anonymizer.set_available(True)
    assert (await anonymizer.port.anonymize(LETTER, CARD)).replacements


async def test_text_and_values_stay_out_of_logs_and_repr(
    anonymizer: Harness, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    with caplog.at_level(logging.DEBUG):
        result = await anonymizer.port.anonymize(LETTER, CARD)
    streams = capsys.readouterr()
    written = caplog.text + streams.out + streams.err + repr(result) + repr(CARD)
    for secret in ("Петрова", "Ромашка", "romashka", "123 45 67", "15 номеров"):
        assert secret not in written


# --- Порт: типы и выбор адаптера --------------------------------------------


@pytest.mark.parametrize(
    ("text", "replacements"),
    [
        ("письмо", (Replacement("[ИМЯ_1]", PlaceholderKind.PERSON, "Анна"),)),
        ("[ИМЯ_1]", (Replacement("[ИМЯ_1]", PlaceholderKind.PHONE, "+77011234567"),)),
        ("[ИМЯ_1]", (Replacement("[ИМЯ_1]", PlaceholderKind.PERSON, ""),)),
        ("[ИМЯ_1]", (Replacement("[ИМЯ_1]", PlaceholderKind.PERSON, "Анна"),) * 2),
    ],
)
def test_inconsistent_result_is_rejected(text: str, replacements: tuple[Replacement, ...]) -> None:
    with pytest.raises(ValueError):
        Anonymized(text, replacements)


def test_restore_does_not_expand_a_placeholder_inside_a_value() -> None:
    result = Anonymized(
        "[ИМЯ_1] [ИМЯ_2]",
        (
            Replacement("[ИМЯ_1]", PlaceholderKind.PERSON, "«[ИМЯ_2]»"),
            Replacement("[ИМЯ_2]", PlaceholderKind.PERSON, "Анна"),
        ),
    )
    assert result.restore("[ИМЯ_1] и [ИМЯ_2]") == "«[ИМЯ_2]» и Анна"


def test_port_without_adapter_is_an_assembly_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(port_module, "_text_anonymizer", None)
    assert text_anonymizer_or_none() is None
    with pytest.raises(TextAnonymizerNotConfiguredError):
        get_text_anonymizer()
    adapter = FakeTextAnonymizerAdapter()
    set_text_anonymizer(adapter)
    assert get_text_anonymizer() is adapter


STAGING = {
    "sentry_environment": "staging",
    "telegram_tenant_slug": "demo-hotel",
    "public_base_url": "https://staging.example.kz",
}


@pytest.mark.parametrize(
    ("contour", "built"),
    [
        ({"sentry_environment": "dev"}, True),
        (STAGING, True),
        ({**STAGING, "sentry_environment": "pilot"}, False),
        # Строку метки контура на копии забыли: её выдают код отеля и адрес (#389, #1053).
        ({**STAGING, "telegram_tenant_slug": "live-hotel"}, False),
        ({**STAGING, "public_base_url": "https://app.example.kz"}, False),
        ({**STAGING, "sentry_environment": "production"}, False),
    ],
)
def test_fake_is_not_connected_where_letters_are_real(contour: dict[str, str], built: bool) -> None:
    """Fake пропускает незнакомые имена: на контуре с живыми письмами режима нет, даже если
    выключатель включили."""
    on = build_text_anonymizer(Settings(enable_sales_draft_from_letter=True, **contour))  # type: ignore[arg-type]
    assert isinstance(on, FakeTextAnonymizerAdapter) is built
    assert built or on is None
    assert build_text_anonymizer(Settings(**contour)) is None  # type: ignore[arg-type]


# --- Свойства Fake сверх контракта ------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Слова имени из карточки — в любом порядке и по одному.
        ("С уважением, Анна Петрова", "С уважением, [ИМЯ_1]"),
        ("Петрова А.С.", "[ИМЯ_1] А.С."),
        # Короткая фамилия — только с заглавной: частица «ли» остаётся.
        ("Есть ли места? Ли", "Есть ли места? [ИМЯ_1]"),
        ("Аннотация к договору", "Аннотация к договору"),
        # Имя внутри адреса почты адрес не рвёт.
        ("анна.петрова@example.kz", "[ПОЧТА_1]"),
        # Форма собственности и кавычки остаются.
        ('ТОО "Ромашка Трэвел"', 'ТОО "[КОМПАНИЯ_1]"'),
    ],
)
async def test_fake_finds_parts_of_a_known_name(text: str, expected: str) -> None:
    known = KnownValues(
        people=("Петрова Анна Сергеевна", "Ли Ирина"), organizations=("ТОО «Ромашка Трэвел»",)
    )
    assert (await FakeTextAnonymizerAdapter().anonymize(text, known)).text == expected


async def test_fake_does_not_find_unknown_and_inflected_names() -> None:
    """Предел Fake, а не контракт: поэтому на живые письма нужен настоящий адаптер (#1530)."""
    text = "Передайте Анне Петровой, что приедет Борис Волков"
    result = await FakeTextAnonymizerAdapter().anonymize(text, CARD)
    assert result.text == text


@pytest.mark.parametrize(
    "unit", ["a", "a.", "7 ", "7\n", "7 500 000 ", "+44 ", "1", "-", "Анна ", "a@", "+7", "(701) "]
)
async def test_fake_reads_the_longest_letter_quickly(unit: str) -> None:
    """Шаблоны не зависают на повторах: запас большой, квадратичный перебор шёл бы минуты."""
    text = (unit * MAX_ANONYMIZE_CHARS)[:MAX_ANONYMIZE_CHARS]
    started = time.perf_counter()
    await FakeTextAnonymizerAdapter().anonymize(text, CARD)
    assert time.perf_counter() - started < 10
