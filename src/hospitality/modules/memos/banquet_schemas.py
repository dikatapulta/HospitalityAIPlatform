"""Схемы банкета (spec 0117 §6, #1897): стандарт отеля, расчёт по нему и снимок мероприятия в
записке.

Деньги — `Decimal` с двумя знаками (тиын), как у «Возврата депозита». Расчёт — одна функция,
`calculate`: ею считают форма, черновик и отправка, а карточка, печать и архив берут числа из
снимка отправленной записки. Части `form:` — подписываемое содержимое, их порядок и вид читает и
проверка архива без программы (`staff_portal/memos_archive_verify.py`, формат 10).
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime, time
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from hospitality.modules.memos.deposit_schemas import CENT, MONEY_MAX_DIGITS, money
from hospitality.modules.memos.models import MemoStatus
from hospitality.platform.memo_routes_config import MemoRouteKind, PaymentMethod
from hospitality.platform.staff_confirm import ConfirmationMethod, ProofStatus

BANQUET_TITLE_MAX_CHARS: Final = 120
BANQUET_HALL_MAX_CHARS: Final = 80
MAX_BANQUET_GUESTS: Final = 10_000
MAX_GUESTS_PER_PERSON: Final = 1000
RATE_MAX_DIGITS: Final = 10  # до 99 999 999,99 ₸ за выход

# Ячейки листа и подписываемые части: одной строкой.
_ONE_LINE: Final = r"^[^\r\n]*$"
_Title = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=BANQUET_TITLE_MAX_CHARS, pattern=_ONE_LINE
    ),
]
_Hall = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=BANQUET_HALL_MAX_CHARS, pattern=_ONE_LINE
    ),
]
_Guests = Annotated[int, Field(ge=1, le=MAX_BANQUET_GUESTS)]
_Amount = Annotated[Decimal, Field(gt=0, max_digits=MONEY_MAX_DIGITS, decimal_places=2)]


class SupplyBase(enum.StrEnum):
    """От чего доля снабжения (§9, вопрос отелю; умолчание — от стоимости)."""

    COST = "cost"  # стоимость банкета
    PRIME_COST = "prime_cost"  # себестоимость


class BanquetPosition(enum.StrEnum):
    WAITERS = "waiters"
    DISHWASHERS = "dishwashers"
    COOKS = "cooks"


class StaffNorm(BaseModel):
    """«Один работник на N гостей» и ставка за выход."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    guests_per_person: int = Field(ge=1, le=MAX_GUESTS_PER_PERSON)
    rate: Decimal = Field(gt=0, max_digits=RATE_MAX_DIGITS, decimal_places=2)


class ServiceRules(BaseModel):
    """Стандарт официантов и посудомойщиц."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[MemoRouteKind.BANQUET_SERVICE] = MemoRouteKind.BANQUET_SERVICE
    waiters: StaffNorm
    dishwashers: StaffNorm

    def norms(self) -> tuple[tuple[BanquetPosition, StaffNorm], ...]:
        return (
            (BanquetPosition.WAITERS, self.waiters),
            (BanquetPosition.DISHWASHERS, self.dishwashers),
        )


class KitchenRules(BaseModel):
    """Стандарт экстра-поваров."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[MemoRouteKind.BANQUET_KITCHEN] = MemoRouteKind.BANQUET_KITCHEN
    cooks: StaffNorm

    def norms(self) -> tuple[tuple[BanquetPosition, StaffNorm], ...]:
        return ((BanquetPosition.COOKS, self.cooks),)


class SupplyRules(BaseModel):
    """Стандарт снабжения: доля в процентах и от чего она."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[MemoRouteKind.BANQUET_SUPPLY] = MemoRouteKind.BANQUET_SUPPLY
    percent: Decimal = Field(gt=0, le=100, max_digits=5, decimal_places=2)
    base: SupplyBase = SupplyBase.COST


BanquetRules = Annotated[ServiceRules | KitchenRules | SupplyRules, Field(discriminator="kind")]


class StaffLine(BaseModel):
    """Строка расчёта: должность, норма, сколько человек, ставка и сумма."""

    model_config = ConfigDict(frozen=True)

    position: BanquetPosition
    guests_per_person: int
    people: int
    rate: Decimal
    total: Decimal


class SupplyLine(BaseModel):
    model_config = ConfigDict(frozen=True)

    base: SupplyBase
    percent: Decimal
    total: Decimal


class BanquetCalc(BaseModel):
    """Расчёт одной записки: люди с суммами или доля снабжения, и итог."""

    model_config = ConfigDict(frozen=True)

    staff: tuple[StaffLine, ...] = ()
    supply: SupplyLine | None = None
    total: Decimal


def calculate(rules: BanquetRules, guests: int, amount: Decimal) -> BanquetCalc:
    """Расчёт по стандарту (§6): людей = гости / норма, вверх до целого; сумма = люди × ставка;
    снабжение = сумма × доля, до тиына половиной вверх."""
    if isinstance(rules, SupplyRules):
        total = (amount * rules.percent / 100).quantize(CENT, rounding=ROUND_HALF_UP)
        supply = SupplyLine(base=rules.base, percent=rules.percent, total=total)
        return BanquetCalc(supply=supply, total=total)
    staff = []
    for position, norm in rules.norms():
        people = -(-guests // norm.guests_per_person)  # деление вверх: 101 гость при норме 10 — 11
        staff.append(
            StaffLine(
                position=position,
                guests_per_person=norm.guests_per_person,
                people=people,
                rate=norm.rate,
                total=people * norm.rate,
            )
        )
    return BanquetCalc(staff=tuple(staff), total=sum((line.total for line in staff), Decimal(0)))


class BanquetEvent(BaseModel):
    """Мероприятие, каким его видит записка: день и время — по поясу отеля."""

    model_config = ConfigDict(frozen=True)

    title: str
    day: date
    start: str  # «18:00»
    hall: str
    guests: int


class BanquetRecord(BaseModel):
    """Снимок отправленной записки банкета — в `MemoForm.banquet`: мероприятие, версия стандарта и
    расчёт по ней. Новая версия стандарта отправленную записку не меняет. `amount` — только у
    снабжения: подписанты остальных двух стоимости банкета не видят."""

    model_config = ConfigDict(frozen=True)

    event: BanquetEvent
    amount: Decimal | None = None
    standard: int
    calc: BanquetCalc

    def form_parts(self) -> list[str]:
        base = self.calc.supply.base if self.calc.supply is not None else None
        return banquet_parts(self.event, self.amount, base, self.standard, self.calc)


def banquet_parts(
    event: BanquetEvent,
    amount: Decimal | None,
    amount_base: SupplyBase | None,
    standard: int | None,
    calc: BanquetCalc | None,
) -> list[str]:
    """Мероприятие и расчёт частями «имя:значение»; приставку `form:` ставит `MemoForm.parts`. По
    ним же кабинет рисует карточку, черновик и лист (`memos_archive_verify.banquet_rows`): показано
    ровно то, что подписывают. Чего ещё нет — расчёта у черновика без стандарта, — той части нет."""
    parts = [
        f"event:{event.title}",
        f"date:{event.day.isoformat()}",
        f"time:{event.start}",
        f"hall:{event.hall}",
        f"guests:{event.guests}",
    ]
    if amount is not None and amount_base is not None:
        parts.append(f"amount:{amount_base.value}:{money(amount)}")
    if calc is not None:
        parts += calc_parts(calc)
    if standard is not None:
        parts.append(f"standard:{standard}")
    return parts


def calc_parts(calc: BanquetCalc) -> list[str]:
    """Расчёт: «staff:должность:норма:человек:ставка:сумма», «supply:доля», «total:итог»."""
    parts = [
        f"staff:{line.position.value}:{line.guests_per_person}:{line.people}:"
        f"{money(line.rate)}:{money(line.total)}"
        for line in calc.staff
    ]
    if calc.supply is not None:
        parts.append(f"supply:{money(calc.supply.percent)}")
    return [*parts, f"total:{money(calc.total)}"]


class BanquetInput(BaseModel):
    """Форма «Новый банкет»: вводят один раз на три записки. `amount_base` — от чего доля в
    стандарте, по которому форма подписала поле: стандарт сменился, пока её заполняли, — отказ
    `base_changed`, а не число с чужим смыслом."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    title: _Title
    day: date
    start: time
    hall: _Hall
    guests: _Guests
    amount: _Amount
    amount_base: SupplyBase
    supply_method: PaymentMethod


class BanquetSums(BaseModel):
    """Что нужно расчёту, пока форма ещё не заполнена: гости и сумма."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    guests: _Guests
    amount: _Amount | None = None


class BanquetPlace(BaseModel):
    """Записка мероприятия — её автору: какая из трёх, номер, статус и снята ли с исполнения."""

    kind: MemoRouteKind
    memo_id: uuid.UUID
    number: str | None
    status: MemoStatus
    taken_off: bool = False


class BanquetRead(BaseModel):
    """Банкет на карточке, в черновике, на печати и в архиве. У отправленной — снимок; у черновика
    расчёт по действующему стандарту, а не считается — `problem`: `standard_required` (стандарт не
    утверждён) или `base_changed`. `memos` — три записки мероприятия, только автору."""

    event: BanquetEvent
    supply_method: PaymentMethod | None = None  # только у снабжения
    amount: Decimal | None = None
    amount_base: SupplyBase | None = None
    standard: int | None = None
    calc: BanquetCalc | None = None
    problem: str | None = None
    memos: list[BanquetPlace] = []
    # По одной из трёх выданы деньги: изменить и отменить мероприятие уже нельзя — тоже автору.
    paid: bool = False

    def parts(self) -> list[str]:
        """Те же части, что подписаны, — для показа (`banquet_parts`)."""
        return banquet_parts(self.event, self.amount, self.amount_base, self.standard, self.calc)


class StandardState(enum.StrEnum):
    ACTIVE = "active"  # действует: последняя утверждённая
    PENDING = "pending"  # ждёт «Утвердить»: последняя, предложенная после действующей
    PAST = "past"  # прежняя или заменённая до утверждения


class StandardRead(BaseModel):
    """Версия стандарта на странице «Стандарты банкетов»."""

    id: uuid.UUID
    version: int
    rules: BanquetRules
    state: StandardState
    proposed_by_id: uuid.UUID
    proposed_at: datetime
    approved_by_id: uuid.UUID | None = None
    approver_job_title: str | None = None
    approved_at: datetime | None = None
    method: ConfirmationMethod | None = None
    # Сходится ли утверждение с числами версии; не утверждена — None.
    proof_status: ProofStatus | None = None


class StandardsRead(BaseModel):
    """Стандарты трёх записок, свежие версии сверху, и что вправе вошедший."""

    standards: dict[MemoRouteKind, list[StandardRead]]
    can_propose: bool
    can_approve: bool
