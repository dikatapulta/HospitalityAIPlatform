"""Доменные события модуля sales (spec 0098, P-6) — копия канона `platform/events.py`.

Публикуемый контракт: сроки и задачи (#1514), подписчик витрины (#1513) и обзор подписываются
на них, а не вызывают `service.py`. В событиях только id, виды и статусы — без имён, сути
запроса и сумм: outbox живёт дольше и шире, чем строка раздела (ПД — PII_REGISTRY).
"""

from __future__ import annotations

import uuid
from typing import ClassVar

from hospitality.modules.sales.models import (
    InquiryKind,
    InquirySource,
    InquiryStatus,
    PaymentKind,
)
from hospitality.modules.sales.money_models import ReceiptDirection, ReceiptSource
from hospitality.modules.sales.quote_models import QuoteStatus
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


class SalesQuoteStatusChanged(DomainEvent):
    """Факт «версия предложения сменила статус» (spec 0106 §7): без имён, условий и сумм.

    `expired` — подписчик задач (#1514) ставит менеджеру «Срок предложения по П-{n} истёк»;
    `accepted` — вехи оплаты от принятой версии (spec 0107 §3, Н-3)."""

    event_name: ClassVar[str] = "sales_quote.status_changed"

    quote_id: uuid.UUID
    inquiry_id: uuid.UUID
    version: int
    from_status: QuoteStatus | None
    to_status: QuoteStatus


class SalesReceiptRecorded(DomainEvent):
    """Факт «записано поступление» (spec 0107 §4): «Получена информация об оплате» — не оплата.

    Подписчик задач (#1514) ставит задачу менеджеру запроса (нет запроса — руководителю
    отдела); `closed_inquiry` — «Оплата по закрытому запросу»: задача ещё и руководителю. Без
    плательщика, назначения и суммы."""

    event_name: ClassVar[str] = "sales_receipt.recorded"

    receipt_id: uuid.UUID
    inquiry_id: uuid.UUID | None
    direction: ReceiptDirection
    source: ReceiptSource
    closed_inquiry: bool = False


class SalesPaymentConfirmed(DomainEvent):
    """Факт «человек подтвердил оплату по вехе» — одно событие на веху подтверждения; обзор
    («Получено денег», #1514) пересчитывает свой показатель. Без сумм и плательщика."""

    event_name: ClassVar[str] = "sales_payment.confirmed"

    payment_id: uuid.UUID
    inquiry_id: uuid.UUID
    kind: PaymentKind
    receipt_id: uuid.UUID


class SalesMailQueued(DomainEvent):
    """Факт «менеджер отправил письмо» (spec 0100 §3): доставку ведёт подписчик воркера через
    outbox (ADR-016) — сеть вне транзакции, повтор — тем же ключом, второго письма нет (P-8).
    Без адресов, темы и текста."""

    event_name: ClassVar[str] = "sales_mail.queued"

    message_id: uuid.UUID
    inquiry_id: uuid.UUID


class SalesMailReceived(DomainEvent):
    """Факт «письмо клиента легло в ленту запроса» (spec 0098 §7): подписчик задач (#1514)
    может поставить «ответить»; письмо во «Входящих без запроса» события не даёт. Без адресов,
    темы и текста."""

    event_name: ClassVar[str] = "sales_mail.received"

    message_id: uuid.UUID
    inquiry_id: uuid.UUID
