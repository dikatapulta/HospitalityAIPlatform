"""Схемы границ ссылки на оплату вехи и возврата по ней (spec 0100 §6, #1528).

Состояние ссылки считается из журнала `payments` — своей таблицы у раздела нет: оплата — это
поступление (`money_models.SalesReceipt`), возврат — веха возврата и поступление «из».
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from hospitality.modules.sales.money_schemas import Amount


class LinkState(enum.StrEnum):
    """Что со ссылкой глазами менеджера."""

    ACTIVE = "active"  # по ней ещё можно заплатить
    PAID = "paid"
    DECLINED = "declined"  # банк отказал или клиент отменил
    EXPIRED = "expired"
    REVOKED = "revoked"
    FAILED = "failed"  # провайдер ссылку не выдал


class PaymentLinkRead(BaseModel):
    """Ссылка вехи: `url` — пока живая; `revoke_failed` — отозвать просили, а она действует."""

    id: uuid.UUID
    payment_id: uuid.UUID
    state: LinkState
    amount: Decimal
    url: str | None
    expires_at: datetime | None
    changed_at: datetime | None
    revoke_failed: bool


class MilestoneLinks(BaseModel):
    """Ссылки одной вехи, старые первыми, и можно ли выпустить новую."""

    can_issue: bool
    links: list[PaymentLinkRead]


class LinkRefundCreate(BaseModel):
    """«Вернуть клиенту» по оплаченной ссылке: сколько и по какой записке (spec 0095)."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    amount: Amount
    memo_number: str = Field(min_length=1, max_length=32)


class LinkRefundRetry(BaseModel):
    """«Повторить возврат», который провайдер не подтвердил: ключ — прежний, второй раз
    деньги не уйдут. `refund_id` — веха возврата."""

    model_config = ConfigDict(extra="forbid")

    refund_id: uuid.UUID


LinkRefund = LinkRefundCreate | LinkRefundRetry


class LinkRefundResult(BaseModel):
    """`refunded=False` — веха возврата записана, а провайдер деньги не вернул: «Повторить
    возврат» или вернуть переводом."""

    payment_id: uuid.UUID
    refunded: bool


class PendingLinkRefund(BaseModel):
    refund_id: uuid.UUID
    amount: Decimal


class ReceiptRefunds(BaseModel):
    """Возврат по поступлению от ссылки: сколько ещё можно вернуть и что провайдер не
    подтвердил."""

    refundable: Decimal
    pending: list[PendingLinkRefund]
