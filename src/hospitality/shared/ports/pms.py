"""Порт PMS: снимок проживаний и свободные номера отеля из его PMS (spec 0058 §2.1, spec 0059 §2.2).

Канон порта — `shared/ports/file_storage.py`: `typing.Protocol` здесь, адаптеры —
`integrations/pms/` (Fake обязателен, ADR-007), общий контрактный набор тестов
(`tests/test_pms_port.py`), адаптер в порт кладёт только composition root (`set_pms`).

Порт отдаёт последний принятый снимок тенанта — кто в какой комнате, по какой
брони и до какого дня — и ничего не знает о Stay, кодах и сверке: это работа
`modules/guests` (spec 0058 §2.2). Имён гостей в снимке нет (ADR-004, состав
выгрузки — решение основателя 06.08).

Второй файл того же отеля — свободные номера по ночам (`PmsAvailability`,
spec 0059): ни броней, ни комнат, ни гостей, только число на ночь. Его читает
`modules/guests`, чтобы бот знал, есть ли в отеле места на продление.

Третий файл — заезды (`PmsArrivals`, spec 0101 §3): брони, ожидающие заезда, — номер
брони, дата заезда и, для письма до заезда, почта и язык. Комнаты, имён и телефонов нет.
Его читает `modules/prearrival`: приглашение к заезду рождается из строки этого файла.
Чтений два: `fetch_arrivals` — брони и даты без почты (сверка раз в минуту),
`fetch_arrival_contacts` — тот же отчёт с почтой и языком, его зовёт только письмо (#1553).

Четвёртый файл — оплаты за бизнес-дату (`PmsPaymentTotals`, spec 0103 §7): код оплаты
и сумма, без гостей, комнат и карт. Его читает `modules/shift_handover` — «Подтянуть из Opera».

Ещё три файла — для раздела «Продажи» (spec 0100 §2): наличие по категориям
(`PmsTypeAvailability`), блоки групп (`PmsBlockSnapshot`) и выручка по источникам
(`PmsProduction`); их типы — `pms_sales.py`.

Один файл порт не читает, а собирает — список гостей группы для загрузки в блок
(`render_rooming_list`, spec 0100 §2; типы — `pms_rooming.py`). Записи в PMS из программы нет:
файл импортирует менеджер.

Строки и снимок проверяют себя при создании: адаптер не может отдать ядру
строку, которая не ляжет в колонки `stays` (длины — те же, что у колонок), комнату
со «/», бронь с выездом раньше заезда, снимок с одной бронью дважды или ночи вразнобой.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from typing import Final, Protocol

from hospitality.shared.ports.accounting.core import ExportFile
from hospitality.shared.ports.pms_rooming import PmsRoomingRow
from hospitality.shared.ports.pms_sales import (
    PmsBlockSnapshot,
    PmsProduction,
    PmsTypeAvailability,
)

# Длины — колонки `stays.room_number` (20) и `stays.pms_booking_ref` (64, spec 0058 §3).
MAX_ROOM_NUMBER_LENGTH: Final = 20
MAX_BOOKING_REF_LENGTH: Final = 64
# Почта гостя в отчёте заездов: предел адреса по RFC 5321 (spec 0101 §3).
MAX_EMAIL_LENGTH: Final = 254
# Почта живёт не дольше суток после файла (spec 0101 §7): старше — порт её не отдаёт,
# даже если шаг стирания ещё не прошёл.
ARRIVAL_CONTACTS_TTL: Final = timedelta(days=1)
# Код оплаты в отчёте оплат (spec 0103 §7); тот же предел — у `shift_handover.pms_payment_codes`.
MAX_PAYMENT_CODE_LENGTH: Final = 20
# Сумма оплаты ложится в строку кассы `NUMERIC(14,2)`: не больше 12 знаков до запятой.
_MAX_PAYMENT_AMOUNT: Final = Decimal("999999999999.99")


@dataclass(frozen=True)
class PmsStayRow:
    """Одна бронь в доме: комната, номер брони, даты по календарю отеля, число гостей."""

    room_number: str
    booking_ref: str
    arrival: date
    departure: date
    # `None` — в выгрузке нет колонки гостей; верхний предел (`MAX_GUESTS_PER_STAY`)
    # знает домен, его проверяет адаптер при разборе (spec 0058 §2.4).
    guests_count: int | None = None

    def __post_init__(self) -> None:
        if not self.room_number.strip() or len(self.room_number) > MAX_ROOM_NUMBER_LENGTH:
            raise ValueError("room_number must be 1..20 non-blank characters")
        if "/" in self.room_number:
            # Схема заселения `guests` его не примет (#359): сверка падала бы на этой строке.
            raise ValueError("room_number must not contain /")
        if not self.booking_ref.strip() or len(self.booking_ref) > MAX_BOOKING_REF_LENGTH:
            raise ValueError("booking_ref must be 1..64 non-blank characters")
        if self.departure < self.arrival:
            raise ValueError("departure is before arrival")
        if self.guests_count is not None and self.guests_count < 1:
            raise ValueError("guests_count must be positive")


@dataclass(frozen=True)
class PmsSnapshot:
    """Снимок дома на момент `taken_at` (UTC); `source_id` — у каждого снимка свой.

    Повтор того же `source_id` значит «нового снимка не было» — сверка его
    пропускает (ADR-004 п. 6).
    """

    source_id: uuid.UUID
    taken_at: datetime
    rows: tuple[PmsStayRow, ...]

    def __post_init__(self) -> None:
        if self.taken_at.utcoffset() != timedelta(0):
            raise ValueError("taken_at must be an aware UTC datetime")
        refs = [row.booking_ref for row in self.rows]
        if len(refs) != len(set(refs)):
            raise ValueError("booking_ref repeats within one snapshot")


@dataclass(frozen=True)
class PmsNightAvailability:
    """Ночь с `night` на следующий день по календарю отеля: сколько номеров свободно.

    `free_rooms` ≤ 0 — мест нет (у Opera с овербукингом число бывает отрицательным).
    """

    night: date
    free_rooms: int


@dataclass(frozen=True)
class PmsAvailability:
    """Свободные номера по ночам, принятые в `taken_at` (UTC); ночи — подряд, по возрастанию."""

    taken_at: datetime
    nights: tuple[PmsNightAvailability, ...]

    def __post_init__(self) -> None:
        if self.taken_at.utcoffset() != timedelta(0):
            raise ValueError("taken_at must be an aware UTC datetime")
        for previous, current in pairwise(self.nights):
            if current.night - previous.night != timedelta(days=1):
                raise ValueError("nights must be consecutive, ascending and without repeats")


@dataclass(frozen=True)
class PmsArrivalRow:
    """Бронь, ожидающая заезда: номер брони, день заезда по календарю отеля, почта и язык.

    `email` и `lang` — только для письма до заезда: их отдаёт `fetch_arrival_contacts`, у строк
    `fetch_arrivals` они всегда `None`; при выключенных письмах адаптер отбрасывает их до
    записи (spec 0101 §3). `lang` — код ISO 639-1 в нижнем регистре.
    """

    booking_ref: str
    arrival: date
    email: str | None = None
    lang: str | None = None

    def __post_init__(self) -> None:
        if not self.booking_ref.strip() or len(self.booking_ref) > MAX_BOOKING_REF_LENGTH:
            raise ValueError("booking_ref must be 1..64 non-blank characters")
        if self.email is not None and (
            len(self.email) > MAX_EMAIL_LENGTH or "@" not in self.email.strip("@")
        ):
            raise ValueError("email must be an address of at most 254 characters")
        if self.lang is not None and not (
            len(self.lang) == 2
            and self.lang.isascii()
            and self.lang.isalpha()
            and self.lang.islower()
        ):
            raise ValueError("lang must be a two-letter lowercase ISO 639-1 code")


@dataclass(frozen=True)
class PmsArrivals:
    """Отчёт заездов на момент `taken_at` (UTC); `source_id` — у каждого файла свой.

    Повтор того же `source_id` значит «нового файла не было» — сверка заездов его
    пропускает, как сверка проживаний (ADR-004 п. 6).
    """

    source_id: uuid.UUID
    taken_at: datetime
    rows: tuple[PmsArrivalRow, ...]

    def __post_init__(self) -> None:
        if self.taken_at.utcoffset() != timedelta(0):
            raise ValueError("taken_at must be an aware UTC datetime")
        refs = [row.booking_ref for row in self.rows]
        if len(refs) != len(set(refs)):
            raise ValueError("booking_ref repeats within one arrivals report")


@dataclass(frozen=True)
class PmsPaymentRow:
    """Итог одного кода оплаты за бизнес-дату: код, как в Opera, и сумма со знаком.

    Сумма бывает отрицательной — возвраты за день больше оплат; знаков после запятой — не больше
    двух, как у тенге и у строки кассы.
    """

    payment_code: str
    amount: Decimal

    def __post_init__(self) -> None:
        code = self.payment_code
        if not code.strip() or code != code.strip() or len(code) > MAX_PAYMENT_CODE_LENGTH:
            raise ValueError("payment_code must be 1..20 characters without edge spaces")
        amount = self.amount
        exponent = amount.as_tuple().exponent
        if (
            not amount.is_finite()
            or not isinstance(exponent, int)
            or exponent < -2
            or abs(amount) > _MAX_PAYMENT_AMOUNT
        ):
            raise ValueError("amount must be finite, with at most 2 decimals and 12 integer digits")


@dataclass(frozen=True)
class PmsPaymentTotals:
    """Отчёт оплат за бизнес-дату Opera `business_date`, принятый в `taken_at` (UTC).

    Код в отчёте один раз: строка — итог кода за день, а не платёж.
    """

    business_date: date
    taken_at: datetime
    rows: tuple[PmsPaymentRow, ...]

    def __post_init__(self) -> None:
        if self.taken_at.utcoffset() != timedelta(0):
            raise ValueError("taken_at must be an aware UTC datetime")
        codes = [row.payment_code for row in self.rows]
        if len(codes) != len(set(codes)):
            raise ValueError("payment_code repeats within one payments report")


class PmsNotConfiguredError(RuntimeError):
    """Composition root не положил адаптер — программная ошибка сборки процесса."""


class PmsPort(Protocol):
    """Источник снимков проживаний и свободных номеров.

    Контракт (общие тесты — `tests/test_pms_port.py`):
    - `fetch_snapshot` — последний принятый снимок тенанта; `None` — снимков ещё
      не было; повторный вызов без нового снимка отдаёт тот же `source_id` (P-8);
    - `fetch_availability` — последний принятый файл свободных номеров; `None` —
      файлов ещё не было; со снимком не связан: один приходит без другого;
    - `fetch_availability_by_type` и `fetch_blocks` — последние принятые наличие по
      категориям и блоки групп (spec 0100 §2); `None` — файлов этого вида ещё не было;
      каждый принятый файл блоков — новый `source_id`; с остальными файлами не связаны;
    - `fetch_production` — последняя принятая выручка по источникам (spec 0100 §2); `None` —
      файлов ещё не было; новый файл заменяет прежний целиком, со всеми его месяцами;
    - `fetch_arrivals` — последний принятый отчёт заездов (spec 0101 §3); `None` —
      отчётов ещё не было; повторный вызов без нового отчёта отдаёт тот же `source_id`;
      со снимком и свободными номерами не связан; почты и языка в строках нет;
    - `fetch_arrival_contacts` — тот же отчёт (тот же `source_id`) с почтой и языком строк;
      `None` — отчётов ещё не было или отчёту больше `ARRIVAL_CONTACTS_TTL`;
    - `fetch_payment_totals` — последний принятый отчёт оплат за бизнес-дату (spec 0103 §7,
      тесты — `tests/test_pms_port_payments.py`); `None` — отчётов ещё не было; новый отчёт
      заменяет прежний целиком; с другими файлами не связан;
    - `render_rooming_list` — файл списка гостей для загрузки в блок группы (spec 0100 §2,
      тесты — `tests/test_pms_rooming_port.py`): ровно переданные строки, ничего не хранит
      и в PMS не пишет; список, который PMS не разберёт (`check_rooming_list`), — `ValueError`;
    - снимки и файлы тенантов независимы: данные одного отеля не видны другому;
    - `check` — health адаптера (§8 правило 1): `True`, если источник готов.
    """

    backend: str

    async def fetch_snapshot(self, tenant_id: uuid.UUID) -> PmsSnapshot | None: ...

    async def fetch_availability(self, tenant_id: uuid.UUID) -> PmsAvailability | None: ...

    async def fetch_availability_by_type(
        self, tenant_id: uuid.UUID
    ) -> PmsTypeAvailability | None: ...

    async def fetch_blocks(self, tenant_id: uuid.UUID) -> PmsBlockSnapshot | None: ...

    async def fetch_production(self, tenant_id: uuid.UUID) -> PmsProduction | None: ...

    async def fetch_arrivals(self, tenant_id: uuid.UUID) -> PmsArrivals | None: ...

    async def fetch_arrival_contacts(self, tenant_id: uuid.UUID) -> PmsArrivals | None: ...

    async def fetch_payment_totals(self, tenant_id: uuid.UUID) -> PmsPaymentTotals | None: ...

    async def render_rooming_list(
        self, block_code: str, rows: Sequence[PmsRoomingRow]
    ) -> ExportFile: ...

    async def check(self) -> bool: ...


_pms: PmsPort | None = None


def set_pms(pms: PmsPort) -> None:
    """Положить адаптер процесса. Зовёт только composition root (и тесты)."""
    global _pms
    _pms = pms


def get_pms() -> PmsPort:
    """Адаптер процесса; не положен — `PmsNotConfiguredError`."""
    if _pms is None:
        raise PmsNotConfiguredError("PMS is not configured: composition root must call set_pms()")
    return _pms


def pms_or_none() -> PmsPort | None:
    """То же без исключения — для тестов, возвращающих прежний адаптер на место."""
    return _pms
