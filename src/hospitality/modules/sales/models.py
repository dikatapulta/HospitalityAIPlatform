"""ORM-модели запроса отдела продаж (spec 0098 §3–§5, spec 0108 §4): запрос, отметки, вехи оплаты,
передачи ответственного, «Проверено в PMS», замещения. Строки расчёта — версии предложения
(`quote_models.py`, spec 0106).

Таблицы тенантные: канон RLS скопирован с `TenantIsolationCanary` (`platform/models.py`),
RLS-блок — в миграции 0106 (копия канона 0002). Сотрудник — id учётки без каскада (учётку не
удаляют, ADR-008); заявка в службе бронирования — id без FK в чужой модуль (образец
`showroom_requests.request_id`). Деньги — `Numeric(12, 2)`, не float.
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    Enum,
    ForeignKey,
    Integer,
    LargeBinary,
    Numeric,
    String,
    UniqueConstraint,
    Uuid,
    false,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.platform.sales_access import SalesDepartment
from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.tenancy import current_tenant_id


class InquiryKind(enum.StrEnum):
    """Вид запроса: набор шагов задаёт он (§4)."""

    GROUP = "group"
    BOOKING = "booking"
    AGREEMENT = "agreement"
    EVENT = "event"


class InquirySource(enum.StrEnum):
    """Откуда пришёл запрос — разрез метрики `sales_inquiries_total`."""

    MAIL = "mail"
    WHATSAPP = "whatsapp"
    PHONE = "phone"
    BOOKING_SITE = "booking_site"
    SITE = "site"
    LINKEDIN = "linkedin"
    NEWS = "news"
    OTHER = "other"


# Запрос, который отдел нашёл сам: клиент ещё не писал, и его ответа никто не ждёт — норма
# первого ответа к нему не относится.
OUTBOUND_SOURCES: Final = frozenset({InquirySource.LINKEDIN, InquirySource.NEWS})


class InquiryStatus(enum.StrEnum):
    """Статус запроса (§4); переходы — `status.STATUS_TRANSITIONS`."""

    NEW = "new"
    IN_WORK = "in_work"
    WAITING_CLIENT = "waiting_client"
    CONFIRMED = "confirmed"
    CLOSED = "closed"
    LOST = "lost"
    TRANSFERRED = "transferred"


class PaymentKind(enum.StrEnum):
    """Веха оплаты: предоплата, остаток, возврат."""

    PREPAYMENT = "prepayment"
    BALANCE = "balance"
    REFUND = "refund"


def enum_type[E: enum.StrEnum](enum_class: type[E], name: str) -> Enum:
    return Enum(
        enum_class,
        name=name,
        native_enum=False,
        length=16,
        values_callable=lambda members: [member.value for member in members],
    )


class SalesInquiry(Base):
    """Запрос клиента — номер «П-{n}», уникальный в отеле (повтор при гонке — `service`).

    Даты и число номеров запроса — шапка для порога группы и поиска «одной группы»; расчёт —
    строки черновика коммерческого предложения (`quote_models.py`, spec 0106). `same_group_id` —
    общий id запросов, признанных одной группой; `not_same_group_ids` — запросы, про которые
    сказано «Разные группы»: их больше не предлагают. `lost_reason` — ключ из
    `TenantConfig.sales.lost_reasons`, есть ровно у отказа.

    Роли сделки (§3): `client_id` — заказчик, `payer_client_id` — плательщик,
    `recipient_client_id` — получатель услуг, `contact_id` — контактное лицо. NULL у плательщика
    и получателя — «тот же, кто заказчик». `showroom_request_id` — строка 3D-витрины, владелец
    согласия посетителя (spec 0100 §10): id без FK в чужой модуль, один запрос на строку.
    """

    __tablename__ = "sales_inquiries"
    __table_args__ = (
        UniqueConstraint("tenant_id", "number", name="uq_sales_inquiries_number"),
        UniqueConstraint(
            "tenant_id", "showroom_request_id", name="uq_sales_inquiries_showroom_request_id"
        ),
        CheckConstraint("check_out > check_in", name="check_out_after_check_in"),
        CheckConstraint("rooms_count > 0", name="rooms_count_positive"),
        CheckConstraint("guests_count > 0", name="guests_count_positive"),
        CheckConstraint("(status = 'lost') = (lost_reason IS NOT NULL)", name="lost_has_reason"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    number: Mapped[int] = mapped_column(Integer())
    department: Mapped[SalesDepartment] = mapped_column(
        enum_type(SalesDepartment, "sales_department")
    )
    kind: Mapped[InquiryKind] = mapped_column(enum_type(InquiryKind, "sales_inquiry_kind"))
    source: Mapped[InquirySource] = mapped_column(enum_type(InquirySource, "sales_inquiry_source"))
    status: Mapped[InquiryStatus] = mapped_column(
        enum_type(InquiryStatus, "sales_inquiry_status"), default=InquiryStatus.NEW, index=True
    )
    client_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sales_clients.id", ondelete="SET NULL"), index=True
    )
    contact_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sales_contacts.id", ondelete="SET NULL")
    )
    payer_client_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sales_clients.id", ondelete="SET NULL"), index=True
    )
    recipient_client_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sales_clients.id", ondelete="SET NULL"), index=True
    )
    showroom_request_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    # Суть запроса словами менеджера — может нести имена; ПД (PII_REGISTRY), в логи не пишется.
    summary: Mapped[str] = mapped_column(String(500))
    check_in: Mapped[date | None] = mapped_column(Date())
    check_out: Mapped[date | None] = mapped_column(Date())
    rooms_count: Mapped[int | None] = mapped_column(Integer())
    guests_count: Mapped[int | None] = mapped_column(Integer())
    manager_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), index=True)
    received_at: Mapped[datetime] = mapped_column(UTCDateTime())
    first_reply_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    lost_reason: Mapped[str | None] = mapped_column(String(32))
    linked_inquiry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sales_inquiries.id", ondelete="SET NULL")
    )
    same_group_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), index=True)
    not_same_group_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(Uuid()), default=list, server_default=text("'{}'")
    )
    kept_in_sales: Mapped[bool] = mapped_column(Boolean(), default=False, server_default=false())
    booking_request_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    confirmed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # Лента обезличена проходом сроков или стиранием (spec 0108 §5, миграция 0117).
    anonymized_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)


class SalesMilestone(Base):
    """Отметка шага запроса (§4): ключ из набора вида, кто и когда, значение (код блока, номер
    счёта). Одна отметка ключа на запрос; снятая отметка — удалённая строка."""

    __tablename__ = "sales_milestones"
    __table_args__ = (UniqueConstraint("inquiry_id", "key", name="uq_sales_milestones_key"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    inquiry_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sales_inquiries.id", ondelete="CASCADE"), index=True
    )
    key: Mapped[str] = mapped_column(String(32))
    value: Mapped[str | None] = mapped_column(String(64))
    marked_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    marked_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))


class SalesPayment(Base):
    """Веха оплаты (spec 0107 §3): вид, сумма, срок, версия предложения, от которой посчитана,
    номер счёта 1С. Отметки «оплачено» нет — сколько оплачено, считают подтверждённые
    распределения поступлений (`money_models.py`).

    «Продолжить без полной оплаты» (§4) — кто, когда и почему (`waived_*`): шаги, которым нужна
    оплата, открываются и без полной суммы. У возврата — номер записки о возврате депозита
    (spec 0095) и доказательство окна подтверждения, с которым его создали (`proof`)."""

    __tablename__ = "sales_payments"
    __table_args__ = (
        CheckConstraint("amount > 0", name="amount_positive"),
        CheckConstraint("(waived_at IS NULL) = (waive_reason IS NULL)", name="waived_has_reason"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    inquiry_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sales_inquiries.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[PaymentKind] = mapped_column(enum_type(PaymentKind, "sales_payment_kind"))
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    due_date: Mapped[date] = mapped_column(Date())
    quote_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sales_quotes.id", ondelete="SET NULL")
    )
    invoice_number: Mapped[str | None] = mapped_column(String(64))
    memo_number: Mapped[str | None] = mapped_column(String(32))
    waived_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    waived_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    waive_reason: Mapped[str | None] = mapped_column(String(500))
    on_behalf_of_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    proof: Mapped[dict[str, Any] | None] = mapped_column(JSONB())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))


class SalesHandover(Base):
    """Смена ответственного запроса (§4): «Взять себе», «Назначить», «Передать…», снять.
    Строка ленты «Передан: {от кого} → {кому}»; `to_user_id` NULL — запрос ушёл в «Без
    ответственного». `on_behalf_of_user_id` — заместитель действовал «за» руководителя
    (spec 0108 §4); `by_user_id` NULL — запрос отпустил проход «ничьих» дел (доступ менеджера
    снят без передачи). «Что важно знать преемнику» — шифртекст: бывает о людях клиента."""

    __tablename__ = "sales_handovers"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    inquiry_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sales_inquiries.id", ondelete="CASCADE"), index=True
    )
    from_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    to_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    on_behalf_of_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    note_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class SalesAvailabilityCheck(Base):
    """Отметка «Проверено в PMS» (§5): кто, когда и на какой расчёт — отпечаток дат, типов
    и числа номеров (тариф наличия не меняет). Даты или номера изменились — `cleared_at`:
    отметка снята, «проверьте наличие заново». Одна строка на запрос."""

    __tablename__ = "sales_availability_checks"
    __table_args__ = (
        UniqueConstraint("inquiry_id", name="uq_sales_availability_checks_inquiry_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    inquiry_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sales_inquiries.id", ondelete="CASCADE")
    )
    fingerprint: Mapped[str] = mapped_column(String(64))
    checked_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    checked_by_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    cleared_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class SalesSubstitution(Base):
    """Замещение (spec 0108 §4): кого, кем, в каком отделе, с какого по какой день отеля
    и какими полномочиями (не шире, чем у замещаемого). Срок прошёл — кончилось само;
    `ended_at` — сняли раньше."""

    __tablename__ = "sales_substitutions"
    __table_args__ = (
        CheckConstraint("ends_on >= starts_on", name="ends_on_not_before_starts_on"),
        CheckConstraint("absent_user_id <> deputy_user_id", name="deputy_is_someone_else"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    absent_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    deputy_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    department: Mapped[SalesDepartment] = mapped_column(
        enum_type(SalesDepartment, "sales_department")
    )
    permissions: Mapped[list[str]] = mapped_column(ARRAY(String(32)))
    starts_on: Mapped[date] = mapped_column(Date())
    ends_on: Mapped[date] = mapped_column(Date())
    created_by_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    ended_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
