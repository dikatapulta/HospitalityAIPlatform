"""Схемы вебхука WhatsApp Cloud API (spec 0102 §3, R-6: Pydantic на границе).

Разбирается только то, что канал ведёт: входящие сообщения и статусы исходящих в
поле `messages`. Лишние ключи игнорируются — Meta добавляет поля без смены версии, и
падать на них значило бы терять сообщения гостей. Подпись тела проверена до разбора
(`router.py`).
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class _Payload(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


class WhatsAppText(_Payload):
    body: str


class WhatsAppButtonReply(_Payload):
    id: str
    title: str = ""


class WhatsAppInteractive(_Payload):
    type: str
    button_reply: WhatsAppButtonReply | None = None


class WhatsAppContext(_Payload):
    """Сообщение, на которое ответил гость (под ним была нажатая кнопка)."""

    id: str | None = None


class WhatsAppInboundMessage(_Payload):
    """Входящее сообщение. `from_` — `wa_id` гостя, его номер телефона: ПД (spec 0102 §3.3)."""

    from_: str = Field(alias="from")
    id: str
    timestamp: str
    type: str
    text: WhatsAppText | None = None
    interactive: WhatsAppInteractive | None = None
    context: WhatsAppContext | None = None


class WhatsAppStatusError(_Payload):
    code: int | None = None
    title: str | None = None


class WhatsAppPricing(_Payload):
    billable: bool | None = None
    category: str | None = None


class WhatsAppStatus(_Payload):
    """Статус исходящего: sent / delivered / read / failed, с тарифом Meta (§4.4)."""

    id: str
    status: str
    pricing: WhatsAppPricing | None = None
    errors: list[WhatsAppStatusError] = Field(default_factory=list)


class WhatsAppMetadata(_Payload):
    phone_number_id: str


class WhatsAppValue(_Payload):
    metadata: WhatsAppMetadata | None = None
    messages: list[WhatsAppInboundMessage] = Field(default_factory=list)
    statuses: list[WhatsAppStatus] = Field(default_factory=list)


class WhatsAppChange(_Payload):
    field: str
    value: WhatsAppValue


class WhatsAppEntry(_Payload):
    changes: list[WhatsAppChange] = Field(default_factory=list)


class WhatsAppWebhook(_Payload):
    object: str = ""
    entry: list[WhatsAppEntry] = Field(default_factory=list)


class WhatsAppWebhookAck(BaseModel):
    """Ответ вебхуку: 200 — Meta не повторяет доставку."""

    ok: bool = True
