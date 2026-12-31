"""Команда включения жалоб и настройка `TenantConfig.complaints` (spec 0119 §4, #1937)."""

from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError

from hospitality.channels.web.complaint.hotel import form_url
from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform.cabinet_sections import CabinetSection, open_sections, required_sections
from hospitality.platform.complaints_config import ComplaintsConfig
from hospitality.platform.config import TenantConfig, load_tenant_config, mutate_tenant_config
from hospitality.platform.seed import DEMO_TENANT_SLUG, seed_demo_tenant
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.shared.tenancy import tenant_context
from hospitality.tools.complaints import ComplaintsInputError, main, run
from hospitality.tools.seed import seed_demo_data

SERVICE = "guest-relations"


@pytest.fixture
async def tenant_id(canonical_database: None) -> uuid.UUID:
    await seed_demo_data()
    tenant_id = await seed_demo_tenant()
    with tenant_context(tenant_id):
        await requests_api.create_category(
            requests_api.RequestCategoryCreate(key=SERVICE, name="Работа с гостями")
        )
    return tenant_id


async def _config(tenant_id: uuid.UUID) -> TenantConfig:
    async with platform_session_scope() as session:
        return await load_tenant_config(session, tenant_id)


def test_everything_is_off_by_default() -> None:
    config = ComplaintsConfig()

    assert (config.enabled, config.chat_enabled, config.form_enabled) == (False, False, False)
    assert (config.service_key, config.places) == (None, ())


@pytest.mark.parametrize(
    "block",
    [
        {"enabled": True},
        {"enabled": True, "service_key": "reception"},
        {"service_key": "reception"},
        {"places": [{"key": "lift", "names": {"en": "Lift"}}] * 2},
        # Номер комнаты стоит в ссылке на том же месте, что ключ места.
        {"places": [{"key": "305", "names": {"en": "Room"}}]},
    ],
)
def test_bad_setting_is_refused(block: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ComplaintsConfig.model_validate(block)


async def test_on_sets_the_service_and_its_terms(tenant_id: uuid.UUID) -> None:
    text = await run(DEMO_TENANT_SLUG, service_key=SERVICE)

    config = await _config(tenant_id)
    assert (config.complaints.enabled, config.complaints.service_key) == (True, SERVICE)
    assert (config.complaints.chat_enabled, config.complaints.form_enabled) == (False, False)
    assert config.request_reminder_minutes_by_category[SERVICE] == 10
    assert config.request_stalled_minutes_by_category[SERVICE] == 120
    assert "Жалобы включены." in text
    # Карточки идут в «Очередь заявок» — набор разделов её не закроет (spec 0087 §3).
    assert "жалобы гостей" in required_sections(config)[CabinetSection.REQUESTS]
    assert required_sections(config)[CabinetSection.COMPLAINTS] == ("жалобы гостей",)


async def test_on_keeps_the_terms_the_hotel_chose(tenant_id: uuid.UUID) -> None:
    async with platform_session_scope() as session:
        await mutate_tenant_config(
            session,
            tenant_id,
            lambda config: config.model_copy(
                update={"request_reminder_minutes_by_category": {SERVICE: 25, "housekeeping": 40}}
            ),
        )

    await run(DEMO_TENANT_SLUG, service_key=SERVICE)

    config = await _config(tenant_id)
    assert config.request_reminder_minutes_by_category == {SERVICE: 25, "housekeeping": 40}
    assert config.request_stalled_minutes_by_category == {SERVICE: 120}


async def test_off_keeps_the_service_for_open_complaints(tenant_id: uuid.UUID) -> None:
    await run(DEMO_TENANT_SLUG, service_key=SERVICE)
    with tenant_context(tenant_id):
        await feedback_api.open_complaint(
            feedback_api.ComplaintCreate(
                source=feedback_api.ComplaintSource.GUEST_CHAT, client_key="k", text="шумно"
            )
        )

    text = await run(DEMO_TENANT_SLUG, off=True)

    config = await _config(tenant_id)
    assert (config.complaints.enabled, config.complaints.service_key) == (False, SERVICE)
    # Открытое дело доводят в «Жалобах», а его карточка стоит в очереди: набор не закроет обоих.
    closed = config.model_copy(update={"cabinet_sections": ("home",)})
    assert {CabinetSection.REQUESTS, CabinetSection.COMPLAINTS} <= open_sections(closed)
    assert "Жалобы выключены." in text
    assert "Не закрыто дел: 1" in text
    with pytest.raises(ComplaintsInputError, match="Не закрыто дел: 1"):
        await run(DEMO_TENANT_SLUG, service_key="housekeeping")


@pytest.mark.parametrize("service_key", ["nobody", "reception"])
async def test_wrong_service_is_refused(tenant_id: uuid.UUID, service_key: str) -> None:
    if service_key == "reception":
        with tenant_context(tenant_id):
            await requests_api.create_category(
                requests_api.RequestCategoryCreate(key="reception", name="Ресепшен")
            )

    with pytest.raises(ComplaintsInputError):
        await run(DEMO_TENANT_SLUG, service_key=service_key)

    assert (await _config(tenant_id)).complaints == ComplaintsConfig()


async def test_chat_is_a_separate_step_after_on(
    tenant_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Вход гостя через чат: без жалоб не включается, `--on` и `--off` его не трогают, а без
    заявок бот жалобу не примет — команда говорит это сама."""
    with pytest.raises(ComplaintsInputError, match="Сначала --on"):
        await run(DEMO_TENANT_SLUG, chat=True)
    assert "Жалобы в чате: выключены" in await run(DEMO_TENANT_SLUG, service_key=SERVICE)

    monkeypatch.setenv("ENABLE_SERVICE_REQUESTS", "false")
    get_settings.cache_clear()
    without_requests = await run(DEMO_TENANT_SLUG, chat=True)
    monkeypatch.setenv("ENABLE_SERVICE_REQUESTS", "true")
    get_settings.cache_clear()
    assert "бот их не примет" in without_requests
    assert (await run(DEMO_TENANT_SLUG)).endswith("Не закрыто дел: 0")
    assert "Жалобы в чате: включены\n" in await run(DEMO_TENANT_SLUG)
    assert "ждут включения жалоб" in await run(DEMO_TENANT_SLUG, off=True)
    assert (await _config(tenant_id)).complaints.chat_enabled is True
    assert "Жалобы в чате: выключены" in await run(DEMO_TENANT_SLUG, chat=False)
    get_settings.cache_clear()


async def test_form_and_places_are_separate_steps(tenant_id: uuid.UUID) -> None:
    """Форма без кода: без жалоб не включается; места — с адресами для QR, повтор ключа меняет
    названия, негодный ключ — понятный отказ."""
    with pytest.raises(ComplaintsInputError, match="Сначала --on"):
        await run(DEMO_TENANT_SLUG, form=True)
    assert "Форма без кода: выключена" in await run(DEMO_TENANT_SLUG, service_key=SERVICE)
    assert "мест нет" in await run(DEMO_TENANT_SLUG, form=True)

    await run(DEMO_TENANT_SLUG, place=("lift", "Lift", "Лифт", "Лифт"))
    text = await run(DEMO_TENANT_SLUG, place=("spa", "Pool", "Бассейн", ""))
    assert f"spa — Бассейн: {form_url(DEMO_TENANT_SLUG, 'spa')}" in text
    await run(DEMO_TENANT_SLUG, place=("lift", "Elevator", "Лифт", "Лифт"))
    places = (await _config(tenant_id)).complaints.places
    assert [(place.key, place.names.en) for place in places] == [
        ("lift", "Elevator"),
        ("spa", "Pool"),
    ]
    for bad in (("305", "Room", "", ""), ("Lift", "Lift", "", ""), ("hall", " ", "Холл", "")):
        with pytest.raises(ComplaintsInputError, match="не подходит"):
            await run(DEMO_TENANT_SLUG, place=bad)

    assert "spa" not in await run(DEMO_TENANT_SLUG, removed_place="spa")
    with pytest.raises(ComplaintsInputError, match="Нет такого места"):
        await run(DEMO_TENANT_SLUG, removed_place="spa")
    assert "ждёт включения жалоб" in await run(DEMO_TENANT_SLUG, off=True)
    assert "Форма без кода: выключена" in await run(DEMO_TENANT_SLUG, form=False)


def test_place_and_form_arrive_from_the_command_line(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, object]] = []

    async def record(tenant_slug: str, **asked: object) -> str:
        seen.append({name: value for name, value in asked.items() if value})
        return ""

    monkeypatch.setattr("hospitality.tools.complaints.run", record)
    hotel = ["--tenant-slug", DEMO_TENANT_SLUG]
    assert main([*hotel, "--place", "lift", "Lift", "Лифт", "Лифт"]) == 0
    assert main([*hotel, "--form", "on"]) == main([*hotel, "--remove-place", "lift"]) == 0

    assert seen == [
        {"place": ("lift", "Lift", "Лифт", "Лифт")},
        {"form": True},
        {"removed_place": "lift"},
    ]


def test_on_and_off_together_are_refused() -> None:
    with pytest.raises(SystemExit):
        main(["--tenant-slug", DEMO_TENANT_SLUG, "--on", SERVICE, "--off"])


def test_unknown_hotel_is_an_operator_error(
    canonical_database: None, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--tenant-slug", "nobody"]) == 1
    assert "не найден" in capsys.readouterr().err
