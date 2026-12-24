"""Строки листов для 1С из принятой версии предложения — без базы (spec 0100 §5, ADR-029).

«Данные счёта» — строка на строку версии: номера — «Проживание, {тип}» с периодом, платными
номеро-ночами, ценой за ночь, скидкой и суммой; смета — название, единица по виду строки.
Сбор в версии — процент от остальных строк (`quote_rules.line_amounts`): в счёт он идёт суммой
сбора, процент — в названии услуги, чтобы колонка «Цена» с денежным форматом не несла процент.

«Строки для акта» — строка на номер по последнему списку гостей: гости-соседи — один номер
(`rooming_parse.room_groups`), цена за ночь — строки версии того же типа, в даты которой
укладывается проживание. Чего программа честно не знает, она не угадывает и называет
причину (`SaleLinesProblem`): бесплатные номера и скидку по гостям не разложить, гостя без
строки версии — не оценить. Номер комнаты знает только PMS — колонка «Номер» пуста.
"""

from __future__ import annotations

import enum
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Final, Protocol

from hospitality.modules.sales.quote_models import EventLineKind, QuoteLineKind
from hospitality.modules.sales.quote_rules import round_amount
from hospitality.modules.sales.quote_schemas import QuoteLineRead
from hospitality.modules.sales.rooming_parse import room_groups
from hospitality.shared.ports.accounting.sales import InvoiceLine, SaleLine

ROOM_SERVICE: Final = "Проживание, {room_type}"
ROOM_UNIT: Final = "ночь"
EVENT_UNITS: Final[dict[EventLineKind, str]] = {
    EventLineKind.RENT: "усл.",
    EventLineKind.PER_GUEST: "чел.",
    EventLineKind.ITEM: "шт.",
    EventLineKind.SERVICE_CHARGE: "усл.",
}
CHARGE_SERVICE: Final = "{title} ({percent} %)"
_ONE: Final = Decimal("1")


class InvoiceProblem(enum.StrEnum):
    """Почему «Данные счёта» не собрать (ERR-SALES-080)."""

    NO_ACCEPTED = "no_accepted"  # клиент не принял ни одной версии
    NO_PAYER = "no_payer"  # у запроса нет ни заказчика, ни плательщика
    NO_REQUISITES = "no_requisites"  # реквизиты плательщика не внесены
    UNVERIFIED = "unverified"  # реквизиты не проверены бухгалтером (spec 0052 Р-2)


class SaleLinesProblem(enum.StrEnum):
    """Почему «Строки для акта» не собрать (ERR-SALES-081)."""

    NO_ACCEPTED = "no_accepted"
    NO_ROOMS = "no_rooms"  # в принятой версии нет номеров
    NOT_DEPARTED = "not_departed"  # последний выезд по версии ещё впереди
    NO_GUEST_LIST = "no_guest_list"
    COMP_OR_DISCOUNT = "comp_or_discount"  # бесплатные номера или скидка на номера
    UNMATCHED = "unmatched"  # гость без строки версии того же типа и дат
    TOO_MANY_ROOMS = "too_many_rooms"  # по списку номеров типа больше, чем в версии


class GuestRow(Protocol):
    """Строка списка гостей — то, что нужно «Строкам для акта»."""

    @property
    def line(self) -> int: ...
    @property
    def last_name(self) -> str: ...
    @property
    def first_name(self) -> str | None: ...
    @property
    def room_type(self) -> str | None: ...
    @property
    def check_in(self) -> date | None: ...
    @property
    def check_out(self) -> date | None: ...
    @property
    def roommate(self) -> str | None: ...


@dataclass(frozen=True)
class SaleLinesResult:
    """Строки по порядку списка или причина отказа; `lines_off` — строки списка (номера
    строк файла) без строки версии — их называет экран, без имён."""

    lines: tuple[SaleLine, ...] = ()
    problem: SaleLinesProblem | None = None
    lines_off: tuple[int, ...] = field(default_factory=tuple)


def _percent(value: Decimal) -> str:
    return f"{value.normalize():f}".replace(".", ",")


def invoice_lines(lines: Sequence[QuoteLineRead]) -> tuple[InvoiceLine, ...]:
    """Строки «Данных счёта» по строкам принятой версии; суммы — ровно из версии."""
    result: list[InvoiceLine] = []
    for line in lines:
        assert line.price is not None and line.amount is not None  # принятая версия полна
        if line.kind is QuoteLineKind.ROOM:
            assert line.rooms is not None and line.comp_rooms is not None and line.nights
            service = ROOM_SERVICE.format(room_type=line.room_type)
            if line.included:
                service = f"{service}, {line.included}"
            result.append(
                InvoiceLine(
                    service=service,
                    period_from=line.check_in,
                    period_to=line.check_out,
                    unit=ROOM_UNIT,
                    quantity=Decimal((line.rooms - line.comp_rooms) * line.nights),
                    price=line.price,
                    discount=line.discount,
                    amount=line.amount,
                )
            )
            continue
        assert line.event_kind is not None and line.title is not None
        assert line.quantity is not None
        if line.event_kind is EventLineKind.SERVICE_CHARGE:
            service = CHARGE_SERVICE.format(title=line.title, percent=_percent(line.price))
            quantity, price = _ONE, line.amount
        else:
            service, quantity, price = line.title, line.quantity, line.price
        result.append(
            InvoiceLine(
                service=service,
                unit=EVENT_UNITS[line.event_kind],
                quantity=quantity,
                price=price,
                discount=line.discount,
                amount=line.amount,
            )
        )
    return tuple(result)


def room_lines(lines: Sequence[QuoteLineRead]) -> list[QuoteLineRead]:
    return [line for line in lines if line.kind is QuoteLineKind.ROOM]


def last_departure(lines: Sequence[QuoteLineRead]) -> date | None:
    """Последний выезд по номерам версии; номеров нет — None."""
    return max((line.check_out for line in room_lines(lines) if line.check_out), default=None)


def _guest(row: GuestRow) -> str:
    return " ".join(part for part in (row.last_name, row.first_name) if part)


def _type_key(value: str | None) -> str:
    return " ".join((value or "").split()).casefold()


def _match(
    priced: Sequence[QuoteLineRead], room_type: str, check_in: date | None, check_out: date | None
) -> QuoteLineRead | None:
    """Строка версии номера: тот же тип (без типа в списке — единственная строка версии),
    проживание укладывается в её даты; при двух — с теми же датами, иначе первая."""
    if room_type:
        candidates = [line for line in priced if _type_key(line.room_type) == room_type]
    else:
        candidates = list(priced) if len(priced) == 1 else []
    fitting = [
        line
        for line in candidates
        if line.check_in is not None
        and line.check_out is not None
        and (check_in is None or line.check_in <= check_in < line.check_out)
        and (check_out is None or line.check_in < check_out <= line.check_out)
    ]
    exact = [line for line in fitting if (line.check_in, line.check_out) == (check_in, check_out)]
    best = exact or fitting
    return best[0] if best else None


def compose_sale_lines(lines: Sequence[QuoteLineRead], rows: Sequence[GuestRow]) -> SaleLinesResult:
    """«Строки для акта»: номер на строку, цена — из строки версии. Номеров в версии нет,
    бесплатные номера или скидка — отказ причиной; гость без строки версии — тоже."""
    priced = room_lines(lines)
    if not priced:
        return SaleLinesResult(problem=SaleLinesProblem.NO_ROOMS)
    if any(line.comp_rooms or line.discount for line in priced):
        return SaleLinesResult(problem=SaleLinesProblem.COMP_OR_DISCOUNT)
    if not rows:
        return SaleLinesResult(problem=SaleLinesProblem.NO_GUEST_LIST)
    result: list[SaleLine] = []
    off: list[int] = []
    used: dict[int, int] = {}
    for group in room_groups(rows):
        guests = [rows[index] for index in group]
        room_type = next((_type_key(g.room_type) for g in guests if g.room_type), "")
        check_in = min((g.check_in for g in guests if g.check_in), default=None)
        check_out = max((g.check_out for g in guests if g.check_out), default=None)
        line = _match(priced, room_type, check_in, check_out)
        if line is None or (check_in and check_out and check_out <= check_in):
            off.extend(g.line for g in guests)
            continue
        assert line.price is not None and line.check_in and line.check_out
        start, end = check_in or line.check_in, check_out or line.check_out
        nights = (end - start).days
        used[line.position] = used.get(line.position, 0) + 1
        result.append(
            SaleLine(
                guest=", ".join(_guest(g) for g in guests),
                room="",
                check_in=start,
                check_out=end,
                nights=nights,
                price=line.price,
                amount=round_amount(line.price * nights),
            )
        )
    if off:
        return SaleLinesResult(problem=SaleLinesProblem.UNMATCHED, lines_off=tuple(sorted(off)))
    if any(used.get(line.position, 0) > (line.rooms or 0) for line in priced):
        return SaleLinesResult(problem=SaleLinesProblem.TOO_MANY_ROOMS)
    return SaleLinesResult(lines=tuple(result))
