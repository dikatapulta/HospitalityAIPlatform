"""Передача смены ресепшена: смены, банки и номиналы бланка кассы отеля (spec 0103 §9, §10).

Данные тенанта (P-11, NG-7): какие смены, какие банковские терминалы и в каком порядке они
стоят на бланке, какие купюры считаются по номиналам, с какой строкой X-отчёта кассы сверяется
пересчёт наличных. Поле `TenantConfig.shift_handover`; отдельный файл, а не ещё один класс
в `config_schema.py` (#340). Онбординг переносит его из прежнего конфига
(`tools/onboard_tenant.build_config`, класс #177): профиль отеля его не несёт.

Банки отеля задаёт суперадмин на сервере отеля: в коде и файлах репозитория их нет, и с пустым
списком раздел не включается. Умолчания — таблица spec 0103 §10. Валюты «Ценностей на хранении»
хвостов — `tail_currencies` (#1562). Соответствие кодов оплаты Opera банкам бланка
(`pms_payment_codes`, §7) — шаг «Подтянуть из Opera» (#1566): пусто — кнопки нет, суммы Opera
вписывают руками. Поле срока хранения придёт со своим шагом — машинерию впрок не строим.
"""

from __future__ import annotations

from typing import Final

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hospitality.platform.config_values import LOCAL_TIME_PATTERN

MAX_SHIFTS: Final = 4
MAX_BANKS: Final = 8
MAX_BANK_CHARS: Final = 24
MAX_DENOMINATIONS: Final = 12
MAX_PMS_PAYMENT_CODES: Final = 32
# Тот же предел, что у кода в отчёте оплат порта (`shared/ports/pms.MAX_PAYMENT_CODE_LENGTH`).
MAX_PMS_PAYMENT_CODE_CHARS: Final = 20
# Купюры тенге, как на нынешнем бланке; мелочь — одной суммой «монеты» (§10).
DEFAULT_DENOMINATIONS: Final = (20_000, 10_000, 5_000, 2_000, 1_000, 500)
# Строка X-отчёта кассы, с которой сверяется пересчёт (§10; подтверждает отель по образцу).
DEFAULT_FISCAL_CASH_LINE: Final = "Наличные"
MAX_TAIL_CURRENCIES: Final = 8
# Наличная валюта гостя на хранении (§5): частые у гостей отеля в Казахстане; отель правит список
# (решение — docs/founder-review/2026-12-24-pr1820-tail-currencies.md).
DEFAULT_TAIL_CURRENCIES: Final = ("USD", "EUR", "RUB")


class HandoverShift(BaseModel):
    """Смена ресепшена: ключ, подпись на бланке и местное время начала по поясу отеля."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    key: str = Field(pattern=r"^[a-z][a-z0-9_]{0,15}$")
    label: str = Field(min_length=1, max_length=40)
    starts_at: str = Field(pattern=LOCAL_TIME_PATTERN)


DEFAULT_SHIFTS: Final = (
    HandoverShift(key="day", label="Дневная", starts_at="08:00"),
    HandoverShift(key="night", label="Ночная", starts_at="20:00"),
)


class ShiftHandoverConfig(BaseModel):
    """Настройка раздела «Передача смены» отеля; умолчания — spec 0103 §10."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # `false` — работает прежний ручной бланк кабинета; `true` — модуль `shift_handover`.
    enabled: bool = False
    # Пробные две недели (§9): плашка «ПРОБНЫЙ», бумажный лист хвостов параллельно.
    trial: bool = True
    shifts: tuple[HandoverShift, ...] = DEFAULT_SHIFTS
    # Банковские терминалы в порядке строк бланка.
    banks: tuple[str, ...] = ()
    denominations: tuple[int, ...] = DEFAULT_DENOMINATIONS
    fiscal_cash_line: str = Field(default=DEFAULT_FISCAL_CASH_LINE, min_length=1, max_length=60)
    # Валюта кассы отеля, ISO 4217: в ней все строки бланка.
    currency: str = Field(default="KZT", pattern=r"^[A-Z]{3}$")
    # Иностранные валюты хвоста «Ценности на хранении», ISO 4217 (§5); итоги — по валютам.
    tail_currencies: tuple[str, ...] = DEFAULT_TAIL_CURRENCIES
    # Подписи смены в программе (§6, #1564): `true` — состав смены при фиксации и подписи
    # каждого в своей сессии вместо «Подписано на бумаге»; на копии отеля выключено.
    signatures_enabled: bool = False
    # Подтверждение коллеги паролем на общем экране (§6, #1565): «Подписать здесь паролем»
    # у подписи смены и «Возвращено гостю» за выдавшего. Свой флаг: отель вправе оставить
    # только подпись со своего телефона; на копии отеля выключено.
    colleague_confirm_enabled: bool = False
    # Код оплаты Opera → банк бланка (§7): сумма банка в колонке «Опера» — сумма его кодов
    # из отчёта оплат. Код без банка (наличные, city ledger) в колонку не идёт.
    pms_payment_codes: dict[str, str] = Field(default_factory=dict)

    @field_validator("shifts")
    @classmethod
    def _shifts_must_be_valid(cls, value: tuple[HandoverShift, ...]) -> tuple[HandoverShift, ...]:
        if not 0 < len(value) <= MAX_SHIFTS:
            raise ValueError(f"shift_handover.shifts: 1..{MAX_SHIFTS} items")
        if len({shift.key for shift in value}) != len(value):
            raise ValueError("shift keys must differ")
        if len({shift.starts_at for shift in value}) != len(value):
            raise ValueError("shift start times must differ")
        return tuple(sorted(value, key=lambda shift: shift.starts_at))

    @field_validator("banks")
    @classmethod
    def _banks_must_be_valid(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) > MAX_BANKS:
            raise ValueError(f"shift_handover.banks: at most {MAX_BANKS}")
        if any(bank != bank.strip() or not 0 < len(bank) <= MAX_BANK_CHARS for bank in value):
            raise ValueError(f"bank name must be 1..{MAX_BANK_CHARS} characters, no edge spaces")
        if len({bank.casefold() for bank in value}) != len(value):
            raise ValueError("bank names must differ")
        return value

    @field_validator("denominations")
    @classmethod
    def _denominations_must_be_valid(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        if not 0 < len(value) <= MAX_DENOMINATIONS:
            raise ValueError(f"shift_handover.denominations: 1..{MAX_DENOMINATIONS} items")
        if any(note <= 0 for note in value) or list(value) != sorted(set(value), reverse=True):
            raise ValueError("denominations must be positive, distinct and descending")
        return value

    @field_validator("tail_currencies")
    @classmethod
    def _tail_currencies_must_be_valid(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) > MAX_TAIL_CURRENCIES or len(set(value)) != len(value):
            raise ValueError(
                f"shift_handover.tail_currencies: at most {MAX_TAIL_CURRENCIES}, distinct"
            )
        if any(len(code) != 3 or not code.isascii() or not code.isupper() for code in value):
            raise ValueError("tail currency must be an ISO 4217 code")
        return value

    @field_validator("pms_payment_codes")
    @classmethod
    def _payment_codes_must_be_valid(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > MAX_PMS_PAYMENT_CODES:
            raise ValueError(f"shift_handover.pms_payment_codes: at most {MAX_PMS_PAYMENT_CODES}")
        for code in value:
            if code != code.strip() or not 0 < len(code) <= MAX_PMS_PAYMENT_CODE_CHARS:
                raise ValueError(
                    f"payment code must be 1..{MAX_PMS_PAYMENT_CODE_CHARS} characters,"
                    " no edge spaces"
                )
        return value

    @model_validator(mode="after")
    def _payment_codes_need_known_banks(self) -> ShiftHandoverConfig:
        unknown = sorted(set(self.pms_payment_codes.values()) - set(self.banks))
        if unknown:
            raise ValueError(f"pms_payment_codes point to banks not on the blank: {unknown}")
        return self

    @model_validator(mode="after")
    def _enabled_needs_banks(self) -> ShiftHandoverConfig:
        if self.enabled and not self.banks:
            raise ValueError("shift_handover cannot be enabled without banks")
        return self
