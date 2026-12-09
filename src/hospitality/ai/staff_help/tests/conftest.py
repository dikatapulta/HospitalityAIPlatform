"""Фикстуры тестов «Помощника» (spec 0094 §11): отель с записками и включённое назначение
`staff_help`. Инфраструктура реимпортируется из `tests/conftest.py` (канон).

F811 отключён на файл: фикстура-параметр обязана называться как реимпортированная
фикстура — так pytest связывает их.
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest

from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import StaffRole, Tenant
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from tests.conftest import (  # noqa: F401  (реимпорт общих фикстур для pytest)
    TEST_FILE_ENCRYPTION_KEY,
    _clean_log_context,
    _isolated_event_subscribers,
    canonical_database,
    migrated_database_name,
)
from tests.test_staff_auth import create_staff_user, unique_login

STAFF_HELP_MODEL = "claude-haiku-5-5"
HOTEL_SLUG = "help-hotel"
HOTEL_NAME = "Гостиница Тестовая"
STAFF_NAME = "Әсел Тестова"

MEMOS_CONFIG = TenantConfig(
    profile=HotelProfile(city="Almaty", country_code="KZ"),
    timezone="Asia/Almaty",
    default_language="ru",
    memos_enabled=True,
    staff_help_enabled=True,
)


@pytest.fixture
def staff_help_model() -> Iterator[None]:
    """Назначение `staff_help` включено, одна попытка провайдера — без пауз ретрая;
    тестовый ключ шифрования — тексты записок модуль хранит шифртекстом."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("LLM_MODEL_STAFF_HELP", STAFF_HELP_MODEL)
        patch.setenv("LLM_MAX_ATTEMPTS", "1")
        patch.setenv("FILE_ENCRYPTION_KEY", TEST_FILE_ENCRYPTION_KEY)
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


@pytest.fixture
async def hotel(canonical_database: None) -> uuid.UUID:
    async with platform_session_scope() as session:
        tenant = Tenant(slug=HOTEL_SLUG, name=HOTEL_NAME)
        session.add(tenant)
        await session.flush()
        await store_tenant_config(session, tenant.id, MEMOS_CONFIG)
        return tenant.id


async def member(
    tenant_id: uuid.UUID, role: StaffRole = StaffRole.STAFF, *, name: str = STAFF_NAME
) -> StaffContext:
    """Сотрудник отеля и его контекст кабинета — как его строит `require_role`."""
    staff_login = unique_login()
    user_id = await create_staff_user(
        staff_login, tenant_id=tenant_id, role=role, display_name=name
    )
    return StaffContext(
        session_id=uuid.uuid4(),
        user_id=user_id,
        display_name=name,
        is_platform_admin=False,
        tenant_id=tenant_id,
        tenant_slug=HOTEL_SLUG,
        tenant_name=HOTEL_NAME,
        role_key=role,
        login=staff_login,
    )
