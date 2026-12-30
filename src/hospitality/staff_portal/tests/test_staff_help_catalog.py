"""Каталог «Помощника» против самих страниц (spec 0094 §2, §11 «Каталог»).

Для каждого ключа и уровня правило каталога совпадает с тем, что видит человек: страница
отвечает 200 и в ней есть элемент `data-hint` ключа — ровно тогда, когда каталог говорит
«открыта». Иначе «Показать, где это» вело бы на 404 или на страницу без кнопки. Уровни —
сотрудник, старший, менеджер, хранитель архива, суперадмин, служба жалоб и ресепшен; отели —
записки и пуш включены, записки выключены, записки закрыты набором разделов, Welcome-тренинг
включён, жалобы включены и выключены.
Отметка согласия `anthropic_help` от `anthropic` не зависит (spec 0094 §6).
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator

import pytest
from httpx import AsyncClient
from sqlalchemy import update

from hospitality.ai.staff_help import catalog
from hospitality.platform.complaints_config import ComplaintsConfig
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import AiRecipient, StaffRole, TenantMembership
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.shared.ports.web_push import set_web_push, web_push_or_none
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import ai_consent
from hospitality.staff_portal.ai_consent import AiSection
from hospitality.staff_portal.tests.conftest import (
    HOTEL_NAME,
    HOTEL_SLUG,
    PortalHotel,
    _portal_client,
    submit_login,
)
from hospitality.staff_portal.tests.test_memos_screens import RecordingPush
from hospitality.staff_portal.tests.test_superadmin_pages import _superadmin_session
from tests.conftest import TEST_FILE_ENCRYPTION_KEY
from tests.test_staff_auth import create_staff_user, unique_login

HOME = f"/staff/{HOTEL_SLUG}"
LEVELS = ("staff", "senior", "manager", "keeper", "superadmin", "agent", "reception")
# Служба жалоб читает дела, ресепшен — нет (spec 0119 §3).
_SERVICES = {"agent": ("guest-relations",), "reception": ("reception",)}
_ROLES = {
    "staff": StaffRole.STAFF,
    "senior": StaffRole.SENIOR,
    "manager": StaffRole.MANAGER,
    "keeper": StaffRole.STAFF,
    "agent": StaffRole.STAFF,
    "reception": StaffRole.STAFF,
}
_COMPLAINTS = ComplaintsConfig(enabled=True, service_key="guest-relations")
_BASE = TenantConfig(
    profile=HotelProfile(city="Almaty", country_code="KZ"),
    timezone="Asia/Almaty",
    default_language="ru",
    memos_enabled=True,
    staff_help_enabled=True,
)
CONFIGS = {
    "memos_on": _BASE,
    "memos_off": _BASE.model_copy(update={"memos_enabled": False}),
    "memos_closed_by_set": _BASE.model_copy(update={"cabinet_sections": ("home",)}),
    # Без курса: подсказка ведёт к месту и на пустой странице (spec 0118 §13).
    "welcome_on": _BASE.model_copy(update={"mentor_welcome_enabled": True}),
    "complaints_on": _BASE.model_copy(update={"complaints": _COMPLAINTS}),
    # Выключили: записать нельзя, а открытые дела читают и дальше.
    "complaints_off": _BASE.model_copy(
        update={"complaints": _COMPLAINTS.model_copy(update={"enabled": False})}
    ),
}


@pytest.fixture
def push_and_key() -> Iterator[None]:
    """Пуш настроен (пункт «Уведомления» в каркасе) и ключ шифрования текстов записок."""
    previous = web_push_or_none()
    set_web_push(RecordingPush())
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("FILE_ENCRYPTION_KEY", TEST_FILE_ENCRYPTION_KEY)
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()
    set_web_push(previous)


@pytest.fixture
async def browsers() -> AsyncIterator[dict[str, AsyncClient]]:
    clients = {level: _portal_client() for level in LEVELS}
    yield clients
    for client in clients.values():
        await client.aclose()


async def _enter(client: AsyncClient, hotel: PortalHotel, level: str) -> StaffContext:
    """Вход уровня в его браузере; контекст — как его строит `require_role`."""
    if level == "superadmin":
        user_id = await _superadmin_session(client, hotel)
        role, admin = StaffRole.MANAGER, True
    else:
        staff_login = unique_login()
        role, admin = _ROLES[level], False
        user_id = await create_staff_user(
            staff_login,
            tenant_id=hotel.tenant_id,
            role=role,
            service_keys=_SERVICES.get(level, ()),
        )
        if level == "keeper":
            async with platform_session_scope() as session:
                await session.execute(
                    update(TenantMembership)
                    .where(TenantMembership.user_id == user_id)
                    .values(memo_archive_keeper=True)
                )
        assert (await submit_login(client, staff_login)).status_code == 303
    return StaffContext(
        session_id=uuid.uuid4(),
        user_id=user_id,
        display_name="—",
        is_platform_admin=admin,
        tenant_id=hotel.tenant_id,
        tenant_slug=HOTEL_SLUG,
        tenant_name=HOTEL_NAME,
        role_key=role,
        service_keys=frozenset(_SERVICES.get(level, ())),
    )


@pytest.mark.usefixtures("push_and_key")
@pytest.mark.parametrize("variant", list(CONFIGS))
async def test_catalog_rule_matches_what_the_page_shows(
    portal_hotel: PortalHotel, browsers: dict[str, AsyncClient], variant: str
) -> None:
    config = CONFIGS[variant]
    async with platform_session_scope() as session:
        await store_tenant_config(session, portal_hotel.tenant_id, config)
    mismatches = []
    for level, client in browsers.items():
        staff = await _enter(client, portal_hotel, level)
        for page in catalog.CATALOG:
            response = await client.get(f"{HOME}/{page.path}" if page.path else HOME)
            shown = response.status_code == 200 and f'data-hint="{page.hint}"' in response.text
            with tenant_context(portal_hotel.tenant_id):
                expected = await catalog.is_open(page, staff, config)
            if shown != expected:
                mismatches.append((level, page.key, response.status_code, expected))
            if shown and page.key == "push":
                assert 'data-hint-opener="push"' in response.text
    assert mismatches == []


def test_help_mark_is_independent_of_the_ideas_mark() -> None:
    """Пункт 4 бланка — своя галочка: пункт 3 «Помощника» не открывает, и наоборот."""

    def staff(*marks: AiRecipient) -> StaffContext:
        return StaffContext(
            session_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            display_name="—",
            is_platform_admin=False,
            tenant_id=uuid.uuid4(),
            tenant_slug=HOTEL_SLUG,
            tenant_name=HOTEL_NAME,
            role_key=StaffRole.STAFF,
            ai_consents=frozenset(marks),
        )

    ideas = staff(AiRecipient.ANTHROPIC)
    helper = staff(AiRecipient.ANTHROPIC_HELP)
    assert ai_consent.has(ideas, AiSection.MEMO_FORMAT)
    assert not ai_consent.has(ideas, AiSection.STAFF_HELP)
    assert ai_consent.has(helper, AiSection.STAFF_HELP)
    assert not ai_consent.has(helper, AiSection.MEMO_FORMAT)
    assert AiRecipient.ANTHROPIC_HELP not in ai_consent.team_recipients(
        _BASE.model_copy(update={"staff_help_enabled": False})
    )
    assert ai_consent.team_recipients(_BASE) == [AiRecipient.ANTHROPIC, AiRecipient.ANTHROPIC_HELP]
    assert "по пункту 2, 3 или 4." in ai_consent.team_hint(ai_consent.team_recipients(_BASE))
    assert "по пункту 2 или 3." in ai_consent.team_hint([AiRecipient.ANTHROPIC])
