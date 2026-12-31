"""Перечень данных отеля для оффбординга (spec 0113 §3): каждая таблица схемы и каждое назначение
файла названы здесь.

Удаление само по этому списку не ходит: строки уносит каскад от `tenants` (у каждой таблицы с
`tenant_id` внешний ключ `ON DELETE CASCADE`), файлы — `FileStoragePort.delete_tenant`. Список
нужен трижды: сухой прогон считает по нему строки, черновик подтверждения называет удалённое
его группами, а сторож полноты (`tests/test_tenant_offboarding_inventory.py`) сверяет его с
каталогом базы на `head` и с `FilePurpose` — новая таблица или назначение файла без строки здесь
краснеет в CI, и автор решает, что с ней при уходе отеля, а не узнаёт через месяц.

Группа — слова для отеля: они стоят в черновике подтверждения. Новая таблица — в группу её
смысла; своя группа — только для нового раздела.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from hospitality.platform.file_content import FilePurpose

# (группа, таблицы с `tenant_id`) — порядок групп — порядок строк сухого прогона и подтверждения.
HOTEL_TABLE_GROUPS: Final[tuple[tuple[str, tuple[str, ...]], ...]] = (
    (
        "Гости, проживания и согласия",
        (
            "guests",
            "guest_identities",
            "guest_sessions",
            "stays",
            "stay_access_codes",
            "stay_bind_links",
            "consent_records",
            "pms_sync_state",
            "pms_report_feeds",
        ),
    ),
    (
        "Приглашения к заезду",
        (
            "arrival_invites",
            "arrival_links",
            "arrival_optouts",
            "prearrival_sync_state",
            "pre_registrations",
            "pre_registration_receipts",
            "pms_arrival_reports",
        ),
    ),
    (
        "Переписка с гостями",
        (
            "conversations",
            "messages",
            "conversation_escalations",
            "guest_reply_language_checks",
            "guest_undelivered_notices",
            "request_origins",
            "unanswered_questions",
            "whatsapp_contacts",
            "whatsapp_sent_messages",
        ),
    ),
    (
        "Заявки и оценки гостей",
        ("service_requests", "request_categories", "request_photos", "request_feedback"),
    ),
    ("Жалобы гостей", ("complaints", "complaint_requests", "complaint_photos")),
    (
        "Заказы в номер",
        (
            "room_service_orders",
            "room_service_order_lines",
            "room_service_items",
            "room_service_sections",
            "room_service_settings",
        ),
    ),
    ("Онлайн-оплата", ("payments", "payment_events")),
    ("Бронь столиков", ("table_bookings",)),
    ("Выезды и уборка номеров", ("room_turnovers", "housekeeping_floor_assignments")),
    ("Документы для АВР", ("act_requests", "act_request_files", "work_completion_acts")),
    (
        "Служебные записки",
        (
            "memos",
            "memo_revisions",
            "memo_revision_assignees",
            "memo_revision_notes",
            "memo_revision_approvals",
            "memo_signatures",
            "memo_executions",
            "memo_banquets",
            "memo_banquet_memos",
            "memo_banquet_changes",
            "memo_banquet_standards",
            "memo_signature_samples",
            "memo_acknowledgements",
            "memo_questions",
            "memo_demands",
            "memo_attachments",
            "memo_views",
            "memo_counters",
            "memo_digest_days",
            "memo_archive_exports",
        ),
    ),
    (
        "Табель учёта рабочего времени",
        (
            "timesheet_employees",
            "timesheet_clock_ids",
            "timesheet_punches",
            "timesheet_days",
            "timesheet_corrections",
            "timesheet_periods",
            "timesheet_schedules",
            "timesheet_schedule_assignments",
            "timesheet_totals_reasons",
            "timesheet_terminals",
            "timesheet_sync_state",
        ),
    ),
    (
        "Передача смены",
        (
            "shift_handovers",
            "handover_revisions",
            "handover_lines",
            "shift_tails",
            "shift_tail_events",
            "handover_tail_lines",
            "handover_signatures",
        ),
    ),
    (
        "Бюджеты подразделений и закупки",
        (
            "departments",
            "department_owners",
            "budget_articles",
            "budget_allocations",
            "purchases",
            "budget_alerts",
            "expense_imports",
            "expense_facts",
            "expense_name_maps",
        ),
    ),
    (
        "Продажи",
        (
            "sales_clients",
            "sales_contacts",
            "sales_client_requisites",
            "sales_agreements",
            "sales_inquiries",
            "sales_milestones",
            "sales_handovers",
            "sales_availability_checks",
            "sales_substitutions",
            "sales_payments",
            "sales_receipts",
            "sales_receipt_allocations",
            "sales_quotes",
            "sales_quote_lines",
            "sales_groups",
            "sales_rooming_versions",
            "sales_rooming_rows",
            "sales_sheets",
            "sales_sheet_acks",
            "sales_messages",
            "sales_message_moves",
            "sales_mailbox_state",
            "sales_pms_report_state",
            "pms_sales_feeds",
            "sales_tasks",
            "sales_targets",
            "sales_notes",
            "sales_status_changes",
            "sales_merges",
            "sales_calendar_tokens",
            "sales_market_reports",
            "sales_news_items",
            "sales_news_feeds",
            "mailbox_accounts",
        ),
    ),
    (
        "«Наставник» и справка персоналу",
        (
            "mentor_codexes",
            "mentor_codex_articles",
            "mentor_conversations",
            "mentor_messages",
            "mentor_quiz_answers",
            "mentor_exam_assignments",
            "mentor_exam_attempts",
            "mentor_ideas",
            "mentor_article_flags",
            "staff_help_unanswered",
            "mentor_unanswered",
            "mentor_lesson_assignments",
            "mentor_lesson_items",
            "mentor_lesson_days",
            "mentor_translation_checks",
            "mentor_learner_settings",
            "mentor_welcome_courses",
            "mentor_welcome_images",
            "mentor_welcome_people",
            "mentor_welcome_learners",
            "mentor_welcome_steps",
            "mentor_welcome_attempts",
            "mentor_welcome_tasks",
        ),
    ),
    ("3D-витрина", ("showroom_scenes", "showroom_requests")),
    (
        "Персонал отеля: доступ, приглашения, журнал изменений",
        (
            "tenant_memberships",
            "staff_invites",
            "staff_action_log",
            "staff_push_subscriptions",
            "staff_push_announcements",
            "staff_problem_reports",
        ),
    ),
    ("Учёт подписки", ("billing_plans", "billing_statements", "billing_statement_marks")),
    ("Опись файлов", ("uploaded_files",)),
    (
        "Служебные записи платформы",
        ("llm_call_log", "llm_budget_reservation", "outbox_events", "tenant_isolation_canary"),
    ),
)

# Таблица → группа; сторож проверяет, что таблица не стоит в двух группах.
HOTEL_TABLES: Final[Mapping[str, str]] = MappingProxyType(
    {table: group for group, tables in HOTEL_TABLE_GROUPS for table in tables}
)

# Таблицы без `tenant_id` — что с ними при уходе отеля (§2.2).
PLATFORM_TABLES: Final[Mapping[str, str]] = MappingProxyType(
    {
        "tenants": "строка отеля — удаляется, каскадом уносит все таблицы с tenant_id",
        "users": "учётка, все членства которой — в этом отеле, удаляется; учётка суперадмина "
        "и с членством в другом отеле остаётся без доступа к этому",
        "user_identities": "каскадом с учёткой",
        "staff_sessions": "каскадом с учёткой",
        "staff_second_factors": "каскадом с учёткой",
        "staff_passkeys": "каскадом с учёткой",
        "staff_known_devices": "каскадом с учёткой",
        "staff_password_resets": "каскадом с логином учётки",
        "worker_heartbeats": "данных отеля нет",
        "alembic_version": "данных отеля нет",
    }
)

# Назначение файла → слова для отеля; все объекты отеля удаляет `delete_tenant` разом.
FILE_PURPOSES: Final[Mapping[FilePurpose, str]] = MappingProxyType(
    {
        FilePurpose.GUEST_DOCUMENT: "документы гостей",
        FilePurpose.REQUEST_PHOTO: "фото к заявкам",
        FilePurpose.MENU_PHOTO: "фото блюд и товаров",
        FilePurpose.HOTEL_LOGO: "знак отеля в чате гостя",
        FilePurpose.DOCUMENT_LOGO: "логотип на бумагах отеля",
        FilePurpose.CABINET_MARK: "знак отеля в кабинете и иконки приложения",
        FilePurpose.MEMO_DEMAND: "фото требований объяснения",
        FilePurpose.MEMO_ATTACHMENT: "вложения служебных записок",
        FilePurpose.SALES_ATTACHMENT: "вложения писем отдела продаж",
        FilePurpose.WELCOME_PHOTO: "фото Welcome-тренинга",
    }
)
