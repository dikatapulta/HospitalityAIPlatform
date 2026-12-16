"""Доменные события модуля sales (spec 0098, P-6) — копия канона `platform/events.py`.

Публикуемый контракт: сроки и задачи (#1514), подписчик витрины (#1513) и обзор подписываются
на них, а не вызывают `service.py`. В событиях только id, виды и статусы — без имён, сути
запроса и сумм: outbox живёт дольше и шире, чем строка раздела (ПД — PII_REGISTRY).
"""

from __future__ import annotations

import uuid
from typing import ClassVar

from hospitality.modules.sales.models import InquiryKind, InquirySource, InquiryStatus
from hospitality.platform.sales_access import SalesDepartment
from hospitality.shared.events import DomainEvent


class SalesInquiryCreated(DomainEvent):
    """Факт «запрос записан» — в одной транзакции с запросом."""

    event_name: ClassVar[str] = "sales_inquiry.created"

    inquiry_id: uuid.UUID
    number: int
    department: SalesDepartment
    kind: InquiryKind
    source: InquirySource


class SalesInquiryStatusChanged(DomainEvent):
    """Факт «статус запроса изменён»; у отказа — ключ причины, у передачи — заявка."""

    event_name: ClassVar[str] = "sales_inquiry.status_changed"

    inquiry_id: uuid.UUID
    from_status: InquiryStatus
    to_status: InquiryStatus
    lost_reason: str | None = None
    booking_request_id: uuid.UUID | None = None


class SalesMilestoneMarked(DomainEvent):
    """Факт «отметка шага поставлена» (код блока и номер счёта в событие не едут)."""

    event_name: ClassVar[str] = "sales_milestone.marked"

    inquiry_id: uuid.UUID
    key: str
