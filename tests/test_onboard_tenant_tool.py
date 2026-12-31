"""CLI онбординга отеля: тенант + категории служб + конфиг из профиля (#123).

Покрыты обе стороны задачи: сама команда (создание, идемпотентность, отказы,
что она НЕ трогает) и файл профиля пилотного отеля — опечатка в данных обязана
падать в CI, а не на живом отеле. Нужен работающий Postgres, как всем DB-тестам.
"""

from __future__ import annotations

import json
import uuid
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from hospitality.modules.requests.api import RequestCategoryCreate, create_category, list_categories
from hospitality.platform.cabinet_mark import CabinetMark
from hospitality.platform.config import (
    HotelFact,
    TenantConfig,
    WhatsAppTemplate,
    load_tenant_config,
    store_tenant_config,
)
from hospitality.platform.guest_chat_look import GuestChatLook
from hospitality.platform.memo_config import MemoTemplate
from hospitality.platform.memo_deposit_config import DepositRefundTemplate, DepositTier
from hospitality.platform.memo_routes_config import (
    ExecutionChains,
    ExecutionDocument,
    ExecutionStep,
    MemoBanquetSettings,
    MemoRoute,
    MemoRouteKind,
    MemoRouteStep,
)
from hospitality.platform.models import Tenant
from hospitality.platform.review_replies_config import ReviewRepliesConfig
from hospitality.platform.sales_config import SalesConfig
from hospitality.platform.shift_handover_config import ShiftHandoverConfig
from hospitality.platform.timesheet_config import TimesheetCodes, TimesheetConfig
from hospitality.shared.db import platform_session_scope
from hospitality.shared.tenancy import tenant_context
from hospitality.tools.onboard_tenant import (
    OnboardingError,
    OnboardingResult,
    TenantProfile,
    build_config,
    load_profile,
    main,
    onboard_tenant,
)

pytestmark = pytest.mark.usefixtures("canonical_database")

PILOT_PROFILE_PATH = Path(__file__).resolve().parents[1] / "ops" / "onboarding" / "pilot-hotel.json"

_SLUG = "pilot-hotel-test"


def _profile_data() -> dict[str, Any]:
    return {
        "city": "Almaty",
        "country_code": "KZ",
        "timezone": "Asia/Almaty",
        "default_language": "ru",
        "request_reminder_after_minutes": 30,
        "categories": [
            {
                "key": "housekeeping",
                "name": "Уборка и бельё",
                "reminder_after_minutes": 30,
                "hints": "кофе в пакетиках, вода",
            },
            {"key": "fnb", "name": "Room service", "reminder_after_minutes": 10},
        ],
    }


def _profile(**overrides: Any) -> TenantProfile:
    return TenantProfile.model_validate({**_profile_data(), **overrides})


async def _stored_config(slug: str = _SLUG) -> TenantConfig:
    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == slug))
        assert tenant_id is not None
        return await load_tenant_config(session, tenant_id)


# --- профиль пилотного отеля: данные под присмотром CI ----------------------


def test_pilot_profile_matches_schema_and_eight_services() -> None:
    """Шесть служб пилота (issue #123) и две с 25.10 (#475): швейцар и банкетный
    зал — решение основателя."""
    profile = load_profile(PILOT_PROFILE_PATH)

    assert {category.key for category in profile.categories} == {
        "housekeeping",
        "maintenance",
        "it-support",
        "reception",
        "fnb",
        "laundry",
        "doorman",
        "banquet",
    }


def test_pilot_profile_sets_reminder_minutes_for_every_service() -> None:
    """Срок задан осознанно у КАЖДОЙ службы: иначе кабинет пометит просроченным
    всё, что висит дольше базовых 30 минут (spec 0028)."""
    profile = load_profile(PILOT_PROFILE_PATH)

    minutes = {category.key: category.reminder_after_minutes for category in profile.categories}
    assert minutes == {
        "reception": 10,
        "fnb": 10,
        "maintenance": 15,
        "housekeeping": 30,
        "it-support": 30,
        "laundry": 60,
        "doorman": 10,
        "banquet": 60,
    }


def test_pilot_profile_gives_doorman_safe_taxi_and_tv_setup() -> None:
    """Раздел основателя 25.10 (#475): телевизор настраивает швейцар, сломанный —
    IT, поэтому слово стоит у обеих (канон «кофе» ниже). Сейф и такси — только у
    швейцара: второй адрес у того же предмета модель выбирала бы наугад."""
    profile = load_profile(PILOT_PROFILE_PATH)

    def having(word: str) -> set[str]:
        return {c.key for c in profile.categories if c.hints and word in c.hints}

    assert having("телевизор") == {"doorman", "it-support"}
    assert having("сейф") == {"doorman"}
    assert having("такси") == {"doorman"}


def test_pilot_profile_names_coffee_in_two_services() -> None:
    """Живой случай 31.07 («2 пачки кофе»): кофе в пакетиках выдаёт housekeeping,
    сваренный — F&B. Предмет обязан стоять у ОБЕИХ служб, иначе модель угадывает."""
    profile = load_profile(PILOT_PROFILE_PATH)

    with_coffee = {c.key for c in profile.categories if c.hints and "кофе" in c.hints}
    assert with_coffee == {"housekeeping", "fnb"}


def test_pilot_profile_hints_pass_config_schema() -> None:
    """Профиль целиком проходит схему конфига (длина подсказок, формат ключей):
    опечатка в данных обязана падать в CI, а не на живом отеле."""
    profile = load_profile(PILOT_PROFILE_PATH)

    config = build_config(profile, reception_phone=None, previous=None)

    assert len(config.category_hints) == len(profile.categories)
    assert config.min_reminder_delay() == timedelta(minutes=10)


def test_load_profile_rejects_unknown_field(tmp_path: Path) -> None:
    """Опечатка в имени поля — отказ, а не молча проигнорированная настройка."""
    path = tmp_path / "hotel.json"
    path.write_text(json.dumps({**_profile_data(), "timezon": "Asia/Almaty"}), encoding="utf-8")

    with pytest.raises(OnboardingError, match="схеме профиля"):
        load_profile(path)


def test_load_profile_requires_explicit_base_reminder(tmp_path: Path) -> None:
    """Забытая строка не должна означать «напоминания выключены»: это решение."""
    data = _profile_data()
    del data["request_reminder_after_minutes"]
    path = tmp_path / "hotel.json"
    path.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(OnboardingError, match="схеме профиля"):
        load_profile(path)


def test_load_profile_reports_missing_file(tmp_path: Path) -> None:
    with pytest.raises(OnboardingError, match="Не читается"):
        load_profile(tmp_path / "no-such-file.json")


def test_load_profile_rejects_data_that_schema_of_config_forbids(tmp_path: Path) -> None:
    """Отказ схемы конфига (подсказка длиннее предела, кривой пояс) обязан
    случиться ДО обращения к БД: иначе тенант и категории уже созданы."""
    data = _profile_data()
    data["categories"][0]["hints"] = "к" * 500
    path = tmp_path / "hotel.json"
    path.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(OnboardingError, match="валидный конфиг тенанта"):
        load_profile(path)


def test_build_config_rejects_too_long_reception_phone() -> None:
    """Телефон приходит аргументом команды — его отказ тоже текстом, не трассировкой."""
    with pytest.raises(OnboardingError, match="валидный конфиг тенанта"):
        build_config(_profile(), reception_phone="+7" * 40, previous=None)


@pytest.mark.parametrize("dial", ["0a", "+0", "0 ", "1234567"])
def test_build_config_rejects_non_digit_room_dial(dial: str) -> None:
    """Цифра из номера встаёт в фразу «наберите {…}» (spec 0034 §3) — только цифры."""
    with pytest.raises(OnboardingError, match="валидный конфиг тенанта"):
        build_config(_profile(), reception_phone=None, previous=None, reception_room_dial=dial)


def test_build_config_takes_auto_checkout_grace_from_profile() -> None:
    """Запас автовыезда (spec 0043 §2.1) — из профиля: повторный онбординг его не
    сотрёт, а профиль без поля (до #225) даёт платформенные 2 часа, не «выключено»."""
    assert (
        build_config(_profile(), reception_phone=None, previous=None).stay_auto_checkout_grace_hours
        == 2
    )
    configured = build_config(
        _profile(stay_auto_checkout_grace_hours=6), reception_phone=None, previous=None
    )
    assert configured.stay_auto_checkout_grace_hours == 6
    disabled = build_config(
        _profile(stay_auto_checkout_grace_hours=None), reception_phone=None, previous=configured
    )
    assert disabled.stay_auto_checkout_grace() is None
    assert load_profile(PILOT_PROFILE_PATH).stay_auto_checkout_grace_hours == 2


def test_build_config_takes_pms_fields_from_profile_or_keeps_previous() -> None:
    """Расчётный час и источник проживаний (spec 0058 §3): профиль задаёт, а профиль
    без этих строк не возвращает отель с выгрузкой Opera на ручное и не сдвигает час."""
    fresh = build_config(_profile(), reception_phone=None, previous=None)
    assert (fresh.stay_checkout_hour, fresh.pms_source, fresh.pms_snapshot_interval_minutes) == (
        12,
        "manual",
        5,
    )
    configured = build_config(
        _profile(
            stay_checkout_hour=11, pms_source="opera_report", pms_snapshot_interval_minutes=10
        ),
        reception_phone=None,
        previous=None,
    )
    rebuilt = build_config(_profile(), reception_phone=None, previous=configured)
    assert (rebuilt.stay_checkout_hour, rebuilt.pms_source) == (11, "opera_report")
    assert rebuilt.pms_snapshot_interval_minutes == 10
    switched_back = build_config(
        _profile(pms_source="manual"), reception_phone=None, previous=configured
    )
    assert switched_back.pms_source == "manual"


def test_build_config_takes_act_executor_from_profile_or_keeps_previous() -> None:
    """Исполнитель черновика АВР (spec 0086 Р-4): из профиля; публичный профиль без ключа
    не стирает реквизиты, вписанные из файла `*.local`."""
    executor = {"name": "ТОО «Отель»", "bin_iin": "123456789012", "address": "Алматы"}

    configured = build_config(_profile(act_executor=executor), reception_phone=None, previous=None)
    rebuilt = build_config(_profile(), reception_phone=None, previous=configured)

    assert build_config(_profile(), reception_phone=None, previous=None).act_executor is None
    assert configured.act_executor is not None
    assert configured.act_executor.model_dump() == executor | {"contact": ""}
    assert rebuilt.act_executor == configured.act_executor


def test_build_config_takes_concierge_city_from_profile_or_keeps_previous() -> None:
    """Город погоды консьержа (spec 0084 §4): профиль задаёт, профиль без строки не стирает."""
    city = {"name": "Almaty", "latitude": 43.2389, "longitude": 76.8897}
    assert build_config(_profile(), reception_phone=None, previous=None).concierge_city is None
    configured = build_config(_profile(concierge_city=city), reception_phone=None, previous=None)
    assert configured.concierge_city is not None
    assert configured.concierge_city.name == "Almaty"
    rebuilt = build_config(_profile(), reception_phone=None, previous=configured)
    assert rebuilt.concierge_city == configured.concierge_city


@pytest.mark.parametrize(
    "overrides",
    [
        {"stay_checkout_hour": 24},
        {"pms_snapshot_interval_minutes": 2},
        {"pms_source": "opera"},
        {"concierge_city": {"name": "Almaty", "latitude": 91, "longitude": 76.9}},
    ],
)
def test_load_profile_rejects_pms_fields_out_of_range(
    tmp_path: Path, overrides: dict[str, Any]
) -> None:
    path = tmp_path / "profile.json"
    path.write_text(json.dumps({**_profile_data(), **overrides}), encoding="utf-8")
    with pytest.raises(OnboardingError):
        load_profile(path)


def test_build_config_takes_data_owner_from_profile_or_keeps_previous() -> None:
    """Собственник данных гостей (spec 0029 §11): из профиля; публичный профиль без ключа
    не стирает юрлицо, вписанное из файла `*.local`, — иначе политика молча потеряла бы
    наименование и БИН отеля."""
    owner = {"name": "ТОО «Отель»", "bin_iin": "123456789012"}

    configured = build_config(_profile(data_owner=owner), reception_phone=None, previous=None)
    rebuilt = build_config(_profile(), reception_phone=None, previous=configured)

    assert build_config(_profile(), reception_phone=None, previous=None).data_owner is None
    assert configured.data_owner is not None
    assert configured.data_owner.model_dump() == owner
    assert rebuilt.data_owner == configured.data_owner


def test_load_profile_rejects_malformed_owner_bin(tmp_path: Path) -> None:
    """БИН — ровно 12 цифр: опечатка в номере, опубликованном в политике, — неправда гостю."""
    path = tmp_path / "profile.json"
    owner = {"name": "ТОО «Отель»", "bin_iin": "12345678901"}
    path.write_text(json.dumps({**_profile_data(), "data_owner": owner}), encoding="utf-8")
    with pytest.raises(OnboardingError):
        load_profile(path)


def test_build_config_keeps_stalled_delays() -> None:
    """Сроки «долго в работе» пишет `request_reminders --stalled`, профиль их
    не знает: повторный онбординг переносит их, а не выключает молча."""
    previous = build_config(_profile(), reception_phone=None, previous=None).model_copy(
        update={
            "request_stalled_after_minutes": 240,
            "request_stalled_minutes_by_category": {"maintenance": 360},
        }
    )
    rebuilt = build_config(_profile(), reception_phone=None, previous=previous)
    assert rebuilt.request_stalled_after_minutes == 240
    assert rebuilt.request_stalled_minutes_by_category == {"maintenance": 360}
    fresh = build_config(_profile(), reception_phone=None, previous=None)
    assert fresh.min_stalled_delay() is None


def test_build_config_keeps_whatsapp_templates() -> None:
    """Шаблоны WhatsApp пишутся по рунбуку канала (spec 0102 §4.3), профиль их не
    знает: повторный онбординг не должен молча оставить гостя без уведомлений."""
    templates = {"request_done": WhatsAppTemplate(name="request_done", languages=("ru", "en"))}
    previous = build_config(_profile(), reception_phone=None, previous=None).model_copy(
        update={"whatsapp_templates": templates}
    )
    rebuilt = build_config(_profile(), reception_phone=None, previous=previous)
    assert rebuilt.whatsapp_templates == templates


def _room_service_data(category_key: str = "fnb", *, enabled: bool = True) -> dict[str, Any]:
    return {
        "enabled": enabled,
        "catalogs": {
            "restaurant": {
                "category_key": category_key,
                "service_charge_percent": 10,
                "delivery_note": {"en": "Cooked after payment, 30–40 min"},
            }
        },
    }


def test_build_config_takes_room_service_from_profile() -> None:
    config = build_config(
        _profile(room_service=_room_service_data()), reception_phone=None, previous=None
    )

    restaurant = config.room_service_catalog("restaurant")
    assert restaurant is not None
    assert (restaurant.category_key, restaurant.service_charge_percent) == ("fnb", Decimal(10))
    assert config.room_service_catalog("shop") is None


def test_load_profile_rejects_room_service_with_unknown_service(tmp_path: Path) -> None:
    """spec 0038 §6: служба каталога не из категорий отеля — ошибка конфига ДО базы:
    заказ ушёл бы в службу, которой у отеля нет."""
    path = tmp_path / "profile.json"
    path.write_text(
        json.dumps({**_profile_data(), "room_service": _room_service_data("kitchen")}),
        encoding="utf-8",
    )

    with pytest.raises(OnboardingError, match="служба 'kitchen'"):
        load_profile(path)


# --- команда ----------------------------------------------------------------


async def test_onboarding_creates_tenant_categories_and_config() -> None:
    """DoD #123: у тенанта появляются службы, сроки, телефон и подсказки."""
    result = await onboard_tenant(
        slug=_SLUG,
        name="Pilot Hotel",
        profile=_profile(),
        reception_phone="+7 727 000 00 00",
        escalation_category_key="housekeeping",
    )

    assert result.tenant_created is True
    assert sorted(result.categories_created) == ["fnb", "housekeeping"]
    config = await _stored_config()
    assert config.reception_phone == "+7 727 000 00 00"
    assert config.request_reminder_minutes_by_category == {"housekeeping": 30, "fnb": 10}
    assert config.category_hints == {"housekeeping": "кофе в пакетиках, вода"}
    with tenant_context(result.tenant_id):
        assert [category.key for category in await list_categories()] == ["fnb", "housekeeping"]


async def test_onboarding_is_idempotent() -> None:
    """Повторный запуск ничего не дублирует: команда живёт на живом отеле."""
    first = await onboard_tenant(
        slug=_SLUG,
        name="Pilot Hotel",
        profile=_profile(),
        reception_phone="+7 727 000 00 00",
        reception_room_dial="0",
        escalation_category_key="housekeeping",
    )

    second = await onboard_tenant(slug=_SLUG, name=None, profile=_profile(), reception_phone=None)

    assert second.tenant_id == first.tenant_id
    assert second.tenant_created is False
    assert second.categories_created == ()
    assert sorted(second.categories_existing) == ["fnb", "housekeeping"]
    # Телефон и цифра не переданы повторно — прежние сохранены, а не стёрты.
    assert (await _stored_config()).reception_phone == "+7 727 000 00 00"
    assert (await _stored_config()).reception_room_dial == "0"


async def test_onboarding_keeps_escalation_category_of_existing_tenant() -> None:
    """spec 0039 §2.3: служба эскалаций переживает повторный онбординг без флага —
    стёртая молча, она вернула бы отелю без бота эскалации в никуда."""
    await onboard_tenant(
        slug=_SLUG,
        name="Pilot Hotel",
        profile=_profile(),
        reception_phone=None,
        escalation_category_key="housekeeping",
    )

    await onboard_tenant(slug=_SLUG, name=None, profile=_profile(), reception_phone=None)

    assert (await _stored_config()).escalation_category_key == "housekeeping"


async def test_onboarding_rejects_escalation_category_the_hotel_does_not_have() -> None:
    """Опечатка в `--escalation-category` падает на онбординге, а не тихим
    `escalation_request_skipped` в рантайме: у отеля без бота это пропавшее ЧП.
    Конфиг при этом не записывается."""
    with pytest.raises(OnboardingError, match="Категории «recepton» у отеля нет"):
        await onboard_tenant(
            slug=_SLUG,
            name="Pilot Hotel",
            profile=_profile(),
            reception_phone=None,
            escalation_category_key="recepton",
        )

    async with platform_session_scope() as session:
        tenant = await session.scalar(select(Tenant).where(Tenant.slug == _SLUG))
    assert tenant is not None
    assert tenant.config is None


async def test_carried_escalation_category_without_its_service_is_named_as_such() -> None:
    """Службу из прежнего конфига удалили руками — повторный онбординг без флага
    отказывает, но говорит о прежнем конфиге, а не об опечатке во флаге, которого
    оператор не передавал."""
    await onboard_tenant(
        slug=_SLUG,
        name="Pilot Hotel",
        profile=_profile(),
        reception_phone=None,
        escalation_category_key="housekeeping",
    )
    config = await _stored_config()
    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == _SLUG))
        assert tenant_id is not None
        await store_tenant_config(
            session, tenant_id, config.model_copy(update={"escalation_category_key": "security"})
        )

    with pytest.raises(OnboardingError, match="«security» из прежнего конфига"):
        await onboard_tenant(slug=_SLUG, name=None, profile=_profile(), reception_phone=None)


async def test_onboarding_without_escalation_choice_refuses_before_writing() -> None:
    """#786: без службы эскалаций и без явного «только Telegram» гость, которому
    нужен человек, виден только в Telegram — новый отель так не заводится.
    Отказ до записи: ни тенанта, ни категорий без конфига."""
    with pytest.raises(OnboardingError, match="--escalation-telegram-only") as refusal:
        await onboard_tenant(
            slug=_SLUG, name="Pilot Hotel", profile=_profile(), reception_phone=None
        )

    assert "Службы профиля: housekeeping, fnb" in str(refusal.value)
    async with platform_session_scope() as session:
        assert await session.scalar(select(Tenant.id).where(Tenant.slug == _SLUG)) is None


async def test_telegram_only_is_an_explicit_choice_that_survives_repeat_onboarding() -> None:
    """`--escalation-telegram-only` — законный выбор: ключа нет, дыры нет, повтор без
    флага его сохраняет; служба, переданная потом, его снимает."""
    await onboard_tenant(
        slug=_SLUG,
        name="Pilot Hotel",
        profile=_profile(),
        reception_phone=None,
        escalation_telegram_only=True,
    )
    stored = await _stored_config()
    assert (stored.escalation_category_key, stored.escalation_telegram_only) == (None, True)
    assert stored.escalation_choice_missing is False

    await onboard_tenant(slug=_SLUG, name=None, profile=_profile(), reception_phone=None)
    assert (await _stored_config()).escalation_telegram_only is True

    await onboard_tenant(
        slug=_SLUG,
        name=None,
        profile=_profile(),
        reception_phone=None,
        escalation_category_key="housekeeping",
    )
    stored = await _stored_config()
    assert (stored.escalation_category_key, stored.escalation_telegram_only) == (
        "housekeeping",
        False,
    )


async def test_existing_hotel_without_escalation_choice_is_refused_on_repeat() -> None:
    """Отель, заведённый до #786 без службы, повтор онбординга без флага не проходит
    и прежний конфиг не трогает: выбор делает оператор, а не умолчание."""
    await onboard_tenant(
        slug=_SLUG,
        name="Pilot Hotel",
        profile=_profile(),
        reception_phone="+7 727 000 00 00",
        escalation_telegram_only=True,
    )
    config = await _stored_config()
    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == _SLUG))
        assert tenant_id is not None
        await store_tenant_config(
            session, tenant_id, config.model_copy(update={"escalation_telegram_only": False})
        )

    with pytest.raises(OnboardingError, match="Не выбрана служба эскалаций"):
        await onboard_tenant(slug=_SLUG, name=None, profile=_profile(), reception_phone=None)

    assert (await _stored_config()).escalation_choice_missing is True


async def test_onboarding_keeps_staff_chats_of_existing_tenant() -> None:
    """Чаты служб задаёт отдельная операция (`tools/staff_routing`) — онбординг
    их переносит как есть, иначе повторный запуск обрывает уведомления."""
    await onboard_tenant(
        slug=_SLUG,
        name="Pilot Hotel",
        profile=_profile(),
        reception_phone=None,
        escalation_category_key="housekeeping",
    )
    config = await _stored_config()
    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == _SLUG))
        assert tenant_id is not None
        await store_tenant_config(
            session, tenant_id, config.model_copy(update={"staff_chats_by_category": {"fnb": "-1"}})
        )

    await onboard_tenant(slug=_SLUG, name=None, profile=_profile(), reception_phone=None)

    assert (await _stored_config()).staff_chats_by_category == {"fnb": "-1"}


async def test_onboarding_keeps_daily_summary_settings_of_existing_tenant() -> None:
    """Настройки утренней сводки задаёт отдельная операция (`tools/daily_summary`,
    spec 0035 §8) — онбординг их переносит как есть.

    Без переноса правка профиля отеля молча выключала бы утреннее сообщение:
    чат обнулился бы, а менеджер узнал бы об этом, не получив сводку.
    """
    await onboard_tenant(
        slug=_SLUG,
        name="Pilot Hotel",
        profile=_profile(),
        reception_phone=None,
        escalation_category_key="housekeeping",
    )
    config = await _stored_config()
    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == _SLUG))
        assert tenant_id is not None
        await store_tenant_config(
            session,
            tenant_id,
            config.model_copy(
                update={"daily_summary_chat_id": "-100777", "daily_summary_local_time": "08:15"}
            ),
        )

    await onboard_tenant(slug=_SLUG, name=None, profile=_profile(), reception_phone=None)

    stored = await _stored_config()
    assert stored.daily_summary_chat_id == "-100777"
    assert stored.daily_summary_local_time == "08:15"


async def test_onboarding_keeps_hotel_facts_of_existing_tenant() -> None:
    """Справочник отеля пишет менеджер, а не файл профиля (spec 0036 §10) —
    онбординг переносит его как есть.

    Без переноса повторный онбординг (документированная правка профиля отеля,
    `docs/runbooks/tenant-onboarding.md`) молча стирал бы до 30 фактов, которые
    менеджер набирал руками: узнали бы об этом по тому, что бот перестал знать
    про Wi-Fi.
    """
    await onboard_tenant(
        slug=_SLUG,
        name="Pilot Hotel",
        profile=_profile(),
        reception_phone=None,
        escalation_category_key="housekeeping",
    )
    config = await _stored_config()
    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == _SLUG))
        assert tenant_id is not None
        await store_tenant_config(
            session,
            tenant_id,
            config.model_copy(
                update={"hotel_facts": [HotelFact(topic="Wi-Fi", answer="Сеть Grand-Guest")]}
            ),
        )

    await onboard_tenant(slug=_SLUG, name=None, profile=_profile(), reception_phone=None)

    stored = await _stored_config()
    assert [fact.topic for fact in stored.hotel_facts] == ["Wi-Fi"], (
        f"справочник стёрт повторным онбордингом: {stored.hotel_facts}"
    )


async def test_onboarding_keeps_room_service_of_existing_tenant() -> None:
    """spec 0038 §6: профиль без `room_service` (публичный, без сбора пилота) не
    стирает настроенный room service; явный `"enabled": false` — выключает."""
    with_room_service = _profile(room_service=_room_service_data())
    await onboard_tenant(
        slug=_SLUG,
        name="Pilot Hotel",
        profile=with_room_service,
        reception_phone=None,
        escalation_category_key="housekeeping",
    )

    await onboard_tenant(slug=_SLUG, name=None, profile=_profile(), reception_phone=None)

    assert (await _stored_config()).room_service == with_room_service.room_service

    disabled = _profile(room_service=_room_service_data(enabled=False))
    await onboard_tenant(slug=_SLUG, name=None, profile=disabled, reception_phone=None)

    assert (await _stored_config()).room_service_catalog("restaurant") is None


async def test_onboarding_keeps_mentor_flag_of_existing_tenant() -> None:
    """Раздел «Наставник» включают руками (spec 0048 §2) — повторный онбординг его не выключает
    и не сбрасывает настройки экзамена (§12); так же — «Предложить идею» (spec 0071 §2)."""
    await onboard_tenant(
        slug=_SLUG,
        name="Pilot Hotel",
        profile=_profile(),
        reception_phone=None,
        escalation_category_key="housekeeping",
    )
    config = await _stored_config()
    assert (config.mentor_enabled, config.ideas_enabled) == (False, False)
    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == _SLUG))
        assert tenant_id is not None
        await store_tenant_config(
            session,
            tenant_id,
            config.model_copy(
                update={
                    "mentor_enabled": True,
                    "ideas_enabled": True,
                    "mentor_exam_question_count": 15,
                    "mentor_exam_pass_percent": 80,
                }
            ),
        )

    await onboard_tenant(slug=_SLUG, name=None, profile=_profile(), reception_phone=None)

    stored = await _stored_config()
    assert (stored.mentor_enabled, stored.ideas_enabled) == (True, True)
    assert (stored.mentor_exam_question_count, stored.mentor_exam_pass_percent) == (15, 80)


async def test_onboarding_keeps_guest_feedback_flag_of_existing_tenant() -> None:
    """Оценки гостя включают руками по слову основателя (spec 0076 §4.4, §7) —
    повторный онбординг их не выключает (класс #177)."""
    await onboard_tenant(
        slug=_SLUG,
        name="Pilot Hotel",
        profile=_profile(),
        reception_phone=None,
        escalation_category_key="housekeeping",
    )
    config = await _stored_config()
    assert config.guest_feedback_enabled is False
    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == _SLUG))
        assert tenant_id is not None
        await store_tenant_config(
            session, tenant_id, config.model_copy(update={"guest_feedback_enabled": True})
        )

    await onboard_tenant(slug=_SLUG, name=None, profile=_profile(), reception_phone=None)

    assert (await _stored_config()).guest_feedback_enabled is True


async def test_onboarding_keeps_city_guide_flag_of_existing_tenant() -> None:
    """Справочник города включают руками (spec 0085 §5) — повторный онбординг его не
    выключает (класс #177)."""
    await onboard_tenant(
        slug=_SLUG,
        name="Pilot Hotel",
        profile=_profile(),
        reception_phone=None,
        escalation_category_key="housekeeping",
    )
    config = await _stored_config()
    assert config.city_guide_enabled is False
    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == _SLUG))
        assert tenant_id is not None
        await store_tenant_config(
            session, tenant_id, config.model_copy(update={"city_guide_enabled": True})
        )

    await onboard_tenant(slug=_SLUG, name=None, profile=_profile(), reception_phone=None)

    assert (await _stored_config()).city_guide_enabled is True


@pytest.mark.parametrize(
    ("flag", "default"),
    [
        ("staff_help_enabled", False),
        ("memo_format_enabled", True),
        ("mentor_voice_enabled", False),
        ("mentor_lesson_enabled", False),
        ("mentor_kazakh_enabled", False),
        ("mentor_welcome_enabled", False),
    ],
)
async def test_onboarding_keeps_ai_helper_switches_of_existing_tenant(
    flag: str, default: bool
) -> None:
    """«Помощник» и «Оформить» переключает суперадмин на «Разделах отеля» (spec 0094 §2),
    голос (spec 0110 §5), урок дня (spec 0114 §2), казахский язык (spec 0116 §2) и
    Welcome-тренинг (spec 0118) «Наставника» включают руками — повторный онбординг их не
    возвращает к умолчанию (класс #177)."""
    await onboard_tenant(
        slug=_SLUG,
        name="Pilot Hotel",
        profile=_profile(),
        reception_phone=None,
        escalation_category_key="housekeeping",
    )
    config = await _stored_config()
    assert getattr(config, flag) is default
    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == _SLUG))
        assert tenant_id is not None
        await store_tenant_config(session, tenant_id, config.model_copy(update={flag: not default}))

    await onboard_tenant(slug=_SLUG, name=None, profile=_profile(), reception_phone=None)

    assert getattr(await _stored_config(), flag) is not default


async def test_onboarding_keeps_cabinet_sections_of_existing_tenant() -> None:
    """Набор разделов задают командой или экраном суперадмина (spec 0087) — повторный
    онбординг его не стирает (класс #177): иначе отель, которому показывали четыре раздела,
    после правки профиля молча увидел бы все."""
    await onboard_tenant(
        slug=_SLUG,
        name="Pilot Hotel",
        profile=_profile(),
        reception_phone=None,
        escalation_telegram_only=True,
    )
    config = await _stored_config()
    assert config.cabinet_sections is None
    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == _SLUG))
        assert tenant_id is not None
        await store_tenant_config(
            session,
            tenant_id,
            config.model_copy(update={"cabinet_sections": ("handover", "ideas", "memos")}),
        )

    await onboard_tenant(slug=_SLUG, name=None, profile=_profile(), reception_phone=None)

    assert (await _stored_config()).cabinet_sections == ("handover", "ideas", "memos")


async def test_onboarding_keeps_timesheet_settings_of_existing_tenant() -> None:
    """Флаг табеля и правила расчёта (spec 0096 §5, §9) в профиле отеля не живут — повторный
    онбординг их не стирает (класс #177): иначе табель молча выключился бы, а коды дня
    1С отеля вернулись бы к умолчаниям."""
    await onboard_tenant(
        slug=_SLUG,
        name="Pilot Hotel",
        profile=_profile(),
        reception_phone=None,
        escalation_telegram_only=True,
    )
    config = await _stored_config()
    assert (config.timesheet_enabled, config.timesheet) == (False, TimesheetConfig())
    rules = TimesheetConfig(
        count_mode="fact",
        trial=False,
        codes=TimesheetCodes(worked="Р"),
        correction_reasons=("Забыл(а) отметиться", "Другое"),
    )
    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == _SLUG))
        assert tenant_id is not None
        await store_tenant_config(
            session,
            tenant_id,
            config.model_copy(update={"timesheet_enabled": True, "timesheet": rules}),
        )

    await onboard_tenant(slug=_SLUG, name=None, profile=_profile(), reception_phone=None)

    stored = await _stored_config()
    assert (stored.timesheet_enabled, stored.timesheet) == (True, rules)


async def test_onboarding_keeps_erased_staff_retention_of_existing_tenant() -> None:
    """Срок до обезличивания стёртой учётки (spec 0105 §2.1) в профиле не живёт — повторный
    онбординг его не возвращает к 90 дням (класс #177)."""
    await onboard_tenant(
        slug=_SLUG,
        name="Pilot Hotel",
        profile=_profile(),
        reception_phone=None,
        escalation_telegram_only=True,
    )
    config = await _stored_config()
    assert config.erased_staff_retention_days == 90
    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == _SLUG))
        assert tenant_id is not None
        await store_tenant_config(
            session, tenant_id, config.model_copy(update={"erased_staff_retention_days": 180})
        )

    await onboard_tenant(slug=_SLUG, name=None, profile=_profile(), reception_phone=None)

    assert (await _stored_config()).erased_staff_retention_days == 180


async def test_onboarding_keeps_memo_settings_of_existing_tenant() -> None:
    """Флаг записок, шаблоны менеджера, срок хранения и праздники (spec 0077 §6–§8) в профиле
    отеля не живут — повторный онбординг их не стирает (класс #177): иначе срок объяснения
    считался бы без праздников, а записки удалялись бы раньше срока отеля."""
    await onboard_tenant(
        slug=_SLUG,
        name="Pilot Hotel",
        profile=_profile(),
        reception_phone=None,
        escalation_category_key="housekeeping",
    )
    config = await _stored_config()
    assert (config.memos_enabled, config.memo_retention_days, config.holidays) == (False, 1095, ())
    assert config.memo_digest_local_time == "09:00"
    assert [template.key for template in config.memo_templates] == [
        "purchase",
        "malfunction",
        "shift_swap",
    ]
    assert config.document_logo_file_id is None
    assert config.cabinet_mark == CabinetMark()
    assert config.cabinet_phone_background == "pattern"
    assert config.memo_acknowledgements_enabled is False
    assert config.memo_attachments_enabled is False
    assert config.memo_archive_selection_enabled is False
    custom = MemoTemplate(
        key="overtime", title="О переработке", body="Кто, когда, сколько часов: …"
    )
    assert (config.memo_deposit_refund_enabled, config.memo_deposit_refund) == (False, None)
    assert (config.memo_revisions_enabled, config.memo_approver_ids) == (False, ())
    approver_ids = (uuid.uuid4(),)
    deposit = DepositRefundTemplate(
        tiers=(DepositTier(within_days=7, percent=50),),
        check_ids=(uuid.uuid4(),),
        decider_id=uuid.uuid4(),
        execute_ids=(uuid.uuid4(),),
    )
    assert (config.memo_routes_enabled, config.memo_routes) == (False, ())
    assert config.memo_payout_routes_enabled is False
    assert config.memo_execution_chains == ExecutionChains()
    assert config.memo_banquets == MemoBanquetSettings()
    payment = MemoRoute(
        key="payment",
        kind=MemoRouteKind.PAYMENT,
        steps=(MemoRouteStep(title="Главный бухгалтер", people_ids=(uuid.uuid4(),)),),
    )
    payout = MemoRoute(
        key="payout",
        kind=MemoRouteKind.PAYOUT,
        title="Доплаты",
        body="Кому: …",
        author_ids=(uuid.uuid4(),),
        steps=payment.steps,
    )
    kassa = ExecutionStep(
        key="kassa",
        title="Касса",
        people_ids=(uuid.uuid4(),),
        document=ExecutionDocument.CASH_ORDER,
    )
    chains = ExecutionChains(cash=(kassa,), payroll=(kassa.model_copy(update={"key": "till"}),))
    banquets = MemoBanquetSettings(
        author_ids=(uuid.uuid4(),),
        standard_approver_id=uuid.uuid4(),
        calendar_shows_pending=True,
        calendar_service_keys=("housekeeping",),
    )
    logo_id = uuid.uuid4()
    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == _SLUG))
        assert tenant_id is not None
        await store_tenant_config(
            session,
            tenant_id,
            config.model_copy(
                update={
                    "memos_enabled": True,
                    "memo_templates": (custom,),
                    "memo_retention_days": 2000,
                    "holidays": (date(2026, 12, 16), date(2027, 1, 1)),
                    "memo_digest_local_time": "08:30",
                    "document_logo_file_id": logo_id,
                    "cabinet_mark": CabinetMark(background="navy", app_name="Отель"),
                    "cabinet_phone_background": "almaty",
                    "memo_acknowledgements_enabled": True,
                    "memo_attachments_enabled": True,
                    "memo_archive_selection_enabled": True,
                    "memo_deposit_refund_enabled": True,
                    "memo_deposit_refund": deposit,
                    "memo_revisions_enabled": True,
                    "memo_approver_ids": approver_ids,
                    "memo_routes_enabled": True,
                    "memo_payout_routes_enabled": True,
                    "memo_routes": (payment, payout),
                    "memo_execution_chains": chains,
                    "memo_banquets": banquets,
                }
            ),
        )

    await onboard_tenant(slug=_SLUG, name=None, profile=_profile(), reception_phone=None)

    stored = await _stored_config()
    assert (stored.memos_enabled, stored.memo_templates, stored.memo_retention_days) == (
        True,
        (custom,),
        2000,
    )
    assert stored.holidays == (date(2026, 12, 16), date(2027, 1, 1))
    assert stored.memo_digest_local_time == "08:30"
    assert stored.document_logo_file_id == logo_id
    assert stored.cabinet_mark == CabinetMark(background="navy", app_name="Отель")
    assert stored.cabinet_phone_background == "almaty"
    assert stored.memo_acknowledgements_enabled is True
    assert stored.memo_attachments_enabled is True
    assert stored.memo_archive_selection_enabled is True
    assert (stored.memo_deposit_refund_enabled, stored.memo_deposit_refund) == (True, deposit)
    assert (stored.memo_revisions_enabled, stored.memo_approver_ids) == (True, approver_ids)
    assert (stored.memo_routes_enabled, stored.memo_routes) == (True, (payment, payout))
    assert stored.memo_payout_routes_enabled is True and stored.memo_execution_chains == chains
    assert stored.memo_banquets == banquets


async def test_onboarding_keeps_sales_settings_of_existing_tenant() -> None:
    """Флаг и правила отдела продаж (spec 0098 §10) в профиле отеля не живут — повторный
    онбординг их не стирает (класс #177): иначе раздел выключился бы, а порог группы и
    причины отказа вернулись бы к умолчаниям."""
    await onboard_tenant(
        slug=_SLUG,
        name="Pilot Hotel",
        profile=_profile(),
        reception_phone=None,
        escalation_category_key="housekeeping",
    )
    config = await _stored_config()
    assert (config.sales_enabled, config.sales) == (False, SalesConfig())
    rules = SalesConfig(group_min_rooms=8, booking_category_key="housekeeping", comp_rooms_per=15)
    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == _SLUG))
        assert tenant_id is not None
        await store_tenant_config(
            session, tenant_id, config.model_copy(update={"sales_enabled": True, "sales": rules})
        )

    await onboard_tenant(slug=_SLUG, name=None, profile=_profile(), reception_phone=None)

    stored = await _stored_config()
    assert (stored.sales_enabled, stored.sales) == (True, rules)


async def test_onboarding_keeps_review_reply_settings_of_existing_tenant() -> None:
    """«Ответы на отзывы» (spec 0111 §4): флаг ставит суперадмин, подпись, запреты и образцы —
    менеджер отеля; профиль их не несёт — повторный онбординг блок не стирает (класс #177)."""
    await onboard_tenant(
        slug=_SLUG,
        name="Pilot Hotel",
        profile=_profile(),
        reception_phone=None,
        escalation_category_key="housekeeping",
    )
    config = await _stored_config()
    assert config.review_replies == ReviewRepliesConfig()
    settings = ReviewRepliesConfig(enabled=True, forbidden=("не обещать",), contact_line="Пишите")
    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == _SLUG))
        assert tenant_id is not None
        await store_tenant_config(
            session, tenant_id, config.model_copy(update={"review_replies": settings})
        )

    await onboard_tenant(slug=_SLUG, name=None, profile=_profile(), reception_phone=None)

    assert (await _stored_config()).review_replies == settings


async def test_onboarding_keeps_shift_handover_settings_of_existing_tenant() -> None:
    """Передача смены (spec 0103 §9): флаг, смены и банки отеля задаёт суперадмин на сервере
    отеля, профиль их не несёт — повторный онбординг блок не стирает (класс #177)."""
    await onboard_tenant(
        slug=_SLUG,
        name="Pilot Hotel",
        profile=_profile(),
        reception_phone=None,
        escalation_category_key="housekeeping",
    )
    config = await _stored_config()
    assert config.shift_handover == ShiftHandoverConfig()
    rules = ShiftHandoverConfig(enabled=True, banks=("Банк Альфа", "Банк Бета"), trial=False)
    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == _SLUG))
        assert tenant_id is not None
        await store_tenant_config(
            session, tenant_id, config.model_copy(update={"shift_handover": rules})
        )

    await onboard_tenant(slug=_SLUG, name=None, profile=_profile(), reception_phone=None)

    assert (await _stored_config()).shift_handover == rules


async def test_onboarding_keeps_guest_chat_look_of_existing_tenant() -> None:
    """Вид гостевого чата выбирает менеджер в кабинете (spec 0066 §3) — онбординг его не стирает."""
    await onboard_tenant(
        slug=_SLUG,
        name="Pilot Hotel",
        profile=_profile(),
        reception_phone=None,
        escalation_category_key="housekeeping",
    )
    config = await _stored_config()
    assert config.guest_chat_look == GuestChatLook()
    chosen = GuestChatLook(palette="emerald", pattern="quiet", logo_file_id=uuid.uuid4())
    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == _SLUG))
        assert tenant_id is not None
        await store_tenant_config(
            session, tenant_id, config.model_copy(update={"guest_chat_look": chosen})
        )

    await onboard_tenant(slug=_SLUG, name=None, profile=_profile(), reception_phone=None)

    assert (await _stored_config()).guest_chat_look == chosen


async def test_onboarding_reports_categories_outside_profile() -> None:
    """Лишнюю категорию онбординг не удаляет (за ней могут стоять заявки), но
    обязан о ней сказать: она остаётся живым адресом доставки."""
    result = await onboard_tenant(
        slug=_SLUG,
        name="Pilot Hotel",
        profile=_profile(),
        reception_phone=None,
        escalation_category_key="housekeeping",
    )
    with tenant_context(result.tenant_id):
        await create_category(RequestCategoryCreate(key="spa", name="СПА"))

    again = await onboard_tenant(slug=_SLUG, name=None, profile=_profile(), reception_phone=None)

    assert again.categories_extra == ("spa",)


async def test_onboarding_refuses_to_create_tenant_without_name() -> None:
    """Опечатка в --tenant-slug не должна молча плодить пустых тенантов."""
    with pytest.raises(OnboardingError, match="--name"):
        await onboard_tenant(slug="typo-hotel", name=None, profile=_profile(), reception_phone=None)

    async with platform_session_scope() as session:
        assert await session.scalar(select(Tenant.id).where(Tenant.slug == "typo-hotel")) is None


def _stub_onboarding(
    monkeypatch: pytest.MonkeyPatch, result: OnboardingResult | OnboardingError
) -> list[dict[str, Any]]:
    """Подменить работу с БД заглушкой; вернуть журнал вызовов.

    `main` синхронный и сам зовёт `asyncio.run` — в БД он в тесте не ходит
    (чужой event loop), как в тестах `staff_routing`: здесь проверяются разбор
    аргументов и отчёт оператору, а работа с БД покрыта тестами выше.
    """
    calls: list[dict[str, Any]] = []

    async def fake(**kwargs: Any) -> OnboardingResult:
        calls.append(kwargs)
        if isinstance(result, OnboardingError):
            raise result
        return result

    monkeypatch.setattr("hospitality.tools.onboard_tenant.onboard_tenant", fake)
    return calls


def _pilot_result() -> OnboardingResult:
    profile = load_profile(PILOT_PROFILE_PATH)
    return OnboardingResult(
        tenant_id=uuid.uuid4(),
        tenant_created=True,
        categories_created=tuple(category.key for category in profile.categories),
        categories_existing=(),
        categories_extra=(),
        config=build_config(
            profile,
            reception_phone="+7 727 000 00 00",
            previous=None,
            reception_room_dial="0",
            escalation_category_key="reception",
        ),
    )


def test_main_passes_arguments_and_prints_report(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Сквозной путь оператора: аргументы → отчёт, в котором видно главное."""
    calls = _stub_onboarding(monkeypatch, _pilot_result())

    code = main(
        [
            str(PILOT_PROFILE_PATH),
            "--tenant-slug",
            _SLUG,
            "--name",
            "Pilot Hotel",
            "--reception-phone",
            "+7 727 000 00 00",
            "--reception-room-dial",
            "0",
            "--escalation-category",
            "reception",
        ]
    )

    assert code == 0
    assert calls[0]["slug"] == _SLUG
    assert calls[0]["reception_phone"] == "+7 727 000 00 00"
    assert calls[0]["reception_room_dial"] == "0"
    assert calls[0]["escalation_category_key"] == "reception"
    report = capsys.readouterr().out
    assert "создан" in report
    assert "+7 727 000 00 00" in report
    assert "Ресепшен с телефона в номере: 0" in report
    assert "Служба эскалаций: reception" in report
    assert "laundry: 60 мин" in report
    assert "housekeeping: уборка номера" in report


def test_main_passes_telegram_only_and_reports_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = load_profile(PILOT_PROFILE_PATH)
    result = _pilot_result().model_copy(
        update={
            "config": build_config(
                profile, reception_phone=None, previous=None, escalation_telegram_only=True
            )
        }
    )
    calls = _stub_onboarding(monkeypatch, result)

    assert main([str(PILOT_PROFILE_PATH), "--escalation-telegram-only"]) == 0

    assert calls[0]["escalation_telegram_only"] is True
    assert calls[0]["escalation_category_key"] is None
    assert "Служба эскалаций — только Telegram" in capsys.readouterr().out


def test_main_refuses_both_escalation_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    """Служба и «только Telegram» взаимоисключающие — противоречивый выбор не доходит до БД."""
    calls = _stub_onboarding(monkeypatch, _pilot_result())

    with pytest.raises(SystemExit) as exit_info:
        main(
            [
                str(PILOT_PROFILE_PATH),
                "--escalation-category",
                "reception",
                "--escalation-telegram-only",
            ]
        )

    assert exit_info.value.code == 2
    assert calls == []


def test_main_warns_when_reception_phone_is_missing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Без телефона неавторизованный гость в веб-чате получит отказ «в никуда»
    (spec 0027 §3.1) — отчёт обязан это назвать, а не промолчать."""
    profile = load_profile(PILOT_PROFILE_PATH)
    result = _pilot_result().model_copy(
        update={"config": build_config(profile, reception_phone=None, previous=None)}
    )
    _stub_onboarding(monkeypatch, result)

    assert main([str(PILOT_PROFILE_PATH), "--tenant-slug", _SLUG]) == 0

    report = capsys.readouterr().out
    assert "Телефон ресепшена НЕ задан" in report
    assert "Номер ресепшена с телефона в номере НЕ задан" in report
    assert "Собственник данных гостей НЕ задан" in report
    assert "Служба эскалаций НЕ задана" in report


def test_main_reports_input_error_without_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _stub_onboarding(monkeypatch, OnboardingError("Тенанта со slug 'typo-hotel' нет … --name"))

    code = main([str(PILOT_PROFILE_PATH), "--tenant-slug", "typo-hotel"])

    assert code == 1
    assert "--name" in capsys.readouterr().err


def test_build_config_keeps_guest_reminder_raise_after() -> None:
    """Порог подъёма пишет `request_reminders --guest-raise-after` (spec 0070 §6),
    профиль его не знает: повторный онбординг переносит и выключенный порог."""
    for kept in (None, 4):
        previous = build_config(_profile(), reception_phone=None, previous=None).model_copy(
            update={"guest_reminder_raise_after": kept}
        )
        rebuilt = build_config(_profile(), reception_phone=None, previous=previous)
        assert rebuilt.guest_reminder_raise_after == kept
    fresh = build_config(_profile(), reception_phone=None, previous=None)
    assert fresh.guest_reminder_raise_after == 2
