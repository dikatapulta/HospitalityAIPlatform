"""Использование × тариф = строки ведомости (spec 0097 §2.3, ADR-029). Чистые функции.

Строка есть, только если её цена больше нуля: тариф без платы за проживания не печатает
строку «0 × 0». Доллары расхода округляются до центов до умножения — как в бумажном счёте:
«12,35 $ × 500» совпадает с суммой строки при проверке калькулятором.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Final

from hospitality.modules.billing.schemas import BillingPlanCreate, StatementLine, UsageCounts

ROOMS_LABEL: Final = "Номерной фонд, номеров"
EXTRA_STAYS_LABEL: Final = "Проживания сверх включённых"
EXTRA_LLM_LABEL: Final = "Расход на модель сверх включённого, $"

_CENT: Final = Decimal("0.01")


def to_cents(value: Decimal) -> Decimal:
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def price_usage(plan: BillingPlanCreate, usage: UsageCounts) -> list[StatementLine]:
    """Строки ведомости в порядке §2.3: номерной фонд, проживания, расход на модель."""
    lines: list[StatementLine] = []
    if plan.price_per_room > 0:
        lines.append(_line(ROOMS_LABEL, Decimal(plan.room_count), plan.price_per_room))
    if plan.price_per_stay > 0:
        extra_stays = max(0, usage.stays - plan.included_stays)
        lines.append(_line(EXTRA_STAYS_LABEL, Decimal(extra_stays), plan.price_per_stay))
    if plan.price_per_extra_llm_usd > 0:
        extra_usd = to_cents(max(Decimal(0), usage.llm_usd - plan.included_llm_usd))
        lines.append(_line(EXTRA_LLM_LABEL, extra_usd, plan.price_per_extra_llm_usd))
    return lines


def total_of(lines: list[StatementLine]) -> Decimal:
    """Итог ведомости — сумма уже округлённых строк, а не округлённая сумма точных."""
    return sum((line.amount for line in lines), Decimal("0.00"))


def _line(label: str, quantity: Decimal, unit_price: Decimal) -> StatementLine:
    return StatementLine(
        label=label,
        quantity=quantity,
        unit_price=to_cents(unit_price),
        amount=to_cents(quantity * unit_price),
    )
