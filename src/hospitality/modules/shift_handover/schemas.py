"""Схемы на границе модуля shift_handover (R-6): ввод поля бланка и чтение передачи.

Посчитанные ячейки бланка — `SheetNumbers`: их считает сервер (`calc.py`), кабинет только
показывает. Суммы — `Decimal`; `None` — ячейка пуста, как на чистом бланке.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Final

from pydantic import BaseModel, ConfigDict, Field

from hospitality.modules.shift_handover.models import HandoverStatus, SheetKind
from hospitality.modules.shift_handover.signature_schemas import Roster, SignatureRead

MAX_FIELD_CHARS: Final = 300
MAX_REASON_CHARS: Final = 300


class FieldChange(BaseModel):
    """Одно поле бланка, как его вписал человек: «484 667,19», «100+37», имя или вид бланка.
    Пустое значение очищает поле."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=64)
    value: str = Field(max_length=MAX_FIELD_CHARS)


class Check(BaseModel):
    """Проверка бланка «Не сходится»: `amount` — остаток со знаком, `ok` — он равен нулю."""

    model_config = ConfigDict(frozen=True)

    ok: bool
    amount: Decimal


class BankRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    bank: str
    pms: Decimal | None
    terminal: Decimal | None
    # Opera − терминал по одному банку — числом, без оценки (§4).
    difference: Decimal | None


class CountCell(BaseModel):
    model_config = ConfigDict(frozen=True)

    note: int
    quantity: int | None
    amount: Decimal | None


class SheetNumbers(BaseModel):
    """Все посчитанные ячейки обоих видов бланка."""

    model_config = ConfigDict(frozen=True)

    banks: tuple[BankRow, ...]
    pms_total: Decimal | None
    terminal_total: Decimal | None
    difference: Decimal | None
    refund_card: Decimal
    other: Decimal
    card_total: Decimal | None
    count: tuple[CountCell, ...]
    coins: Decimal | None
    bills: int
    count_total: Decimal | None
    x_cash: Decimal | None
    refund_cash: Decimal
    cash_with_refund: Decimal | None
    card_check: Check | None
    cash_check: Check | None


class BlankRead(BaseModel):
    """Что стоит на бланке этой редакции: банки, номиналы, валюта, строка X-отчёта."""

    model_config = ConfigDict(frozen=True)

    banks: tuple[str, ...]
    denominations: tuple[int, ...]
    currency: str
    fiscal_cash_line: str


class RevisionRead(BaseModel):
    model_config = ConfigDict(frozen=True)

    number: int
    kind: SheetKind
    note: str
    signers_out: tuple[str, ...]
    signers_in: tuple[str, ...]
    # Вписанное по полям: имя поля → сумма или количество купюр.
    values: dict[str, Decimal | int]
    numbers: SheetNumbers
    frozen_at: datetime | None
    content_sha256: str | None
    correction_reason: str | None
    after_close: bool
    # Состав смены (§6, #1564); None — подписей в программе у редакции нет.
    roster: Roster | None = None
    # «Подтянуть из Opera» (§7): бизнес-дата и время снимка отчёта оплат; поля, чья сумма
    # пришла отчётом (`pms.<банк>`). Пусто — суммы Opera вписаны руками, вид выбирает человек.
    pms_business_date: date | None = None
    pms_taken_at: datetime | None = None
    pms_report_fields: tuple[str, ...] = ()


class HandoverRead(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    shift_date: date
    shift_key: str
    shift_label: str
    status: HandoverStatus
    blank: BlankRead
    revision: RevisionRead
    closed_at: datetime | None
    closed_by_user_id: uuid.UUID | None
    trial: bool
    # Подписи редакции под подпись (§6, #1564): её номер и подписи; у черновика после
    # «Исправить» и без состава — None и пусто.
    signed_revision: int | None = None
    signatures: tuple[SignatureRead, ...] = ()
    # У отеля задано соответствие кодов оплаты Opera банкам — «Подтянуть из Opera» есть.
    pms_payments: bool = False


class HandoverSummary(BaseModel):
    """Строка списка прошлых смен (§4): итог проверок последней замороженной редакции;
    `corrected_after_close` — постоянная пометка, `*_before` — итог до исправления."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    shift_date: date
    shift_key: str
    shift_label: str
    status: HandoverStatus
    revision: int | None
    card_unexplained: Decimal | None
    cash_difference: Decimal | None
    red: bool
    corrected_after_close: bool
    card_unexplained_before: Decimal | None
    cash_difference_before: Decimal | None
    # Закрыта подписями в программе (§6, #1564), а не «Подписано на бумаге».
    signed_in_program: bool = False


class PasskeyAnswer(BaseModel):
    """Ответ ключа устройства на окно подтверждения исправления после закрытия."""

    challenge_id: str
    credential_json: str


class PasswordAnswer(BaseModel):
    """Пароль кабинета на окно подтверждения; адрес и устройство — для бюджетов входа."""

    challenge_id: str
    password: str
    client_ip: str
    device_token: str | None = None
