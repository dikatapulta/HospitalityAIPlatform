"""Свежесть отчётов Opera для «Продаж»: метрика возраста и алерт молчания (spec 0100 §2).

Три отчёта планировщика Opera — наличие по категориям, блоки групп и выручка по источникам —
модуль читает через порт PMS (`fetch_availability_by_type`, `fetch_blocks`, `fetch_production`).
Смотрит их только у отеля, где включён раздел и приём Opera (`sales_enabled`,
`pms_source: opera_report`); тем же правилом экраны решают, показывать ли данные Opera
(`opera_port`), а порог молчания — считать ли их устаревшими (`report_is_stale`).

- Возраст последнего принятого отчёта каждого вида — gauge `sales_pms_report_age_seconds`
  (обновлятор scrape, подключает `app.py`).
- Отчёт не приходит дольше `TenantConfig.sales.pms_report_silence_minutes` (выручка приходит
  раз в сутки — `pms_production_silence_minutes`) — один алерт команде на эпизод (ERR-SALES-080),
  свежий отчёт эпизод закрывает. Отчёт, который ещё ни разу не приходил, — не молчание: IT отеля
  его ещё не настроил, а раздел показывает «нет данных».
  Шаг воркера — `watch_pms_reports`, раз в интервал сверки PMS; сбой одного отеля не
  останавливает остальных.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Final

import structlog
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from hospitality.modules.sales.pms_report_models import PmsReport, SalesPmsReportState
from hospitality.modules.sales.pms_schemas import PmsReportState
from hospitality.platform.config import TenantConfig, list_configured_tenant_ids, load_tenant_config
from hospitality.platform.sales_config import SalesConfig
from hospitality.shared.alerting import NO_CORRELATION_ID, AlertSender, format_alert
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import set_sales_pms_report_ages
from hospitality.shared.ports.pms import PmsPort, pms_or_none
from hospitality.shared.tenancy import tenant_context

logger = get_logger(module=__name__)

# Код каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_SALES_PMS_REPORT_SILENT: Final = "ERR-SALES-080"
REPORT_LABELS: Final[dict[PmsReport, str]] = {
    PmsReport.AVAILABILITY_BY_TYPE: "наличие по категориям",
    PmsReport.BLOCKS: "блоки групп",
    PmsReport.PRODUCTION: "выручка по источникам",
}


def opera_port(config: TenantConfig) -> PmsPort | None:
    """Порт PMS, когда отель принимает отчёты Opera; иначе None — и данных Opera на экране нет:
    последний файл отеля, который приём выключил, с каждым днём врёт сильнее."""
    return pms_or_none() if config.pms_source == "opera_report" else None


def report_is_stale(report: PmsReport, taken_at: datetime, rules: SalesConfig) -> bool:
    """Последний отчёт старше порога молчания: экран показывает его с предупреждением."""
    minutes = (
        rules.pms_production_silence_minutes
        if report is PmsReport.PRODUCTION
        else rules.pms_report_silence_minutes
    )
    return utc_now() - taken_at > timedelta(minutes=minutes)


def report_state(
    report: PmsReport, taken_at: datetime, rules: SalesConfig, pms: PmsPort
) -> PmsReportState:
    """Подпись данных Opera на экране: когда приняты, не устарели ли, не учебные ли."""
    return PmsReportState(
        taken_at=taken_at,
        stale=report_is_stale(report, taken_at, rules),
        training=pms.backend == "fake",
    )


async def watch_pms_reports(*, alert_sender: AlertSender | None = None) -> int:
    """Проход сторожа по отелям с разделом и Opera; вернуть число новых эпизодов молчания.

    `alert_sender` — тракт алертов команды; None — алерты не настроены, только логи.
    """
    pms = pms_or_none()
    if pms is None:
        return 0
    with structlog.contextvars.bound_contextvars(correlation_id=uuid.uuid4().hex):
        async with platform_session_scope() as session:
            tenant_ids = await list_configured_tenant_ids(session)
        opened = 0
        for tenant_id in tenant_ids:
            config = await _watched_config(tenant_id)
            if config is None:
                continue
            with (
                tenant_context(tenant_id),
                structlog.contextvars.bound_contextvars(tenant_id=str(tenant_id)),
            ):
                for report in PmsReport:
                    try:
                        opened += await _watch(pms, tenant_id, report, config, alert_sender)
                    except Exception:
                        # Мигнула база или порт: остальные отчёты и отели проверяются дальше.
                        logger.error(
                            "sales.pms_report_watch_failed",
                            error_code=ERR_SALES_PMS_REPORT_SILENT,
                            report=report.value,
                            exc_info=True,
                        )
        return opened


async def refresh_pms_report_age_metrics() -> None:
    """Секунды с последнего принятого отчёта каждого вида — в `/metrics` (обновлятор scrape)."""
    pms = pms_or_none()
    if pms is None:
        return
    async with platform_session_scope() as session:
        tenant_ids = await list_configured_tenant_ids(session)
    now = utc_now()
    ages: dict[tuple[str, str], float] = {}
    for tenant_id in tenant_ids:
        if await _watched_config(tenant_id) is None:
            continue
        with tenant_context(tenant_id):
            for report in PmsReport:
                taken_at = await _taken_at(pms, tenant_id, report)
                if taken_at is not None:
                    ages[(str(tenant_id), report.value)] = (now - taken_at).total_seconds()
    set_sales_pms_report_ages(ages)


async def _watched_config(tenant_id: uuid.UUID) -> TenantConfig | None:
    """Конфиг отеля с разделом и приёмом Opera; иначе или конфиг не читается — None."""
    try:
        async with platform_session_scope() as session:
            config = await load_tenant_config(session, tenant_id)
    except AppError as error:
        logger.warning(
            "sales.pms_report_config_unavailable", error_code=error.code, tenant_id=str(tenant_id)
        )
        return None
    return config if config.sales_enabled and config.pms_source == "opera_report" else None


async def _taken_at(pms: PmsPort, tenant_id: uuid.UUID, report: PmsReport) -> datetime | None:
    if report is PmsReport.AVAILABILITY_BY_TYPE:
        availability = await pms.fetch_availability_by_type(tenant_id)
        return availability.taken_at if availability is not None else None
    if report is PmsReport.PRODUCTION:
        production = await pms.fetch_production(tenant_id)
        return production.taken_at if production is not None else None
    blocks = await pms.fetch_blocks(tenant_id)
    return blocks.taken_at if blocks is not None else None


async def _watch(
    pms: PmsPort,
    tenant_id: uuid.UUID,
    report: PmsReport,
    config: TenantConfig,
    alert_sender: AlertSender | None,
) -> int:
    """Эпизод молчания одного отчёта: 1 — эпизод открыт сейчас и назван команде."""
    taken_at = await _taken_at(pms, tenant_id, report)
    if taken_at is None:
        return 0  # ещё не приходил: «нет данных», а не молчание
    now = utc_now()
    silent = report_is_stale(report, taken_at, config.sales)
    async with session_scope() as session:
        if silent:
            await session.execute(
                insert(SalesPmsReportState)
                .values(tenant_id=tenant_id, report=report.value)
                .on_conflict_do_nothing()
            )
        state = await session.scalar(
            select(SalesPmsReportState)
            .where(SalesPmsReportState.report == report.value)
            .with_for_update()
        )
        if state is None or (state.silence_alerted_at is not None) == silent:
            return 0  # свежий без эпизода или эпизод уже назван
        state.silence_alerted_at = now if silent else None
    if not silent:
        logger.info("sales.pms_report_fresh_again", report=report.value)
        return 0
    await _alert(tenant_id, report, now - taken_at, alert_sender)
    return 1


async def _alert(
    tenant_id: uuid.UUID, report: PmsReport, age: timedelta, alert_sender: AlertSender | None
) -> None:
    hours = int(age.total_seconds() // 3600)
    logger.warning(
        "sales.pms_report_silent",
        error_code=ERR_SALES_PMS_REPORT_SILENT,
        report=report.value,
        silent_hours=hours,
    )
    if alert_sender is None:
        return
    settings = get_settings()
    correlation_id = structlog.contextvars.get_contextvars().get("correlation_id")
    text = format_alert(
        error_code=ERR_SALES_PMS_REPORT_SILENT,
        title=f"Отчёт Opera «{REPORT_LABELS[report]}» не приходит {hours} ч",
        detail="«Продажи» видят прежние данные Opera; проверьте задачу выгрузки "
        "на компьютере отеля",
        environment=settings.sentry_environment,
        runbook_url=settings.alert_runbook_url,
        emoji="🔴",
        tenant=str(tenant_id),
        correlation_id=str(correlation_id or NO_CORRELATION_ID),
    )
    try:
        await alert_sender(text)
    except Exception:
        logger.error(
            "sales.pms_report_alert_failed", error_code=ERR_SALES_PMS_REPORT_SILENT, exc_info=True
        )
