"""Перевод жалобы для персонала — подписчик `complaint.opened` (spec 0119 §6, #1939)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy import select

from hospitality.ai.complaint_translation import handle_complaint_opened, translate_complaint
from hospitality.ai.gateway.api import MockLlmProvider, MockTurn, ScriptedLlmProvider
from hospitality.ai.gateway.models import LlmCallLog
from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import TenantConfig, store_tenant_config
from hospitality.platform.staff_actions import StaffActor
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.tenancy import tenant_context

MODEL = "claude-haiku-5-5"
MANAGER = feedback_api.ComplaintStaff(
    actor=StaffActor(user_id=uuid.uuid4(), display_name="Менеджер"), is_manager=True
)


@pytest.fixture
def translation_on() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("LLM_MODEL_COMPLAINTS", MODEL)
        patch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


async def _case(tenant_id: uuid.UUID) -> uuid.UUID:
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig.model_validate(
                {
                    "schema_version": 1,
                    "profile": {"city": "Almaty", "country_code": "KZ"},
                    "timezone": "Asia/Almaty",
                    "default_language": "ru",
                    "complaints": {"enabled": True, "service_key": "guest-relations"},
                }
            ),
        )
    await requests_api.create_category(
        requests_api.RequestCategoryCreate(key="guest-relations", name="Работа с гостями")
    )
    case = await feedback_api.open_complaint(
        feedback_api.ComplaintCreate(
            source=feedback_api.ComplaintSource.GUEST_CHAT,
            client_key="k",
            text="It was so loud, call me on +7 701 000 00 00",
            gist="Noise all night",
            language="en",
            room_number="305",
        )
    )
    return case.id


async def _translation(complaint_id: uuid.UUID) -> str | None:
    return (await feedback_api.get_complaint(complaint_id, by=MANAGER)).translation_ru


@pytest.mark.usefixtures("translation_on")
async def test_gist_alone_goes_to_the_model_from_its_own_wallet(demo_tenant: uuid.UUID) -> None:
    provider = ScriptedLlmProvider([MockTurn(text="Шум всю ночь")])
    with tenant_context(demo_tenant):
        complaint_id = await _case(demo_tenant)
        assert await translate_complaint(complaint_id, provider=provider)
        # Повтор доставки события: перевод есть — второго вызова нет.
        assert not await translate_complaint(complaint_id, provider=provider)
        saved = await _translation(complaint_id)
        async with session_scope() as session:
            purposes = list(await session.scalars(select(LlmCallLog.purpose)))

    assert saved == "Шум всю ночь"
    [request] = provider.calls
    assert [message.content for message in request.messages] == ["Noise all night"]
    assert request.purpose == "complaints"
    assert purposes == ["complaints"]


@pytest.mark.usefixtures("translation_on")
async def test_failed_translation_leaves_the_case_with_the_original(
    demo_tenant: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Кошелёк пуст — событие не падает и не повторяется: дело уже у людей."""
    monkeypatch.setenv("LLM_COMPLAINTS_DAILY_BUDGET_USD", "0")
    get_settings.cache_clear()
    with tenant_context(demo_tenant):
        complaint_id = await _case(demo_tenant)
        assert not await translate_complaint(complaint_id, provider=MockLlmProvider(model=MODEL))
        assert await _translation(complaint_id) is None


async def test_without_a_model_nothing_leaves_the_platform(
    demo_tenant: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Умолчание: модель не задана — вызова нет, в деле оригинал."""
    monkeypatch.setenv("LLM_MODEL_COMPLAINTS", "")
    get_settings.cache_clear()
    with tenant_context(demo_tenant):
        complaint_id = await _case(demo_tenant)
        await handle_complaint_opened(feedback_api.ComplaintOpened(complaint_id=complaint_id))
        async with session_scope() as session:
            assert (await session.scalars(select(LlmCallLog))).all() == []
        assert await _translation(complaint_id) is None
    get_settings.cache_clear()
