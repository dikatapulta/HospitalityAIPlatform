"""Схемы границ денег запроса (spec 0107): вехи оплаты, поступления, распределения, сводка.

Четыре факта — четыре места: веха — сколько и к какому сроку должен клиент; поступление — какие
деньги обнаружены; распределение — к чему их отнёс человек; подтверждение — кто подтвердил оплату.
Сумма — `Decimal` с двумя знаками, не float.
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Final, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from hospitality.modules.sales.models import PaymentKind
from hospitality.modules.sales.money_models import ReceiptDirection, ReceiptSource, ReceiptState
from hospitality.platform.sales_access import SalesDepartment

Amount = Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=2)]
_BinIin = Annotated[str, Field(pattern=r"^[0-9]{12}$")]
_Reason = Annotated[str, Field(min_length=1, max_length=500)]

RECEIPT_STATE_LABELS: Final[dict[ReceiptState, str]] = {
    ReceiptState.RECEIVED: "Получена информация об оплате",
    ReceiptState.FOREIGN: "Не наша оплата",
    ReceiptState.DUPLICATE: "То же поступление",
}
CLOSED_INQUIRY_LABEL: Final = "Оплата по закрытому запросу"


class PaymentCreate(BaseModel):
    """Веха к получению — предоплата или остаток; возврат — `RefundCreate` с подтверждением."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    kind: PaymentKind
    amount: Amount
    due_date: date
    invoice_number: str | None = Field(default=None, min_length=1, max_length=64)

    @model_validator(mode="after")
    def _not_refund(self) -> Self:
        if self.kind is PaymentKind.REFUND:
            raise ValueError("refund is created with confirmation")
        return self


class PaymentUpdate(BaseModel):
    """Правка вехи менеджером: сумма, срок, номер счёта 1С. Подтверждённое не трогается —
    сумма меньше подтверждённого делает излишек переплатой (§3)."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    amount: Amount | None = None
    due_date: date | None = None
    invoice_number: str | None = Field(default=None, min_length=1, max_length=64)

    @model_validator(mode="after")
    def _no_null_amount_or_due(self) -> Self:
        """Сумму и срок не стирают: явный `null` — 422, а не 500 на NOT NULL."""
        for field in ("amount", "due_date"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self


class RefundCreate(BaseModel):
    """Веха возврата (§4): сколько и к какому сроку вернуть; депозит банкета — номер записки."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    amount: Amount
    due_date: date
    memo_number: str | None = Field(default=None, min_length=1, max_length=32)


class PaymentWaiver(BaseModel):
    """«Продолжить без полной оплаты» — причина обязательна (§4)."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    reason: _Reason


class PaymentRead(BaseModel):
    """Веха глазами сотрудника: «Оплачено {confirmed} из {amount}»; `closed` — оплачена
    полностью подтверждёнными деньгами или решено продолжить без полной оплаты."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    inquiry_id: uuid.UUID
    kind: PaymentKind
    amount: Decimal
    due_date: date
    quote_id: uuid.UUID | None
    invoice_number: str | None
    memo_number: str | None
    waived_at: datetime | None
    waived_by_user_id: uuid.UUID | None
    waive_reason: str | None
    created_by_user_id: uuid.UUID | None
    created_at: datetime
    allocated: Decimal = Decimal(0)
    confirmed: Decimal = Decimal(0)

    @property
    def outstanding(self) -> Decimal:
        return max(self.amount - self.confirmed, Decimal(0))

    @property
    def paid_in_full(self) -> bool:
        return self.confirmed >= self.amount

    @property
    def closed(self) -> bool:
        return self.paid_in_full or self.waived_at is not None


class ReceiptCreate(BaseModel):
    """«Добавить поступление» рукой (§6): дата, сумма, плательщик, основание — номер платёжки;
    из карточки запроса — с `inquiry_id`."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    direction: ReceiptDirection = ReceiptDirection.IN
    received_on: date
    amount: Amount
    payer_name: str | None = Field(default=None, min_length=1, max_length=255)
    payer_bin_iin: _BinIin | None = None
    purpose: str | None = Field(default=None, min_length=1, max_length=500)
    basis: str = Field(min_length=1, max_length=128)
    inquiry_id: uuid.UUID | None = None


class ReceiptIncoming(BaseModel):
    """Строка снимка порта: выгрузки 1С (`read_customer_payments`, spec 0100 §5) или
    уведомления провайдера (`PaymentPort`, §6). `external_id` — номер документа 1С или id
    платежа провайдера: ключ повтора. `payment_id` — веха, по ссылке которой заплатили."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    external_id: str = Field(min_length=1, max_length=128)
    direction: ReceiptDirection = ReceiptDirection.IN
    received_on: date
    amount: Amount
    payer_name: str | None = Field(default=None, max_length=255)
    payer_bin_iin: _BinIin | None = None
    purpose: str | None = Field(default=None, max_length=500)
    payment_id: uuid.UUID | None = None


class IngestResult(BaseModel):
    """Итог снимка: сколько поступлений записано и сколько строк уже были (ключ повтора)."""

    created: int
    repeated: int


class AllocationPart(BaseModel):
    """«Отнести к вехе…»: веха и сумма из поступления."""

    model_config = ConfigDict(extra="forbid")

    payment_id: uuid.UUID
    amount: Amount


class AllocationConfirm(BaseModel):
    """Какие распределения одного поступления подтверждаются одним окном."""

    model_config = ConfigDict(extra="forbid")

    receipt_id: uuid.UUID
    allocation_ids: tuple[uuid.UUID, ...] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def _distinct(self) -> Self:
        if len(set(self.allocation_ids)) != len(self.allocation_ids):
            raise ValueError("allocation ids must be distinct")
        return self


class AllocationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    receipt_id: uuid.UUID
    payment_id: uuid.UUID
    amount: Decimal
    allocated_by_user_id: uuid.UUID
    allocated_at: datetime
    confirmed_by_user_id: uuid.UUID | None
    confirmed_at: datetime | None
    on_behalf_of_user_id: uuid.UUID | None
    # Подпись строки «П-{n} · Предоплата» в кабинете: веха может быть у другого запроса.
    inquiry_id: uuid.UUID | None = None
    inquiry_number: int | None = None
    payment_kind: PaymentKind | None = None


class HintReason(enum.StrEnum):
    PAYMENT_LINK = "payment_link"  # заплатили по ссылке этой вехи
    INVOICE_NUMBER = "invoice_number"  # номер счёта вехи — в назначении платежа
    PAYER_AND_AMOUNT = "payer_and_amount"  # БИН/ИИН плательщика сделки и точная сумма


class AllocationHint(BaseModel):
    """Подсказка программы — одна строка с кнопкой, а не действие (§4)."""

    payment_id: uuid.UUID
    inquiry_id: uuid.UUID
    inquiry_number: int
    amount: Decimal
    reason: HintReason


class DuplicateCandidate(BaseModel):
    """«Похоже на уже учтённое поступление от {received_on}»."""

    receipt_id: uuid.UUID
    source: ReceiptSource
    received_on: date
    amount: Decimal


class ForeignMark(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    reason: _Reason


class ReceiptRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    inquiry_id: uuid.UUID | None
    direction: ReceiptDirection
    source: ReceiptSource
    state: ReceiptState
    received_on: date
    amount: Decimal
    allocated_amount: Decimal
    payer_name: str | None
    payer_bin_iin: str | None
    purpose: str | None
    external_id: str | None
    same_as_receipt_id: uuid.UUID | None
    closed_inquiry: bool
    foreign_reason: str | None
    created_by_user_id: uuid.UUID | None
    created_at: datetime
    allocations: list[AllocationRead] = []
    hint: AllocationHint | None = None
    possible_duplicates: list[DuplicateCandidate] = []

    @property
    def unallocated(self) -> Decimal:
        return self.amount - self.allocated_amount

    @property
    def state_label(self) -> str:
        return RECEIPT_STATE_LABELS[self.state]


class InquiryMoney(BaseModel):
    """Строка денег запроса (§5): «Должен · Получено · Отнесено · Подтверждено · Долг ·
    Переплата», под ней вехи и поступления. «Получено» — входящие минус исходящие, без «не
    наших» и повторов. `plan_difference` — принятое предложение минус сумма вех к получению:
    принята новая версия — вехи предлагают поправить."""

    inquiry_id: uuid.UUID
    due: Decimal
    received: Decimal
    allocated: Decimal
    confirmed: Decimal
    debt: Decimal
    overpayment: Decimal
    refund_due: Decimal
    refunded: Decimal
    accepted_total: Decimal | None
    plan_difference: Decimal | None
    payments: list[PaymentRead]
    receipts: list[ReceiptRead]


class MoneyQueue(enum.StrEnum):
    """Отбор вкладки «Деньги» отдела (§5)."""

    NEW = "new"  # «Новые поступления» — по запросу отдела, ещё не отнесены
    NO_INQUIRY = "no_inquiry"  # «Без запроса»
    AWAITING_CONFIRMATION = "awaiting_confirmation"  # «Ждут подтверждения»


class DebtRead(BaseModel):
    """Строка «Задолженности»: веха с прошедшим сроком и неполной подтверждённой оплатой."""

    payment_id: uuid.UUID
    inquiry_id: uuid.UUID
    inquiry_number: int
    department: SalesDepartment
    payer_client_id: uuid.UUID | None
    kind: PaymentKind
    amount: Decimal
    confirmed: Decimal
    outstanding: Decimal
    due_date: date
    days_overdue: int


class ClientMoney(BaseModel):
    """Деньги клиента в карточке: «Переплата {сумма}» и долг по его запросам, где он платит."""

    client_id: uuid.UUID
    debt: Decimal
    overpayment: Decimal


class PasskeyAnswer(BaseModel):
    """Ответ ключа устройства на окно подтверждения (копия `timesheet.month_schemas`)."""

    challenge_id: str
    credential_json: str


class PasswordAnswer(BaseModel):
    """Пароль кабинета на окно подтверждения; адрес и устройство — для бюджетов входа."""

    challenge_id: str
    password: str
    client_ip: str
    device_token: str | None = None
