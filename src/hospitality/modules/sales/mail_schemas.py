"""Схемы границы переписки «Продаж» (spec 0098 §7, spec 0100 §3): письмо менеджера, строка
ленты, перенос, состояние ящика. Тема и текст — расшифрованные: схему отдают только тем, кто
видит отдел запроса; в логи она не пишется."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Final

from pydantic import BaseModel, ConfigDict, Field, field_validator

from hospitality.modules.sales.mail_models import (
    AttachmentState,
    DeliveryState,
    MessageChannel,
    MessageDirection,
)
from hospitality.platform.sales_access import SalesDepartment
from hospitality.shared.ports.mailbox import MAX_SUBJECT_LENGTH, normalize_address

MAX_RECIPIENTS: Final = 20
# Письмо менеджера — не выгрузка: 20 тысяч знаков — десять страниц.
MAX_DRAFT_TEXT: Final = 20_000


def _addresses(values: list[str]) -> list[str]:
    return list(dict.fromkeys(normalize_address(value) for value in values if value.strip()))


class MailDraft(BaseModel):
    """«Отправить» из карточки: кому, копия, тема, текст. Отвечает в цепочку последнего письма
    клиента в ящике отдела; писем нет — новое письмо."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    to: list[str] = Field(min_length=1, max_length=MAX_RECIPIENTS)
    cc: list[str] = Field(default_factory=list, max_length=MAX_RECIPIENTS)
    subject: str = Field(min_length=1, max_length=MAX_SUBJECT_LENGTH)
    text: str = Field(min_length=1, max_length=MAX_DRAFT_TEXT)

    @field_validator("to", "cc")
    @classmethod
    def _normalized(cls, value: list[str]) -> list[str]:
        return _addresses(value)

    @field_validator("to")
    @classmethod
    def _someone(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("at least one recipient is required")
        return value


class InboxInquiry(BaseModel):
    """«Создать запрос» из письма: суть (пусто — тема письма) и, если менеджер выбрал,
    заказчик с контактным лицом."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    summary: str | None = Field(default=None, max_length=500)
    client_id: uuid.UUID | None = None
    contact_id: uuid.UUID | None = None


class AttachmentRead(BaseModel):
    file_id: uuid.UUID | None
    name: str | None
    state: AttachmentState


class MessageRead(BaseModel):
    """Строка ленты. У исходящего — исход доставки; `anonymized` — тема, текст и адреса
    ушли со сроком хранения или стиранием."""

    id: uuid.UUID
    inquiry_id: uuid.UUID | None
    department: SalesDepartment
    channel: MessageChannel
    direction: MessageDirection
    mailbox: str
    from_address: str | None
    to_addresses: list[str]
    cc_addresses: list[str]
    subject: str | None
    text: str | None
    attachments: list[AttachmentRead]
    occurred_at: datetime
    delivery: DeliveryState | None
    delivered_at: datetime | None
    dismissed_at: datetime | None
    created_by_user_id: uuid.UUID | None
    anonymized: bool


class MoveRead(BaseModel):
    """«Перенесено {кем, когда}»: откуда и куда (`None` — «Входящие без запроса»)."""

    id: uuid.UUID
    message_id: uuid.UUID
    from_inquiry_id: uuid.UUID | None
    from_number: int | None
    to_inquiry_id: uuid.UUID | None
    to_number: int | None
    by_user_id: uuid.UUID
    on_behalf_of_user_id: uuid.UUID | None
    created_at: datetime


class MailboxStatus(BaseModel):
    """Ящик отдела глазами раздела: когда читался; `silent_since` — молчит дольше
    `mailbox_silence_minutes` с этого времени (плашка «Почта не читается с …»)."""

    department: SalesDepartment
    address: str
    last_synced_at: datetime | None
    silent_since: datetime | None


class InquiryMail(BaseModel):
    """Переписка карточки: письма запроса, переносы в него и из него, ящик отдела (`None` —
    не настроен: «Отправить» нет) и время первого ответа."""

    messages: list[MessageRead]
    moves: list[MoveRead]
    mailbox: MailboxStatus | None
    first_reply_at: datetime | None
