"""Отчёт о рынке (spec 0100 §8, #1525): «Загрузить отчёт о рынке» и блок «Отель и рынок».

Файл загружает руководитель отдела номеров — полномочие `settings` в отделе `rooms`
(spec 0108 §3), иначе 403 ERR-SALES-006. Разбирает его адаптер порта `MarketReportPort`;
не разобран — 422 ERR-SALES-060 с причиной для менеджера, ничего не записано. Хранятся числа,
файл — нет: байты живут до конца запроса; модели числа не уходят. Блок показывает снимок,
период которого кончается в месяце обзора, — с самым поздним концом, при равных — последний
загруженный; нет такого — блока нет.
Выключатель `ENABLE_SALES_MARKET_REPORT`: выключен — загрузка 404 ERR-SALES-001, блока нет.
"""

from __future__ import annotations

from datetime import date
from typing import Final

from sqlalchemy import select

from hospitality.modules.sales.access import not_found, require, sales_config
from hospitality.modules.sales.market_models import SalesMarketReport
from hospitality.modules.sales.overview_schemas import MarketReportRead
from hospitality.modules.sales.schemas import SalesActor
from hospitality.platform.sales_access import SalesDepartment, SalesPermission
from hospitality.shared.config import get_settings
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_sales_market_report
from hospitality.shared.ports.market_report import (
    MarketReportFormatError,
    get_market_report_reader,
)

logger = get_logger(module=__name__)

ERR_SALES_MARKET_REPORT_UNREADABLE: Final = "ERR-SALES-060"
# Отчёт о рынке — про номера: другого отдела у блока нет.
MARKET_DEPARTMENT: Final = SalesDepartment.ROOMS


def market_report_enabled() -> bool:
    return get_settings().enable_sales_market_report


def can_upload_market_report(actor: SalesActor) -> bool:
    """Форма «Загрузить отчёт о рынке» — тому, кто вправе загрузить (как `upload_market_report`)."""
    return market_report_enabled() and actor.can(SalesPermission.SETTINGS, MARKET_DEPARTMENT)


async def upload_market_report(actor: SalesActor, data: bytes) -> MarketReportRead:
    """Разобрать файл и записать снимок; файл не хранится."""
    if not market_report_enabled():
        raise not_found("Market report")
    await sales_config(actor)
    behalf = require(actor, SalesPermission.SETTINGS, MARKET_DEPARTMENT)
    reader = get_market_report_reader()
    try:
        snapshot = reader.read_report(data)
    except MarketReportFormatError as error:
        record_sales_market_report("unreadable")
        logger.info(
            "sales.market_report_unreadable",
            error_code=ERR_SALES_MARKET_REPORT_UNREADABLE,
            backend=reader.backend,
            actor_user_id=str(actor.user_id),
        )
        # Причина — текст адаптера из его же имён колонок, без ввода из файла: кабинет
        # показывает её менеджеру; в лог `details` не уходят.
        raise AppError(
            code=ERR_SALES_MARKET_REPORT_UNREADABLE,
            message="Market report is not readable",
            status_code=422,
            details=[{"reason": str(error)}],
        ) from None
    async with session_scope() as session:
        row = SalesMarketReport(
            period_start=snapshot.period_start,
            period_end=snapshot.period_end,
            currency=snapshot.currency,
            hotel_occupancy=snapshot.hotel.occupancy,
            hotel_adr=snapshot.hotel.adr,
            hotel_revpar=snapshot.hotel.revpar,
            market_occupancy=snapshot.market.occupancy,
            market_adr=snapshot.market.adr,
            market_revpar=snapshot.market.revpar,
            occupancy_index=snapshot.occupancy_index,
            adr_index=snapshot.adr_index,
            revpar_index=snapshot.revpar_index,
            backend=reader.backend,
        )
        session.add(row)
        await session.flush()
        read = MarketReportRead.model_validate(row)
    record_sales_market_report("stored")
    logger.info(
        "sales.market_report_uploaded",
        period_start=read.period_start.isoformat(),
        period_end=read.period_end.isoformat(),
        backend=read.backend,
        actor_user_id=str(actor.user_id),
        on_behalf_of_user_id=str(behalf) if behalf is not None else None,
    )
    return read


async def month_market_report(
    actor: SalesActor, department: SalesDepartment, month: date
) -> MarketReportRead | None:
    """Снимок для блока «Отель и рынок» обзора отдела номеров за месяц `month` (1-е число).

    Тот, кто видит обзор (`finance` в отделе), видит и блок; выключатель выключен, отдел не тот
    или отчёта за месяц нет — None.
    """
    if not market_report_enabled() or department is not MARKET_DEPARTMENT:
        return None
    await sales_config(actor)
    require(actor, SalesPermission.FINANCE, department)
    start = month.replace(day=1)
    end = date(start.year + start.month // 12, start.month % 12 + 1, 1)
    async with session_scope() as session:
        row = await session.scalar(
            select(SalesMarketReport)
            .where(SalesMarketReport.period_end >= start, SalesMarketReport.period_end < end)
            .order_by(
                SalesMarketReport.period_end.desc(),
                SalesMarketReport.uploaded_at.desc(),
                SalesMarketReport.id,
            )
            .limit(1)
        )
        return None if row is None else MarketReportRead.model_validate(row)
