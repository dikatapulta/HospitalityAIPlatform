"""Скачивание листов «Продаж» для 1С (spec 0100 §5, #1520): «Данные счёта для 1С» принятой версии
и «Строки для акта» запроса. Кнопки — раздел карточки `sales_accounting_view.py`.

Канон — «Скачать PDF» версии (`sales_pages.sales_quote_pdf`): `page_context` с любым уровнем,
отметка доступа (`sales.require_view`), вложением без кэша — в листе реквизиты плательщика
и ФИО гостей. Полномочия и состояние проверяет модуль: нет `transfer_accounting` — 403
ERR-SALES-006, у «Строк для акта» ещё и `export_pd`; чужой отдел — 404; лист не собрать — 409
ERR-SALES-090 / 091. Имя и тип файла — от адаптера направления «продажи» (Excel или Fake).
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Request, Response

from hospitality.modules.sales import api as sales_api
from hospitality.platform.files import attachment_disposition
from hospitality.shared.ports.accounting.core import ExportFile
from hospitality.staff_portal import pages, sales

router = APIRouter(tags=["staff-portal"])


def attachment(exported: ExportFile) -> Response:
    """Файл адаптера вложением без кэша: в нём имена гостей или реквизиты."""
    return Response(
        content=exported.content,
        media_type=exported.content_type,
        headers={
            "Content-Disposition": attachment_disposition(exported.filename),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get(
    "/{tenant_slug}/sales/quotes/{quote_id}/invoice-data",
    summary="«Продажи»: «Данные счёта для 1С» по принятой версии (spec 0100 §5)",
    include_in_schema=False,
)
async def sales_invoice_data(request: Request, tenant_slug: str, quote_id: uuid.UUID) -> Response:
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    await sales.require_view(result)
    actor = await sales.actor_of(result)
    return attachment(await sales_api.export_invoice_data(actor, quote_id))


@router.get(
    "/{tenant_slug}/sales/inquiries/{inquiry_id}/sale-lines",
    summary="«Продажи»: «Строки для акта» после выезда (spec 0100 §5)",
    include_in_schema=False,
)
async def sales_sale_lines(request: Request, tenant_slug: str, inquiry_id: uuid.UUID) -> Response:
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    await sales.require_view(result)
    actor = await sales.actor_of(result)
    return attachment(await sales_api.export_sale_lines(actor, inquiry_id))
