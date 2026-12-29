"""ORM-модели дел и планов «Продаж» (spec 0098 §8, #1514): задача менеджера и план на месяц.

Таблицы тенантные: канон RLS скопирован с `TenantIsolationCanary` (`platform/models.py`),
RLS-блок — в миграции 0121 (копия канона 0002). Сотрудник — id учётки без каскада (учётку
не удаляют, ADR-008). Сумма плана — `Numeric(12, 2)`, не float.
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import CheckConstraint, Date, ForeignKey, Numeric, String, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.modules.sales.models import enum_type
from hospitality.platform.sales_access import SalesDepartment
from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.tenancy import current_tenant_id


class TaskRule(enum.StrEnum):
    """Откуда задача: поставил человек или правило отдела (§8). Набор правил задан в коде;
    значение — до 16 знаков (столбец `String(16)` без перечня в базе, миграция не нужна)."""

    MANUAL = "manual"
    FIRST_REPLY = "first_reply"
    UNASSIGNED = "unassigned"
    CLIENT_SILENT = "client_silent"
    QUOTE_EXPIRED = "quote_expired"
    AGREEMENT_ENDING = "agreement_ending"
    CLOSE_SETTLEMENT = "close_settlement"
    RECEIPT = "receipt"
    # Сроки группы и лист для служб (§6, #1654) — `task_group_rules.py`.
    GROUP_HOLD = "group_hold"
    GROUP_PREPAYMENT = "group_prepayment"
    GROUP_FINAL_LIST = "group_final_list"
    GROUP_REDUCTION = "group_reduction"
    SHEET_UNACKED = "sheet_unacked"


class SalesTask(Base):
    """Задача «Мои дела» (§8): срок, исполнитель, запрос или клиент.

    Ручная — текст сотрудника (бывает с именами: ПД, в логи не пишется). Задача правила текста
    не хранит — надпись собирает экран из правила и номера запроса — и несёт `rule_key`:
    UNIQUE в отеле, повтор прохода или события второй задачи не ставит (P-8).
    `assignee_user_id` NULL — задача руководителю отдела: видят и закрывают все с `assign`
    в отделе (`department` NULL — в любом). Закрыта без автора (`done_by_user_id` NULL) — условие
    правила ушло само: ответили, клиент ответил, расчёт закрыт. `pushed_at` — пуш о сроке ушёл.
    """

    __tablename__ = "sales_tasks"
    __table_args__ = (
        UniqueConstraint("tenant_id", "rule_key", name="uq_sales_tasks_rule_key"),
        CheckConstraint("(rule = 'manual') = (rule_key IS NULL)", name="manual_has_no_rule_key"),
        CheckConstraint("rule <> 'manual' OR text IS NOT NULL", name="manual_has_text"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    rule: Mapped[TaskRule] = mapped_column(enum_type(TaskRule, "sales_task_rule"))
    rule_key: Mapped[str | None] = mapped_column(String(80))
    department: Mapped[SalesDepartment | None] = mapped_column(
        enum_type(SalesDepartment, "sales_department")
    )
    inquiry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sales_inquiries.id", ondelete="CASCADE"), index=True
    )
    client_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sales_clients.id", ondelete="CASCADE"), index=True
    )
    assignee_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), index=True)
    # Слова сотрудника — бывают с именами: ПД (PII_REGISTRY), обезличиваются с лентой запроса.
    text: Mapped[str | None] = mapped_column(String(500))
    due_at: Mapped[datetime] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    on_behalf_of_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    done_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    done_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    pushed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class SalesTarget(Base):
    """План менеджера на месяц отдела (§8): только вставка — правка плана новой строкой, в силе
    последняя. Ставит руководитель (`settings`, spec 0108 §3). Показатель работника — ПД
    (PII_REGISTRY)."""

    __tablename__ = "sales_targets"
    __table_args__ = (
        CheckConstraint("amount >= 0", name="amount_not_negative"),
        CheckConstraint("EXTRACT(DAY FROM month) = 1", name="month_first_day"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    department: Mapped[SalesDepartment] = mapped_column(
        enum_type(SalesDepartment, "sales_department")
    )
    month: Mapped[date] = mapped_column(Date())
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    created_by_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    on_behalf_of_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
