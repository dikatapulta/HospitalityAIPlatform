"""Адаптер Opera: приём выгрузок отчётов и снимки из них (spec 0058 §2.4, spec 0101 §3, ADR-004)."""

from __future__ import annotations

from hospitality.integrations.pms.opera_report.adapter import (
    OperaReportPmsAdapter,
    issue_upload_token,
)
from hospitality.integrations.pms.opera_report.arrivals import purge_arrival_contacts
from hospitality.integrations.pms.opera_report.router import build_upload_router

__all__ = [
    "OperaReportPmsAdapter",
    "build_upload_router",
    "issue_upload_token",
    "purge_arrival_contacts",
]
