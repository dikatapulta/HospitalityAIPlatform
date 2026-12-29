"""Маршруты приёма отчётов Opera для «Продаж» (spec 0100 §2, ADR-004 транспорт «а»).

`POST /integrations/pms/{tenant_slug}/opera-availability-by-type` — наличие по категориям,
`POST /integrations/pms/{tenant_slug}/opera-blocks` — блоки групп,
`POST /integrations/pms/{tenant_slug}/opera-production` — выручка по источникам. Шлют их задачи
планировщика Windows на компьютере отеля тем же токеном загрузки (рунбук
`docs/runbooks/opera-report-upload.md`, раздел «Отчёты для продаж»). Путь — общий с файлами
`router.py` (`_accept`): токен → частота → приём у отеля включён → размер → разбор, коды
`ERR-PMS-001…005`; счётчик частоты и метрика — свои у каждого файла.

Сверх общего пути — раздел «Продажи» у отеля включён (`TenantConfig.sales_enabled`): иначе тот же
409 `ERR-PMS-005`, файл не сохранён. Проверка — перед разбором: на копии отеля раздел выключен
флагом, и файл, присланный раньше времени, не ложится в базу. Ответ —
`{"accepted": true, "rows": N}` (строк данных файла) или повтор `{"accepted": false,
"duplicate": true}`.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Annotated, Final

from fastapi import APIRouter, Header, Request

from hospitality.integrations.pms.opera_report.adapter import (
    OperaReportPmsAdapter,
    UploadResult,
)
from hospitality.integrations.pms.opera_report.router import (
    _ERROR_RESPONSES,
    ERR_PMS_UPLOAD_DISABLED,
    UploadAck,
    _accept,
    _Feed,
)
from hospitality.integrations.pms.opera_report.sales_models import SalesReport
from hospitality.platform.config import load_tenant_config
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_pms_sales_report_upload

logger = get_logger(module=__name__)

_TYPE_AVAILABILITY: Final = _Feed(
    "availability_by_type",
    "pms_type_availability_upload",
    partial(record_pms_sales_report_upload, SalesReport.AVAILABILITY_BY_TYPE.value),
    "the room-type availability",
)
_BLOCKS: Final = _Feed(
    "blocks",
    "pms_blocks_upload",
    partial(record_pms_sales_report_upload, SalesReport.BLOCKS.value),
    "the blocks",
)
_PRODUCTION: Final = _Feed(
    "production",
    "pms_production_upload",
    partial(record_pms_sales_report_upload, SalesReport.PRODUCTION.value),
    "the production figures",
)


def build_sales_upload_router(adapter: OperaReportPmsAdapter) -> APIRouter:
    """Маршруты отчётов «Продаж», привязанные к адаптеру процесса; монтирует composition root."""
    router = APIRouter(prefix="/integrations/pms", tags=["pms"])

    @router.post(
        "/{tenant_slug}/opera-availability-by-type",
        response_model=UploadAck,
        response_model_exclude_none=True,
        summary="Приём отчёта Opera «наличие по категориям номеров»",
        responses=_ERROR_RESPONSES,
    )
    async def upload_opera_availability_by_type(
        tenant_slug: str,
        request: Request,
        authorization: Annotated[str | None, Header()] = None,
    ) -> UploadAck:
        accept = _sales_accept(adapter, _TYPE_AVAILABILITY, SalesReport.AVAILABILITY_BY_TYPE)
        return _ack(await _accept(_TYPE_AVAILABILITY, accept, tenant_slug, request, authorization))

    @router.post(
        "/{tenant_slug}/opera-blocks",
        response_model=UploadAck,
        response_model_exclude_none=True,
        summary="Приём отчёта Opera «блоки групп»",
        responses=_ERROR_RESPONSES,
    )
    async def upload_opera_blocks(
        tenant_slug: str,
        request: Request,
        authorization: Annotated[str | None, Header()] = None,
    ) -> UploadAck:
        accept = _sales_accept(adapter, _BLOCKS, SalesReport.BLOCKS)
        return _ack(await _accept(_BLOCKS, accept, tenant_slug, request, authorization))

    @router.post(
        "/{tenant_slug}/opera-production",
        response_model=UploadAck,
        response_model_exclude_none=True,
        summary="Приём отчёта Opera «выручка по источникам»",
        responses=_ERROR_RESPONSES,
    )
    async def upload_opera_production(
        tenant_slug: str,
        request: Request,
        authorization: Annotated[str | None, Header()] = None,
    ) -> UploadAck:
        accept = _sales_accept(adapter, _PRODUCTION, SalesReport.PRODUCTION)
        return _ack(await _accept(_PRODUCTION, accept, tenant_slug, request, authorization))

    return router


def _ack(result: UploadResult) -> UploadAck:
    if not result.accepted:
        return UploadAck(accepted=False, duplicate=True)
    return UploadAck(accepted=True, rows=result.rows)


def _sales_accept(
    adapter: OperaReportPmsAdapter, feed: _Feed, report: SalesReport
) -> Callable[[uuid.UUID, bytes], Awaitable[UploadResult]]:
    """Приём файла для `_accept`: сначала раздел «Продажи» включён, затем разбор и запись."""

    async def accept(tenant_id: uuid.UUID, body: bytes) -> UploadResult:
        await _require_sales_enabled(feed, tenant_id)
        return await adapter.accept_sales_report(tenant_id, report, body)

    return accept


async def _require_sales_enabled(feed: _Feed, tenant_id: uuid.UUID) -> None:
    # Конфиг уже прочитан общим путём (`pms_source: opera_report`): он есть и разбирается.
    async with platform_session_scope() as session:
        config = await load_tenant_config(session, tenant_id)
    if config.sales_enabled:
        return
    feed.record("disabled")
    logger.info("pms_report_upload_disabled", error_code=ERR_PMS_UPLOAD_DISABLED, feed=feed.name)
    raise AppError(
        code=ERR_PMS_UPLOAD_DISABLED,
        message="The token works, but the hotel has not switched on the sales section yet; "
        "the file was not stored",
        status_code=409,
    )
