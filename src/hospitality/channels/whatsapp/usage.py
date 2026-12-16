"""Строка расходов WhatsApp для копии утренней сводки основателю (spec 0102 §4.4).

Месяц — календарный по UTC: так Meta считает бесплатные сообщения и счёт. «Платных» —
по `pricing.billable` из статусов Meta, а не по нашей догадке о тарифе.
"""

from __future__ import annotations

from datetime import UTC, datetime

from hospitality.channels.whatsapp.store import SentCounts, sent_counts_since


def month_start(now: datetime) -> datetime:
    return now.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def usage_line(counts: SentCounts) -> str:
    return (
        f"💬 WhatsApp с начала месяца: отправлено {counts.sent}, "
        f"платных по Meta {counts.billable}, из них шаблонов {counts.billable_templates}."
    )


async def month_usage_line(now: datetime) -> str:
    """Строка копии; зовётся внутри `tenant_context` отеля."""
    return usage_line(await sent_counts_since(month_start(now)))
