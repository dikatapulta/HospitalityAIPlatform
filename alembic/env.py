"""Alembic runtime (Task 0008): async-движок, DSN из настроек приложения.

Метаданные берутся из канонического `Base`; каждый модуль с моделями обязан
быть импортирован здесь, иначе autogenerate его таблиц не увидит.
"""

from __future__ import annotations

import asyncio

from alembic import context
from sqlalchemy import Connection
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.sql.schema import SchemaItem

from hospitality.ai.gateway import (
    models as gateway_models,  # noqa: F401  (llm_call_log — Task 0014)
)
from hospitality.ai.staff_help import (
    models as staff_help_models,  # noqa: F401  (staff_help_unanswered — spec 0094 §6)
)
from hospitality.channels.common import (
    models as channel_models,  # noqa: F401  (conversations, messages — Task 0016, spec 0027)
)
from hospitality.channels.whatsapp import (
    models as whatsapp_models,  # noqa: F401  (whatsapp_contacts, whatsapp_sent_messages — spec 0102)
)
from hospitality.integrations.mailbox.imap_smtp import (
    models as mailbox_account_models,  # noqa: F401  (mailbox_accounts — spec 0100 §3)
)
from hospitality.integrations.pms.opera_report import (
    arrival_models as pms_arrival_models,  # noqa: F401  (pms_arrival_reports — spec 0101 §3)
)
from hospitality.integrations.pms.opera_report import (
    models as pms_report_models,  # noqa: F401  (pms_report_feeds — spec 0058 §2.4)
)
from hospitality.integrations.pms.opera_report import (
    sales_models as pms_sales_models,  # noqa: F401  (pms_sales_feeds — spec 0100 §2)
)
from hospitality.modules.billing import (
    models as billing_models,  # noqa: F401  (billing_* — spec 0097)
)
from hospitality.modules.budgets import (
    models as budgets_models,  # noqa: F401  (departments, purchases, … — spec 0093 §3)
)
from hospitality.modules.documents import (
    models as documents_models,  # noqa: F401  (act_requests — spec 0049)
)
from hospitality.modules.feedback import (
    models as feedback_models,  # noqa: F401  (request_feedback, complaints — spec 0076, 0119)
)
from hospitality.modules.guests import models as guests_models  # noqa: F401  (spec 0027)
from hospitality.modules.housekeeping import (
    models as housekeeping_models,  # noqa: F401  (spec 0046)
)
from hospitality.modules.memos import (
    banquet_models as memos_banquet_models,  # noqa: F401  (spec 0117 §7)
)
from hospitality.modules.memos import (
    execution_models as memos_execution_models,  # noqa: F401  (spec 0117 §7)
)
from hospitality.modules.memos import models as memos_models  # noqa: F401  (spec 0077)
from hospitality.modules.memos import (
    revision_models as memos_revision_models,  # noqa: F401  (spec 0095 §7)
)
from hospitality.modules.mentor import (
    learner as mentor_learner,  # noqa: F401  (mentor_learner_settings — spec 0116 §5)
)
from hospitality.modules.mentor import (
    lesson_models as mentor_lesson_models,  # noqa: F401  (mentor_lesson_* — spec 0114)
)
from hospitality.modules.mentor import models as mentor_models  # noqa: F401  (spec 0048)
from hospitality.modules.mentor import (
    translations as mentor_translations,  # noqa: F401  (mentor_translation_checks — spec 0116)
)
from hospitality.modules.mentor import (
    unanswered as mentor_unanswered,  # noqa: F401  (mentor_unanswered — spec 0110 §3.3)
)
from hospitality.modules.mentor import (
    welcome_models as mentor_welcome_models,  # noqa: F401  (mentor_welcome_* — spec 0118)
)
from hospitality.modules.payments import (
    models as payments_models,  # noqa: F401  (payments, payment_events — spec 0112)
)
from hospitality.modules.prearrival import (
    form_models as prearrival_form_models,  # noqa: F401  (spec 0104)
)
from hospitality.modules.prearrival import models as prearrival_models  # noqa: F401  (spec 0101)
from hospitality.modules.requests import models as requests_models  # noqa: F401  (Task 0012)
from hospitality.modules.room_service import (
    models as room_service_models,  # noqa: F401  (spec 0038)
)
from hospitality.modules.sales import (
    calendar_models as sales_calendar_models,  # noqa: F401  (spec 0100 §9, календарь)
)
from hospitality.modules.sales import (
    client_models as sales_client_models,  # noqa: F401  (spec 0098 §3, клиенты)
)
from hospitality.modules.sales import (
    group_models as sales_group_models,  # noqa: F401  (spec 0098 §6, группа)
)
from hospitality.modules.sales import (
    mail_models as sales_mail_models,  # noqa: F401  (spec 0100 §3, переписка)
)
from hospitality.modules.sales import (
    market_models as sales_market_models,  # noqa: F401  (spec 0100 §8, отчёт о рынке)
)
from hospitality.modules.sales import models as sales_models  # noqa: F401  (spec 0098)
from hospitality.modules.sales import (
    money_models as sales_money_models,  # noqa: F401  (spec 0107)
)
from hospitality.modules.sales import (
    news_models as sales_news_models,  # noqa: F401  (spec 0100 §7, новости города)
)
from hospitality.modules.sales import (
    pms_report_models as sales_pms_report_models,  # noqa: F401  (spec 0100 §2, сторож Opera)
)
from hospitality.modules.sales import (
    quote_models as sales_quote_models,  # noqa: F401  (spec 0106)
)
from hospitality.modules.sales import (
    task_models as sales_task_models,  # noqa: F401  (spec 0098 §8, дела и планы)
)
from hospitality.modules.sales import (
    timeline_models as sales_timeline_models,  # noqa: F401  (spec 0098 §7, лента и объединения)
)
from hospitality.modules.shift_handover import (
    models as shift_handover_models,  # noqa: F401  (spec 0103)
)
from hospitality.modules.shift_handover import (
    signature_models as shift_handover_signature_models,  # noqa: F401  (spec 0103 §6)
)
from hospitality.modules.shift_handover import (
    tail_models as shift_handover_tail_models,  # noqa: F401  (spec 0103 §5, хвосты)
)
from hospitality.modules.showroom import (
    models as showroom_models,  # noqa: F401  (spec 0069)
)
from hospitality.modules.showroom import (
    request_models as showroom_request_models,  # noqa: F401  (spec 0069 §3, запросы)
)
from hospitality.modules.table_booking import (
    models as table_booking_models,  # noqa: F401  (spec 0064)
)
from hospitality.modules.timesheet import (
    models as timesheet_models,  # noqa: F401  (spec 0096)
)
from hospitality.modules.timesheet import (
    month_models as timesheet_month_models,  # noqa: F401  (spec 0096 §6)
)
from hospitality.modules.timesheet import (
    terminal_models as timesheet_terminal_models,  # noqa: F401  (spec 0096 §8)
)
from hospitality.platform import (
    files,  # noqa: F401  (uploaded_files — spec 0047)
    models,  # noqa: F401  (регистрирует таблицы в Base.metadata)
    staff_devices,  # noqa: F401  (staff_known_devices — spec 0033 §3.3, #402)
    staff_passkeys,  # noqa: F401  (staff_passkeys — ADR-008 §8, spec 0077 §4)
    staff_problem_reports,  # noqa: F401  (staff_problem_reports — spec 0097)
    staff_push,  # noqa: F401  (staff_push_subscriptions — spec 0050)
    staff_push_journal,  # noqa: F401  (staff_push_announcements — spec 0050 §6)
)
from hospitality.shared import (
    events,  # noqa: F401  (outbox_events — Task 0010)
    heartbeat,  # noqa: F401  (worker_heartbeats — issue #136)
)
from hospitality.shared.config import get_settings
from hospitality.shared.db import Base

target_metadata = Base.metadata

# FK между таблицами разных доменных модулей, объявленные только в миграции: модель модуля
# не ссылается на чужую таблицу даже строкой — иначе без загруженных моделей соседа запись
# падает (`NoReferencedTableError`). `alembic check` такие FK по имени не сравнивает.
_MIGRATION_ONLY_FOREIGN_KEYS = frozenset(
    {
        "fk_purchases_memo_id_memos",  # budgets → memos, ADR-027 §3 (миграция 0107)
    }
)


def _include_object(
    object_: SchemaItem,
    name: str | None,
    type_: str,
    reflected: bool,
    compare_to: SchemaItem | None,
) -> bool:
    return not (type_ == "foreign_key_constraint" and name in _MIGRATION_ONLY_FOREIGN_KEYS)


def _database_url() -> str:
    # Тесты подставляют URL временной БД через config; иначе — настройки окружения.
    configured = context.config.get_main_option("sqlalchemy.url")
    return configured if configured else get_settings().postgres_dsn_async


def run_migrations_offline() -> None:
    """Генерация SQL без подключения к БД (`alembic upgrade head --sql`)."""
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def _run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        include_object=_include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    engine = create_async_engine(_database_url(), poolclass=NullPool)
    async with engine.connect() as connection:
        await connection.run_sync(_run_migrations)
    await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
