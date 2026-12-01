"""Набор разделов кабинета: правила и команда оператора (spec 0087, #1215).

Кабинет под набором — `staff_portal/tests/test_sections.py`. Здесь — что скрыть нельзя,
форма поля, сохранение и команда. Нужен работающий Postgres, как всем DB-тестам.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from pydantic import ValidationError
from structlog.testing import capture_logs

from hospitality.platform.cabinet_sections import (
    ALWAYS_OPEN,
    ERR_SECTION_REQUIRED,
    CabinetSection,
    is_open,
    open_sections,
    required_sections,
    with_sections,
)
from hospitality.platform.config import (
    HotelProfile,
    RoomServiceConfig,
    TenantConfig,
    load_tenant_config,
    mutate_tenant_config,
)
from hospitality.platform.seed import DEMO_TENANT_SLUG, seed_demo_tenant
from hospitality.platform.showroom_config import ShowroomConfig
from hospitality.platform.table_booking_config import RestaurantConfig, TableBookingConfig
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.tools.cabinet_sections import (
    SectionsInputError,
    apply_sections,
    describe,
    parse_sections,
)
from hospitality.tools.seed import seed_demo_data

PILOT = frozenset({CabinetSection.HANDOVER, CabinetSection.MEMOS, CabinetSection.IDEAS})


@pytest.fixture(autouse=True)
def switches() -> Iterator[pytest.MonkeyPatch]:
    """Выключатели сервера — по умолчанию кода: `.env` разработчика правил не меняет.
    Свой MonkeyPatch, не общая фикстура — причина в `_fake_rate_limit` кабинета."""
    patcher = pytest.MonkeyPatch()
    for name in ("ENABLE_SERVICE_REQUESTS", "ENABLE_GUEST_DOCUMENTS", "ENABLE_TURNOVER_BOARD"):
        patcher.setenv(name, "false")
    get_settings.cache_clear()
    yield patcher
    patcher.undo()
    get_settings.cache_clear()


def _switch_on(switches: pytest.MonkeyPatch, name: str) -> None:
    switches.setenv(name, "true")
    get_settings.cache_clear()


def _config(chosen: tuple[str, ...] | None = None, **fields: Any) -> TenantConfig:
    return TenantConfig(
        profile=HotelProfile(city="Almaty", country_code="KZ"),
        timezone="Asia/Almaty",
        default_language="ru",
        cabinet_sections=chosen,
        **fields,
    )


# ---------------------------------------------------------------------------
# Что открыто
# ---------------------------------------------------------------------------


def test_no_config_or_no_set_shows_everything() -> None:
    assert open_sections(None) == frozenset(CabinetSection)
    assert open_sections(_config()) == frozenset(CabinetSection)


def test_set_opens_its_sections_and_the_unhideable_ones() -> None:
    config = _config(("handover", "memos", "ideas"))

    assert open_sections(config) == PILOT | ALWAYS_OPEN
    assert not is_open(config, CabinetSection.REQUESTS)


def test_key_of_a_newer_image_opens_nothing_and_does_not_break_reading() -> None:
    """Откат на прежний образ: раздел, которого он не знает, — не повод уронить кабинет."""
    assert open_sections(_config(("memos", "laundry_board"))) == {
        CabinetSection.MEMOS,
        *ALWAYS_OPEN,
    }


@pytest.mark.parametrize("key", ["", "Memos", "memo-s", "../requests", "a" * 41])
def test_malformed_key_is_not_a_config(key: str) -> None:
    with pytest.raises(ValidationError, match="not a cabinet section key"):
        _config((key,))


def test_old_stored_config_without_the_field_is_read_as_no_set() -> None:
    stored = _config().model_dump(mode="json")
    del stored["cabinet_sections"]

    assert TenantConfig.model_validate(stored).cabinet_sections is None


# ---------------------------------------------------------------------------
# Немой раздел
# ---------------------------------------------------------------------------


def _room_service(enabled: bool) -> RoomServiceConfig:
    return RoomServiceConfig(enabled=enabled, catalogs={})


def _table_booking() -> TableBookingConfig:
    restaurant = RestaurantConfig.model_construct(key="main")
    return TableBookingConfig.model_construct(enabled=True, restaurants=(restaurant,))


@pytest.mark.parametrize(
    "fields",
    [
        {"escalation_category_key": "reception"},
        {"escalation_category_key": "reception", "guest_feedback_enabled": True},
        {"room_service": _room_service(True)},
        {"table_booking": _table_booking()},
        {"showroom": ShowroomConfig(enabled=True, sales_category_key="sales")},
    ],
)
def test_hotel_feature_that_writes_requests_keeps_the_queue(fields: dict[str, Any]) -> None:
    config = _config().model_copy(update=fields | {"cabinet_sections": ("memos",)})

    assert is_open(config, CabinetSection.REQUESTS)
    with pytest.raises(AppError) as refusal:
        with_sections(config, {CabinetSection.MEMOS})
    assert refusal.value.code == ERR_SECTION_REQUIRED
    assert "Нельзя скрыть «Очередь заявок»" in refusal.value.message


def test_switched_off_features_do_not_hold_the_queue() -> None:
    config = _config(
        ("memos",),
        escalation_telegram_only=True,
        room_service=_room_service(False),
        showroom=ShowroomConfig(enabled=False, sales_category_key="sales"),
        table_booking=TableBookingConfig(enabled=True),
    )

    assert required_sections(config) == {}


@pytest.mark.parametrize(
    ("switch", "kept"),
    [
        ("ENABLE_SERVICE_REQUESTS", {CabinetSection.REQUESTS}),
        ("ENABLE_GUEST_DOCUMENTS", {CabinetSection.REQUESTS, CabinetSection.ACT_REQUESTS}),
    ],
)
def test_server_switch_that_writes_work_keeps_its_sections(
    switches: pytest.MonkeyPatch, switch: str, kept: set[CabinetSection]
) -> None:
    _switch_on(switches, switch)
    config = _config(("memos",))

    assert set(required_sections(config)) == kept
    assert kept <= open_sections(config)
    with pytest.raises(AppError) as refusal:
        with_sections(config, PILOT)
    assert refusal.value.message.count("Нельзя скрыть") == len(kept)
    assert with_sections(config, PILOT | kept).cabinet_sections is not None


@pytest.mark.parametrize(
    ("chosen", "kept"),
    [(("checkin",), True), (("rooms",), True), (("handover", "memos"), False)],
)
def test_turnover_board_is_kept_while_reception_marks_checkouts(
    switches: pytest.MonkeyPatch, chosen: tuple[str, ...], kept: bool
) -> None:
    """«Выселить» заводит путь номера: доску нельзя скрыть, пока открыто «Заселение» или
    «Номера»; без них на неё никто не пишет."""
    _switch_on(switches, "ENABLE_TURNOVER_BOARD")

    assert is_open(_config(chosen), CabinetSection.TURNOVERS) is kept


def test_refusal_names_every_reason(switches: pytest.MonkeyPatch) -> None:
    _switch_on(switches, "ENABLE_SERVICE_REQUESTS")

    with pytest.raises(AppError) as refusal:
        with_sections(_config(escalation_category_key="reception"), PILOT)

    assert refusal.value.status_code == 409
    assert refusal.value.message == (
        "Нельзя скрыть «Очередь заявок»: туда приходят заявки гостей, которые бот оформляет "
        "в чате, обращения, где гостю нужен человек."
    )


def test_returning_to_all_sections_is_always_allowed() -> None:
    config = _config(("memos",), escalation_category_key="reception")

    assert with_sections(config, None).cabinet_sections is None


# ---------------------------------------------------------------------------
# Сохранение и команда
# ---------------------------------------------------------------------------


async def _stored() -> TenantConfig:
    tenant_id = await seed_demo_tenant()
    async with platform_session_scope() as session:
        return await load_tenant_config(session, tenant_id)


async def _demo_without_queue_writers() -> None:
    """Сид демо-отеля без службы эскалаций и витрин: набор проверяется сам по себе."""
    await seed_demo_data()
    tenant_id = await seed_demo_tenant()
    async with platform_session_scope() as session:
        await mutate_tenant_config(
            session,
            tenant_id,
            lambda config: config.model_copy(
                update={
                    "escalation_category_key": None,
                    "guest_feedback_enabled": False,
                    "room_service": None,
                    "table_booking": None,
                    "showroom": None,
                }
            ),
        )


@pytest.mark.usefixtures("canonical_database")
async def test_command_stores_shows_and_clears_the_set() -> None:
    await _demo_without_queue_writers()

    with capture_logs() as logs:
        await apply_sections(DEMO_TENANT_SLUG, keys=["ideas", "handover", "memos"])
    # Порядок — меню, а не аргументов.
    assert (await _stored()).cabinet_sections == ("handover", "ideas", "memos")
    shown = await apply_sections(DEMO_TENANT_SLUG)
    assert shown.cabinet_sections == ("handover", "ideas", "memos")

    [event] = [entry for entry in logs if entry["event"] == "cabinet_sections_updated"]
    assert event["before"] is None
    assert event["after"] == ("handover", "ideas", "memos")
    assert event["user_id"] is None

    await apply_sections(DEMO_TENANT_SLUG, show_all=True)
    assert (await _stored()).cabinet_sections is None


@pytest.mark.usefixtures("canonical_database")
async def test_command_refuses_to_hide_the_queue_and_writes_nothing(
    switches: pytest.MonkeyPatch,
) -> None:
    await _demo_without_queue_writers()
    _switch_on(switches, "ENABLE_SERVICE_REQUESTS")

    with pytest.raises(AppError, match="Очередь заявок"):
        await apply_sections(DEMO_TENANT_SLUG, keys=["memos"])

    assert (await _stored()).cabinet_sections is None


@pytest.mark.usefixtures("canonical_database")
async def test_command_names_unknown_hotel() -> None:
    with pytest.raises(SectionsInputError, match="no-such-hotel"):
        await apply_sections("no-such-hotel")


def test_command_refuses_a_typo() -> None:
    with pytest.raises(SectionsInputError, match="memoes"):
        parse_sections(["handover", "memoes"])


def test_description_names_what_opens_over_the_set() -> None:
    text = describe(_config(("memos", "laundry_board"), escalation_category_key="reception"))

    assert "Открыт сверх набора: requests — туда приходят обращения, где гостю нужен" in text
    assert "Эта версия не знает ключей: laundry_board" in text
    assert "Скрыты: act_requests" in text
    assert "Набора нет" in describe(_config())
