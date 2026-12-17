"""Правила предложения без базы (spec 0106 §4, §6): суммы, округление, нужно ли утверждение,
что изменилось против прежней версии.

Сумма строки = количество × цена − скидка, до целого «половина — вверх»; у номеров количество —
платные номеро-ночи. Сбор в процентах — от суммы остальных строк, с тем же округлением; итог —
строки и сбор. Налог программа не считает (§6): «цены с НДС» — подпись, ставку считает 1С.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Sequence
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Final, Protocol

from hospitality.modules.sales.models import InquiryKind
from hospitality.modules.sales.quote_models import EventLineKind, QuoteLineKind
from hospitality.modules.sales.quote_schemas import MonthAmount, QuoteChange
from hospitality.platform.sales_config import SalesConfig

_ZERO: Final = Decimal("0.00")
_WHOLE: Final = Decimal("1")
_CENTS: Final = Decimal("0.01")

# Почему версии нужно утверждение (§4) — ключи для экрана руководителя.
REASON_GROUP: Final = "group"
REASON_DISCOUNT: Final = "discount"
REASON_COMP_ROOMS: Final = "comp_rooms"
REASON_BELOW_AGREEMENT: Final = "below_agreement"

# Тариф договора клиента на тип номера и дату заезда; None — договора или тарифа нет.
type AgreementRate = Callable[[str, date], Decimal | None]


class PricedLine(Protocol):
    """Строка снимка или ввода — то, что нужно расчёту."""

    @property
    def kind(self) -> QuoteLineKind: ...
    @property
    def room_type(self) -> str | None: ...
    @property
    def rooms(self) -> int | None: ...
    @property
    def comp_rooms(self) -> int | None: ...
    @property
    def check_in(self) -> date | None: ...
    @property
    def check_out(self) -> date | None: ...
    @property
    def event_kind(self) -> EventLineKind | None: ...
    @property
    def title(self) -> str | None: ...
    @property
    def quantity(self) -> Decimal | None: ...
    @property
    def price(self) -> Decimal | None: ...
    @property
    def discount(self) -> Decimal: ...


def round_amount(value: Decimal) -> Decimal:
    """До целого «половина — вверх» (§6), с копейками в записи: 12 500,50 → 12 501,00."""
    return value.quantize(_WHOLE, rounding=ROUND_HALF_UP).quantize(_CENTS)


def _nights(line: PricedLine) -> int:
    assert line.check_in is not None and line.check_out is not None
    return (line.check_out - line.check_in).days


def _quantity(line: PricedLine) -> Decimal:
    if line.kind is QuoteLineKind.ROOM:
        assert line.rooms is not None and line.comp_rooms is not None
        return Decimal((line.rooms - line.comp_rooms) * _nights(line))
    assert line.quantity is not None
    return line.quantity


def _is_charge(line: PricedLine) -> bool:
    return line.event_kind is EventLineKind.SERVICE_CHARGE


def line_amounts(lines: Sequence[PricedLine]) -> list[Decimal | None]:
    """Сумма каждой строки по порядку; без цены — None. Сбор без полной базы — тоже None."""
    amounts: list[Decimal | None] = [
        None
        if _is_charge(line) or line.price is None
        else round_amount(_quantity(line) * line.price - line.discount)
        for line in lines
    ]
    base_known = all(
        a is not None for a, line in zip(amounts, lines, strict=True) if not _is_charge(line)
    )
    base = sum((a for a in amounts if a is not None), _ZERO)
    for index, line in enumerate(lines):
        if _is_charge(line) and line.price is not None and base_known:
            amounts[index] = round_amount(base * line.price / 100)
    return amounts


def is_complete(lines: Sequence[PricedLine]) -> bool:
    """Версию можно утверждать и отправлять: есть строки и у всех названа цена."""
    return bool(lines) and all(line.price is not None for line in lines)


def total_of(amounts: Sequence[Decimal | None]) -> Decimal:
    return sum((a for a in amounts if a is not None), _ZERO)


def room_months(
    lines: Sequence[PricedLine], amounts: Sequence[Decimal | None]
) -> list[MonthAmount]:
    """Номера по месяцам ночей (план по месяцам, #1514): сумма строки делится по ночам, остаток
    от округления — последнему месяцу строки, так месяцы складываются ровно в строку."""
    by_month: dict[date, Decimal] = defaultdict(lambda: _ZERO)
    for line, amount in zip(lines, amounts, strict=True):
        if line.kind is not QuoteLineKind.ROOM or amount is None:
            continue
        assert line.check_in is not None
        nights = _nights(line)
        per_month: dict[date, int] = defaultdict(int)
        for offset in range(nights):
            per_month[(line.check_in + timedelta(days=offset)).replace(day=1)] += 1
        months = sorted(per_month)
        left = amount
        for month in months[:-1]:
            share = round_amount(amount * per_month[month] / nights)
            by_month[month] += share
            left -= share
        by_month[months[-1]] += left
    return [MonthAmount(month=month, amount=by_month[month]) for month in sorted(by_month)]


def comp_rooms_hint(rules: SalesConfig, rooms: int) -> int | None:
    """«По правилу отеля положено {k}»: один бесплатный на каждые `comp_rooms_per` платных,
    бесплатный входит в число номеров строки. Правила нет — None, строки подсказки нет."""
    if rules.comp_rooms_per is None:
        return None
    return rooms // (rules.comp_rooms_per + 1)


def approval_reasons(
    kind: InquiryKind,
    lines: Sequence[PricedLine],
    rules: SalesConfig,
    agreement_rate: AgreementRate,
) -> frozenset[str]:
    """Почему версии нужно утверждение (§4); пусто — «Отправить» ведёт сразу в «Отправлено».

    Группа — всегда, пока отель не снял `group_price_needs_approval`. Любой версии — скидка,
    бесплатных номеров больше правила отеля (правила нет — любой бесплатный) и тариф ниже
    действующего договора клиента. Цены залов и позиций из настройки — с залами (#1518).
    """
    reasons: set[str] = set()
    if kind is InquiryKind.GROUP and rules.group_price_needs_approval:
        reasons.add(REASON_GROUP)
    for line in lines:
        if line.discount > 0:
            reasons.add(REASON_DISCOUNT)
        if line.kind is not QuoteLineKind.ROOM:
            continue
        assert line.rooms is not None and line.comp_rooms is not None
        assert line.room_type is not None and line.check_in is not None
        if line.comp_rooms > (comp_rooms_hint(rules, line.rooms) or 0):
            reasons.add(REASON_COMP_ROOMS)
        rate = agreement_rate(line.room_type, line.check_in)
        if line.price is not None and rate is not None and line.price < rate:
            reasons.add(REASON_BELOW_AGREEMENT)
    return frozenset(reasons)


def money_text(value: Decimal | None) -> str:
    """«1 250 000» — целые с пробелом-разделителем; без цены — «—»."""
    if value is None:
        return "—"
    whole = value.quantize(_WHOLE, rounding=ROUND_HALF_UP)
    return f"{whole:,.0f}".replace(",", " ")


def describe_line(line: PricedLine) -> str:
    """Строка версии одной фразой — для «Что изменилось»."""
    price = money_text(line.price)
    discount = f", скидка {money_text(line.discount)}" if line.discount else ""
    if line.kind is QuoteLineKind.ROOM:
        assert line.check_in is not None and line.check_out is not None
        comp = f", бесплатных {line.comp_rooms}" if line.comp_rooms else ""
        return (
            f"{line.room_type}: {line.rooms} ном. × {_nights(line)} ноч."
            f" ({line.check_in:%d.%m}–{line.check_out:%d.%m}), {price}{comp}{discount}"
        )
    unit = "%" if _is_charge(line) else ""
    return f"{line.title}: {line.quantity} × {price}{unit}{discount}"


class QuoteSnapshot(Protocol):
    """Что сравнивается у двух версий."""

    @property
    def valid_until(self) -> date: ...
    @property
    def payment_terms(self) -> str | None: ...
    @property
    def cancellation_terms(self) -> str | None: ...
    @property
    def total(self) -> Decimal: ...


def diff_quotes(
    old: QuoteSnapshot,
    old_lines: Sequence[PricedLine],
    new: QuoteSnapshot,
    new_lines: Sequence[PricedLine],
) -> list[QuoteChange]:
    """«Что изменилось против версии {v}»: строки по порядку, срок, условия, итог."""
    changes: list[QuoteChange] = []
    for index in range(max(len(old_lines), len(new_lines))):
        before = describe_line(old_lines[index]) if index < len(old_lines) else None
        after = describe_line(new_lines[index]) if index < len(new_lines) else None
        if before != after:
            changes.append(QuoteChange(field=f"line:{index + 1}", before=before, after=after))
    pairs = (
        ("valid_until", f"{old.valid_until:%d.%m.%Y}", f"{new.valid_until:%d.%m.%Y}"),
        ("payment_terms", old.payment_terms, new.payment_terms),
        ("cancellation_terms", old.cancellation_terms, new.cancellation_terms),
        ("total", money_text(old.total), money_text(new.total)),
    )
    changes.extend(
        QuoteChange(field=field, before=before, after=after)
        for field, before, after in pairs
        if before != after
    )
    return changes
