"""Схемы шаблона «Возврат депозита за банкет» (spec 0095 §3–§4, #1397): поля черновика, расчёт
удержания, запись в `memos.deposit_ciphertext`, решение ГМ.

Числа — `Decimal` с двумя знаками (тиын): расчёт денег не терпит двоичной дроби. Части `deposit:`
и части решения — подписываемое содержимое: их порядок и вид читает и проверка архива без
программы (`staff_portal/memos_archive_verify.py`).
"""

from __future__ import annotations

from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from hospitality.modules.memos.models import DepositDecision
from hospitality.platform.memo_deposit_config import DepositTier

CENT: Final = Decimal("0.01")
# NUMERIC(14, 2): двенадцать знаков до запятой — с запасом на любую предоплату в тенге.
MONEY_MAX_DIGITS: Final = 14
DECISION_COMMENT_MAX_CHARS: Final = 1000
DEPOSIT_PREFIX: Final = "deposit:"

_Comment = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=DECISION_COMMENT_MAX_CHARS),
]
# Номер редакции, которую получатель видел на карточке (§5, sec#45): у записки о возврате его ответ
# ложится на неё, а не на последнюю на сервере; разошлись — отказ (`signing._prepare`).
ShownRevision = Annotated[int, Field(ge=1)] | None


def money(value: Decimal) -> str:
    """Сумма в подписываемом виде: две цифры после точки, без экспоненты."""
    return format(value.quantize(CENT), "f")


class DepositFields(BaseModel):
    """Поля черновика (§3): даты отеля без времени и сумма предоплаты в валюте отеля."""

    model_config = ConfigDict(frozen=True)

    event_date: date
    cancel_date: date
    prepayment: Decimal = Field(gt=0, max_digits=MONEY_MAX_DIGITS, decimal_places=2)


class DepositCalc(BaseModel):
    """Расчёт по правилам отеля на момент записи (§3): дни от отмены до мероприятия, правило
    (`within_days` None — ни одно не подошло, 0 %), удержание и возврат."""

    model_config = ConfigDict(frozen=True)

    days: int = Field(ge=0)
    within_days: int | None
    percent: int = Field(ge=0, le=100)
    retained: Decimal
    refund: Decimal


def calculate(fields: DepositFields, tiers: tuple[DepositTier, ...]) -> DepositCalc:
    """Одна функция для черновика, карточки, печати и архива (§3): правило — с наименьшим
    `within_days`, не меньшим числа дней; удержание — до тиына половиной вверх."""
    days = max(0, (fields.event_date - fields.cancel_date).days)
    rule = min(
        (tier for tier in tiers if tier.within_days >= days),
        key=lambda tier: tier.within_days,
        default=None,
    )
    percent = rule.percent if rule is not None else 0
    retained = (fields.prepayment * percent / 100).quantize(CENT, rounding=ROUND_HALF_UP)
    return DepositCalc(
        days=days,
        within_days=rule.within_days if rule is not None else None,
        percent=percent,
        retained=retained,
        refund=fields.prepayment - retained,
    )


class DepositRecord(BaseModel):
    """Поля и расчёт записки — шифртекстом в `memos.deposit_ciphertext`. Черновик хранит
    расчёт по правилам на день сохранения, отправка пишет расчёт заново: дальше правка
    правил его не меняет."""

    model_config = ConfigDict(frozen=True)

    fields: DepositFields
    calc: DepositCalc

    def parts(self) -> list[str]:
        """Части `deposit:` подписываемого содержимого — последними, после вложений (§5)."""
        rule = "-" if self.calc.within_days is None else str(self.calc.within_days)
        return [
            f"{DEPOSIT_PREFIX}event_date:{self.fields.event_date.isoformat()}",
            f"{DEPOSIT_PREFIX}cancel_date:{self.fields.cancel_date.isoformat()}",
            f"{DEPOSIT_PREFIX}prepayment:{money(self.fields.prepayment)}",
            f"{DEPOSIT_PREFIX}days:{self.calc.days}",
            f"{DEPOSIT_PREFIX}rule:{rule}:{self.calc.percent}",
            f"{DEPOSIT_PREFIX}retained:{money(self.calc.retained)}",
            f"{DEPOSIT_PREFIX}refund:{money(self.calc.refund)}",
        ]

    def decision_parts(self, decision: DepositDecision, comment: str | None) -> tuple[str, ...]:
        """Что подтверждает решение ГМ и подпись исполнителя сверх содержимого (§4): вариант,
        суммы только этого варианта («Другое» — сумма в комментарии) и комментарий."""
        if decision is DepositDecision.BY_RULES:
            retained, refund = money(self.calc.retained), money(self.calc.refund)
        elif decision is DepositDecision.NO_RETENTION:
            retained, refund = money(Decimal(0)), money(self.fields.prepayment)
        else:
            retained = refund = ""
        return (decision.value, retained, refund, comment or "")


class DecideIntent(BaseModel):
    """ГМ на шаге «Решение»: «Решить» одним из вариантов (§4); «Другое» — с комментарием."""

    model_config = ConfigDict(frozen=True)
    kind: Literal["decide"] = "decide"
    decision: DepositDecision
    comment: _Comment | None = None
    revision: ShownRevision = None

    @model_validator(mode="after")
    def _other_needs_comment(self) -> Self:
        if self.decision is DepositDecision.OTHER and self.comment is None:
            raise ValueError("decision 'other' needs a comment")
        return self
