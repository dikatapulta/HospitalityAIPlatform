"""Адаптеры порта отчёта о рынке (spec 0100 §8, ADR-007) и выбор адаптера."""

from __future__ import annotations

from hospitality.integrations.market_report.fake import FakeMarketReportAdapter
from hospitality.shared.ports.market_report import MarketReportPort

__all__ = ["FakeMarketReportAdapter", "build_market_report_reader"]


def build_market_report_reader() -> MarketReportPort:
    """Адаптер процесса — зовёт только composition root.

    Пока адаптер один — Fake. Адаптер файла STR (#1525 п. 3, по образцу отчёта) добавит
    переменную `MARKET_REPORT_BACKEND` и выбор по ней.
    """
    return FakeMarketReportAdapter()
