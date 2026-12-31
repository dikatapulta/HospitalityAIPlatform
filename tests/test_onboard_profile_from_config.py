"""Один путь записи профиля отеля (spec 0097 §5): форма панели и команда не стирают чужого.

Форма «правка профиля» берёт основу из `profile_from_config`, накладывает свои поля и
зовёт `onboard_tenant`. Держим по `TenantConfig.model_fields`: поле, забытое в
`build_config` или `profile_from_config`, роняет тест, а не настройку живого отеля.
Запись — под блокировкой строки тенанта и мимо кэша, с актором — событие основателю.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select, text

from hospitality.modules.requests.api import RequestCategoryRead, list_categories
from hospitality.platform.config import (
    TENANT_NOT_CONFIGURED_ERROR_CODE,
    HotelFact,
    TenantConfig,
    load_tenant_config,
    mutate_tenant_config,
)
from hospitality.platform.models import Tenant
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.events import OutboxEvent
from hospitality.shared.tenancy import tenant_context
from hospitality.tools import onboard_tenant as tool
from hospitality.tools.onboard_tenant import (
    OnboardingError,
    OnboardingResult,
    TenantProfile,
    build_config,
    onboard_tenant,
    profile_from_config,
)
from tests.test_tenant_config import _wait_until_a_backend_blocks

_SLUG = "operator-hotel"
_UUID = "00000000-0000-4000-8000-000000000001"
_NAMES = {"en": "Water", "ru": "Вода"}

# Не-умолчание в КАЖДОМ поле конфига: новое поле без строки здесь роняет
# `test_sample_config_leaves_no_field_at_default`.
_FULL: dict[str, Any] = {
    "profile": {"city": "Astana", "country_code": "KZ"},
    "timezone": "Asia/Aqtau",
    "default_language": "kk",
    "reception_phone": "+7 700 000 00 00",
    "reception_room_dial": "9",
    "data_owner": {"name": "ТОО «Отель»", "bin_iin": "123456789012"},
    "hotel_facts": [{"topic": "Wi-Fi", "answer": "Сеть Hotel"}],
    "city_guide_enabled": True,
    "stay_auto_checkout_grace_hours": 7,
    "room_service": {
        "enabled": True,
        "catalogs": {"restaurant": {"category_key": "fnb", "service_charge_percent": "10"}},
    },
    "mentor_enabled": True,
    "mentor_exam_question_count": 11,
    "mentor_exam_pass_percent": 71,
    "mentor_voice_enabled": True,
    "mentor_lesson_enabled": True,
    "mentor_kazakh_enabled": True,
    "mentor_welcome_enabled": True,
    "mentor_welcome_pass_percent": 81,
    "ideas_enabled": True,
    "guest_feedback_enabled": True,
    "complaints": {
        "enabled": True,
        "service_key": "guest-relations",
        "places": [{"key": "lift", "names": {"en": "Lift"}}],
    },
    "memos_enabled": True,
    "memo_templates": [{"key": "own", "title": "Свой", "body": "Прошу: …"}],
    "memo_retention_days": 1000,
    "holidays": ["2027-01-01"],
    "memo_acknowledgements_enabled": True,
    "memo_digest_local_time": "08:15",
    "memo_attachments_enabled": True,
    "memo_archive_selection_enabled": True,
    "memo_deposit_refund_enabled": True,
    "memo_deposit_refund": {"check_ids": [_UUID], "decider_id": _UUID, "execute_ids": [_UUID]},
    "memo_revisions_enabled": True,
    "memo_approver_ids": [_UUID],
    "memo_routes_enabled": True,
    "memo_payout_routes_enabled": True,
    "memo_routes": [
        {"key": "payment", "kind": "payment", "steps": [{"title": "Шаг", "people_ids": [_UUID]}]}
    ],
    "memo_execution_chains": {
        "cash": [
            {"key": "kassa", "title": "Касса", "people_ids": [_UUID], "document": "cash_order"}
        ]
    },
    "memo_banquets": {"author_ids": [_UUID], "standard_approver_id": _UUID},
    "budgets_enabled": True,
    "budgets": {"carry_over": False},
    "document_logo_file_id": _UUID,
    "cabinet_mark": {"background": "navy"},
    "cabinet_phone_background": "almaty",
    "staff_help_enabled": True,
    "memo_format_enabled": False,
    "cabinet_sections": ["handover"],
    "erased_staff_retention_days": 45,
    "timesheet_enabled": True,
    "timesheet": {"tolerance_minutes": 11},
    "accounting": {"directions": {"sales": "odata_read"}},
    "sales_enabled": True,
    "sales": {"silence_days": 4},
    "shift_handover": {"tail_currencies": ["USD"]},
    "review_replies": {"forbidden": ["не обещать скидок"]},
    "service_quotas": [
        {"key": "water", "names": _NAMES, "category_key": "housekeeping", "per_guest_per_day": 2}
    ],
    "table_booking": {
        "enabled": True,
        "restaurants": [
            {
                "key": "main",
                "names": _NAMES,
                "category_key": "fnb",
                "first_seating": "12:00",
                "last_seating": "21:00",
            }
        ],
    },
    "showroom": {
        "enabled": True,
        "sales_category_key": "reception",
        "access_code_hash": "hash",
        "access_code_version": 3,
    },
    "stay_checkout_hour": 11,
    "pms_source": "opera_report",
    "pms_snapshot_interval_minutes": 7,
    "hotel_rooms": [{"number": "101", "room_type": "Люкс", "side": "Горы"}],
    "prearrival": {"links_enabled": True},
    "guest_chat_look": {"palette": "sunset"},
    "act_executor": {"name": "ТОО «Отель»", "bin_iin": "123456789012", "address": "Астана"},
    "concierge_city": {"name": "Astana", "latitude": 51.1, "longitude": 71.4},
    "whatsapp_templates": {"request_done": {"name": "request_done", "languages": ["ru"]}},
    "staff_chats_by_category": {"fnb": "-100"},
    "escalation_category_key": "reception",
    # Рядом с ключом не действует, но поле тоже обязано пережить сохранение.
    "escalation_telegram_only": True,
    "request_reminder_after_minutes": 45,
    "request_reminder_minutes_by_category": {"fnb": 10},
    "request_stalled_after_minutes": 240,
    "request_stalled_minutes_by_category": {"fnb": 120},
    "guest_reminder_raise_after": 3,
    "category_hints": {"housekeeping": "вода, полотенца"},
    "daily_summary_chat_id": "-200",
    "daily_summary_local_time": "07:30",
}

# Поля, у которых «выключено» — `None`: спутать его с «профиль не задаёт» легче всего.
_SWITCHED_OFF: dict[str, Any] = {
    "stay_auto_checkout_grace_hours": None,
    "request_reminder_after_minutes": None,
    "guest_reminder_raise_after": None,
}

_CONSTANT_FIELDS = {"schema_version"}


def _config(**overrides: Any) -> TenantConfig:
    return TenantConfig.model_validate({**_FULL, **overrides})


def _categories() -> list[RequestCategoryRead]:
    now = datetime(2026, 12, 25, tzinfo=UTC)
    return [
        RequestCategoryRead(id=uuid.uuid4(), key=key, name=name, created_at=now, updated_at=now)
        for key, name in (
            ("fnb", "Ресторан"),
            ("housekeeping", "Уборка"),
            ("reception", "Ресепшен"),
        )
    ]


def _changed(before: TenantConfig, after: TenantConfig) -> set[str]:
    return {
        name for name in TenantConfig.model_fields if getattr(before, name) != getattr(after, name)
    }


# --- профиль из конфига -----------------------------------------------------


def test_sample_config_leaves_no_field_at_default() -> None:
    config = _config()
    at_default = {
        name
        for name, field in TenantConfig.model_fields.items()
        if not field.is_required()
        and getattr(config, name) == field.get_default(call_default_factory=True)
    }
    assert at_default == _CONSTANT_FIELDS, (
        f"дайте этим полям не-умолчание в _FULL: {sorted(at_default - _CONSTANT_FIELDS)}"
    )


@pytest.mark.parametrize("overrides", [{}, _SWITCHED_OFF], ids=["full", "switched-off"])
def test_profile_without_edits_gives_equal_config(overrides: dict[str, Any]) -> None:
    config = _config(**overrides)
    profile = profile_from_config(config, _categories())

    rebuilt = build_config(profile, reception_phone=None, previous=config)

    assert _changed(config, rebuilt) == set()


@pytest.mark.parametrize(
    ("edit", "changed"),
    [
        ({"city": "Almaty"}, "profile"),
        ({"timezone": "Asia/Almaty"}, "timezone"),
        ({"default_language": "ru"}, "default_language"),
        ({"data_owner": {"name": "ИП", "bin_iin": "210987654321"}}, "data_owner"),
        ({"request_reminder_after_minutes": None}, "request_reminder_after_minutes"),
        ({"hotel_rooms": [{"number": "102"}]}, "hotel_rooms"),
    ],
)
def test_edited_profile_field_changes_only_itself(edit: dict[str, Any], changed: str) -> None:
    config = _config()
    base = profile_from_config(config, _categories()).model_dump(exclude_none=True)
    profile = TenantProfile.model_validate({**base, **edit})

    rebuilt = build_config(profile, reception_phone=None, previous=config)

    assert _changed(config, rebuilt) == {changed}


@pytest.mark.parametrize(
    ("edit", "changed"),
    [
        ({"reminder_after_minutes": 20}, "request_reminder_minutes_by_category"),
        ({"hints": "завтрак в номер"}, "category_hints"),
    ],
)
def test_edited_service_changes_only_its_setting(edit: dict[str, Any], changed: str) -> None:
    config = _config()
    profile = profile_from_config(config, _categories())
    services = tuple(
        service.model_copy(update=edit) if service.key == "fnb" else service
        for service in profile.categories
    )

    rebuilt = build_config(
        profile.model_copy(update={"categories": services}), reception_phone=None, previous=config
    )

    assert _changed(config, rebuilt) == {changed}
    untouched = {key: value for key, value in getattr(rebuilt, changed).items() if key != "fnb"}
    before = {key: value for key, value in getattr(config, changed).items() if key != "fnb"}
    assert untouched == before


def test_profile_does_not_invent_service_for_orphan_setting() -> None:
    """Подсказка под ключом без службы не заводит службу: `onboard_tenant` создал бы её."""
    config = _config(category_hints={"gone": "ключ удалённой службы"})

    profile = profile_from_config(config, _categories())

    assert {service.key for service in profile.categories} == {"fnb", "housekeeping", "reception"}


def test_profile_of_hotel_without_services_is_refused() -> None:
    with pytest.raises(OnboardingError, match="ни одной службы"):
        profile_from_config(_config(), [])


# --- запись: блокировка, кэш, актор -----------------------------------------


def _new_profile() -> TenantProfile:
    return TenantProfile.model_validate(
        {
            "city": "Almaty",
            "country_code": "KZ",
            "timezone": "Asia/Almaty",
            "default_language": "ru",
            "request_reminder_after_minutes": 30,
            "categories": [{"key": "reception", "name": "Ресепшен"}],
        }
    )


async def _connect(*, actor_user_id: uuid.UUID | None = None) -> OnboardingResult:
    return await onboard_tenant(
        slug=_SLUG,
        name="Отель оператора",
        profile=_new_profile(),
        reception_phone="+7 700 000 00 00",
        escalation_category_key="reception",
        actor_user_id=actor_user_id,
    )


async def _save_without_edits(
    tenant_id: uuid.UUID, *, actor_user_id: uuid.UUID | None = None
) -> OnboardingResult:
    async with platform_session_scope() as session:
        config = await load_tenant_config(session, tenant_id)
    with tenant_context(tenant_id):
        categories = await list_categories()
    return await onboard_tenant(
        slug=_SLUG,
        name=None,
        profile=profile_from_config(config, categories),
        reception_phone=None,
        actor_user_id=actor_user_id,
    )


async def _operator_events() -> list[OutboxEvent]:
    async with platform_session_scope() as session:
        rows = await session.scalars(
            select(OutboxEvent)
            .where(OutboxEvent.event_name == "staff.superadmin_acted")
            .order_by(OutboxEvent.occurred_at)
        )
        return list(rows)


def _with_fact(topic: str) -> Any:
    def mutate(config: TenantConfig) -> TenantConfig:
        fact = HotelFact(topic=topic, answer="Да")
        return config.model_copy(update={"hotel_facts": [*config.hotel_facts, fact]})

    return mutate


async def _stored_topics(tenant_id: uuid.UUID) -> list[str]:
    async with platform_session_scope() as session:
        stored = await session.scalar(select(Tenant.config).where(Tenant.id == tenant_id))
    assert stored is not None
    return [fact["topic"] for fact in stored["hotel_facts"]]


async def test_actor_publishes_connected_then_saved(canonical_database: None) -> None:
    """Первый конфиг — «подключил», следующие — «изменил профиль»; событие — у этого отеля."""
    operator = uuid.uuid4()
    connected = await _connect(actor_user_id=operator)
    await _save_without_edits(connected.tenant_id, actor_user_id=operator)

    events = await _operator_events()

    assert [event.payload["kind"] for event in events] == ["hotel_connected", "hotel_profile_saved"]
    assert {event.tenant_id for event in events} == {connected.tenant_id}
    assert {event.payload["actor_user_id"] for event in events} == {str(operator)}


async def test_interrupted_connection_finished_by_operator_is_connected(
    canonical_database: None,
) -> None:
    """Тенант без конфига — оборванная попытка (§4): её завершение и есть «подключил»."""
    async with platform_session_scope() as session:
        session.add(Tenant(slug=_SLUG, name="Отель оператора"))

    result = await _connect(actor_user_id=uuid.uuid4())

    assert not result.tenant_created
    assert [event.payload["kind"] for event in await _operator_events()] == ["hotel_connected"]


async def test_command_without_actor_publishes_nothing(canonical_database: None) -> None:
    connected = await _connect()
    await _save_without_edits(connected.tenant_id)

    assert await _operator_events() == []


async def test_config_is_not_written_when_event_fails(
    canonical_database: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Событие и конфиг — одна транзакция: не записалось событие — отель не подключён."""

    async def broken_publish(*_args: object) -> None:
        raise RuntimeError("outbox")

    monkeypatch.setattr(tool, "publish", broken_publish)
    with pytest.raises(RuntimeError, match="outbox"):
        await _connect(actor_user_id=uuid.uuid4())

    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == _SLUG))
        assert tenant_id is not None
        with pytest.raises(AppError) as refused:
            await load_tenant_config(session, tenant_id)
    assert refused.value.code == TENANT_NOT_CONFIGURED_ERROR_CODE


async def test_save_reads_config_past_the_read_cache(canonical_database: None) -> None:
    """Правку другого процесса кэш чтения показывает с задержкой — запись её не стирает."""
    tenant_id = (await _connect()).tenant_id
    async with platform_session_scope() as session:
        await load_tenant_config(session, tenant_id)  # прогреть кэш этого процесса
    async with platform_session_scope() as session:
        await session.execute(
            text(
                "UPDATE tenants SET config = jsonb_set(config, '{hotel_facts}', "
                'CAST(\'[{"topic": "Wi-Fi", "answer": "Да"}]\' AS jsonb)) WHERE id = :id'
            ),
            {"id": tenant_id},
        )

    await _save_without_edits(tenant_id)

    assert await _stored_topics(tenant_id) == ["Wi-Fi"]


async def test_save_waits_for_a_concurrent_edit_and_keeps_it(canonical_database: None) -> None:
    """Менеджер дописывает факт, оператор в этот момент сохраняет профиль: факт остаётся.

    Чередование задано: правка менеджера взяла строку и не закоммичена, сохранение
    профиля упёрлось в блокировку. Без неё оно записало бы прежний конфиг целиком.
    """
    tenant_id = (await _connect()).tenant_id
    async with platform_session_scope() as manager:
        await mutate_tenant_config(manager, tenant_id, _with_fact("Парковка"))
        saving = asyncio.create_task(_save_without_edits(tenant_id))
        blocked = await _wait_until_a_backend_blocks()
    await saving

    assert blocked, "сохранение не встало на блокировку — чередования не было"
    assert await _stored_topics(tenant_id) == ["Парковка"]
