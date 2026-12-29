"""Фикстуры тестов умений «Продаж» (spec 0098 §7): отель и включённое назначение `sales`.
Инфраструктура реимпортируется из `tests/conftest.py` (канон).

F811 отключён на файл: фикстура-параметр обязана называться как реимпортированная
фикстура — так pytest связывает их.
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest

from hospitality.platform.models import Tenant
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from tests.conftest import (  # noqa: F401  (реимпорт общих фикстур для pytest)
    _clean_log_context,
    _isolated_event_subscribers,
    canonical_database,
    migrated_database_name,
)

SALES_MODEL = "claude-sonnet-5"


@pytest.fixture
async def hotel(canonical_database: None) -> uuid.UUID:
    async with platform_session_scope() as session:
        tenant = Tenant(slug="sales-hotel", name="Sales Hotel")
        session.add(tenant)
        await session.flush()
        return tenant.id


@pytest.fixture
def sales_model() -> Iterator[None]:
    """Назначение `sales` включено, одна попытка провайдера — без пауз ретрая."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("LLM_MODEL_SALES", SALES_MODEL)
        patch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-never-sent")
        patch.setenv("LLM_MAX_ATTEMPTS", "1")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()
