"""«Помощник» — экран (spec 0094 §2–§4, §6, §11 «Эндпоинт» и «ИИ-помощники»; PR 3 серии).

Кнопка и панель — только при переключателе отеля, модели на деплойменте и отметке согласия
(суперадмину отметка не нужна). Вопрос: проверки до модели — CSRF, переключатель, отметка,
дневной лимит сотрудника; ответ — текст и ссылка, вопрос без ответа виден только суперадмину.
Переключатели «ИИ-помощники» сохраняет только суперадмин, и снятая галочка закрывает кнопку
следующим запросом. Провайдер шлюза — Fake-адаптер (ADR-007): что ответит настоящая модель,
мерят evals `ai/evals/staff_help.py` с согласия основателя.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response

from hospitality.ai.gateway.api import MockLlmProvider, ToolCall
from hospitality.ai.staff_help.ask import UNKNOWN_TEXT
from hospitality.ai.tools import staff_help_reply
from hospitality.app import create_app
from hospitality.platform.config import (
    HotelProfile,
    TenantConfig,
    load_tenant_config,
    store_tenant_config,
)
from hospitality.platform.models import AiRecipient, StaffRole
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.staff_portal import memos_texts, staff_help, staff_help_api
from hospitality.staff_portal.staff_help_api import get_staff_help_provider
from hospitality.staff_portal.tests.conftest import HOTEL_NAME, HOTEL_SLUG, PortalHotel
from hospitality.staff_portal.tests.conftest import submit_login as login_as
from hospitality.staff_portal.tests.test_superadmin_pages import _superadmin_session
from tests.conftest import TEST_FILE_ENCRYPTION_KEY, FakeRateLimitRedis
from tests.test_staff_auth import create_staff_user, unique_login

HOME = f"/staff/{HOTEL_SLUG}"
ASK = f"{HOME}/api/help/ask"
AI_SAVE = f"{HOME}/api/sections/ai"
UNANSWERED = f"{HOME}/help/unanswered"
SAME_ORIGIN = {"origin": "https://test"}
BUTTON = "data-help-open"
CONFIG = TenantConfig(
    profile=HotelProfile(city="Almaty", country_code="KZ"),
    timezone="Asia/Almaty",
    default_language="ru",
    memos_enabled=True,
    staff_help_enabled=True,
)


@pytest.fixture(autouse=True)
def helper_env() -> Iterator[pytest.MonkeyPatch]:
    """Модели «Помощника» и «Оформить» заданы; один фейк Redis на тест — лимит копится;
    ключ шифрования — тексты записок модуль хранит шифртекстом."""
    fake = FakeRateLimitRedis()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: fake)
        patch.setenv("FILE_ENCRYPTION_KEY", TEST_FILE_ENCRYPTION_KEY)
        patch.setenv("LLM_MODEL_STAFF_HELP", "claude-haiku-5-5")
        patch.setenv("LLM_MODEL_MEMOS", "claude-sonnet-5")
        patch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-never-sent")
        patch.setenv("LLM_MAX_ATTEMPTS", "1")
        get_settings.cache_clear()
        yield patch
    get_settings.cache_clear()


@pytest.fixture
async def app() -> FastAPI:
    return create_app()


@pytest.fixture
async def browsers(app: FastAPI) -> AsyncIterator[list[AsyncClient]]:
    """Три браузера со своими cookie: сотрудник, суперадмин, менеджер."""
    clients = [
        AsyncClient(transport=ASGITransport(app=app), base_url="https://test") for _ in range(3)
    ]
    yield clients
    for client in clients:
        await client.aclose()


def _answer(
    app: FastAPI, article: str | None, reply: str, page: str | None, tour: str | None = None
) -> MockLlmProvider:
    arguments = {"language": "ru", "article": article, "reply": reply, "page": page, "tour": tour}
    provider = MockLlmProvider(
        text="",
        tool_calls=[ToolCall(id="call-1", name=staff_help_reply.NAME, arguments=arguments)],
    )
    app.dependency_overrides[get_staff_help_provider] = lambda: provider
    return provider


async def _hotel(tenant_id: uuid.UUID, **fields: Any) -> None:
    async with platform_session_scope() as session:
        await store_tenant_config(session, tenant_id, CONFIG.model_copy(update=fields))


async def _config(tenant_id: uuid.UUID) -> TenantConfig:
    async with platform_session_scope() as session:
        return await load_tenant_config(session, tenant_id)


async def _enter(
    client: AsyncClient,
    hotel: PortalHotel,
    *,
    role: StaffRole = StaffRole.STAFF,
    consents: tuple[AiRecipient, ...] = tuple(AiRecipient),
) -> uuid.UUID:
    staff_login = unique_login()
    user_id = await create_staff_user(
        staff_login, tenant_id=hotel.tenant_id, role=role, ai_consents=consents
    )
    assert (await login_as(client, staff_login)).status_code == 303
    return user_id


async def _ask(
    client: AsyncClient, question: str = "как подписать записку?", **body: Any
) -> Response:
    return await client.post(ASK, json={"question": question, **body}, headers=SAME_ORIGIN)


def _code(response: Response) -> str:
    return str(response.json()["error"]["code"])


# ---------------------------------------------------------------------------
# Кнопка и панель
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("case", "shown"),
    [("on", True), ("switch_off", False), ("no_mark", False), ("no_model", False)],
)
async def test_button_needs_switch_model_and_own_mark(
    portal_hotel: PortalHotel,
    browsers: list[AsyncClient],
    helper_env: pytest.MonkeyPatch,
    case: str,
    shown: bool,
) -> None:
    await _hotel(portal_hotel.tenant_id, staff_help_enabled=case != "switch_off")
    if case == "no_model":
        helper_env.setenv("LLM_MODEL_STAFF_HELP", "")
        get_settings.cache_clear()
    consents = (AiRecipient.ANTHROPIC,) if case == "no_mark" else tuple(AiRecipient)
    user_id = await _enter(browsers[0], portal_hotel, consents=consents)

    html = (await browsers[0].get(HOME)).text

    assert (BUTTON in html) is shown
    assert ('id="staff-help"' in html) is shown
    assert ("/staff/static/staff_help.js" in html) is shown
    if shown:
        assert html.count(BUTTON) == 2  # шапка телефона и шапка меню компьютера
        assert f'data-storage-key="{staff_help.STORAGE_PREFIX}{user_id}"' in html
        assert staff_help.PRIVACY_HINT in html and staff_help.GREETING in html


async def test_superadmin_sees_the_button_without_a_mark(
    portal_hotel: PortalHotel, browsers: list[AsyncClient]
) -> None:
    await _hotel(portal_hotel.tenant_id)
    await _superadmin_session(browsers[1], portal_hotel)

    assert BUTTON in (await browsers[1].get(HOME)).text


# ---------------------------------------------------------------------------
# Вопрос
# ---------------------------------------------------------------------------


async def test_question_gets_reply_and_a_link_built_by_the_server(
    app: FastAPI, portal_hotel: PortalHotel, browsers: list[AsyncClient]
) -> None:
    await _hotel(portal_hotel.tenant_id)
    await _enter(browsers[0], portal_hotel)
    provider = _answer(
        app, "memo_signature_sample", "Откройте «Моя подпись».", "memo_signature_sample"
    )
    history = [{"q": "где записки?", "a": "В «Служебных записках»."}]

    response = await _ask(browsers[0], history=history, page=f"{HOME}/memos/signature")

    assert response.status_code == 200
    assert response.json() == {
        "reply": "Откройте «Моя подпись».",
        "link": {
            "href": f"{HOME}/memos/signature#hint=memo-signature-sample",
            "label": "«Образец подписи»",
        },
        "unanswered": False,
        "tour": None,
    }
    (request,) = provider.calls
    assert [message.role for message in request.messages] == ["user", "assistant", "user"]
    last = request.messages[-1].content
    assert "<current_page>memo_signature_sample</current_page>" in last
    assert HOTEL_NAME not in (request.system or "") and HOTEL_NAME not in last


async def test_tour_steps_come_in_the_answer_and_the_bar_is_on_every_page(
    app: FastAPI, portal_hotel: PortalHotel, browsers: list[AsyncClient]
) -> None:
    """«Провести по шагам» (§12): шаги со ссылками отеля — в ответе, плашка и скрипт — в каркасе."""
    await _hotel(portal_hotel.tenant_id)
    await _enter(browsers[0], portal_hotel)
    _answer(app, "memo_write", "Нажмите «Новая записка».", "memo_new", tour="memo_write")

    tour = (await _ask(browsers[0], "как написать записку?")).json()["tour"]

    assert [(step["href"], step["hint"]) for step in tour[:2]] == [
        (f"{HOME}/memos", "memo-new"),
        (f"{HOME}/memos/new", "memo-title"),
    ]
    assert tour[0]["click"] and not tour[1]["click"] and tour[4]["optional"]
    html = (await browsers[0].get(HOME)).text
    assert "data-help-tour-bar" in html and "/staff/static/staff_help_tour.js" in html
    assert staff_help.TOUR_BUTTON in html and 'data-count="Шаг {n} из {total}"' in html


async def test_unanswered_question_is_seen_by_the_superadmin_only(
    app: FastAPI, portal_hotel: PortalHotel, browsers: list[AsyncClient]
) -> None:
    await _hotel(portal_hotel.tenant_id)
    employee, superadmin, manager = browsers
    await _enter(employee, portal_hotel)
    _answer(app, None, "Наверное, у ресепшена", "memos_waiting")

    response = await _ask(employee, "как отменить бронь гостя?")

    assert response.json() == {
        "reply": UNKNOWN_TEXT,
        "link": None,
        "unanswered": True,
        "tour": None,
    }
    await _superadmin_session(superadmin, portal_hotel)
    page = await superadmin.get(UNANSWERED)
    assert page.status_code == 200
    assert "как отменить бронь гостя?" in page.text and staff_help.UNANSWERED_TITLE in page.text
    assert "90 дней" in page.text
    assert (await employee.get(UNANSWERED)).status_code == 404
    assert (await login_as(manager, portal_hotel.login)).status_code == 303
    assert (await manager.get(UNANSWERED)).status_code == 404


async def test_checks_before_the_model(
    app: FastAPI, portal_hotel: PortalHotel, browsers: list[AsyncClient]
) -> None:
    await _hotel(portal_hotel.tenant_id)
    marked, unmarked, _ = browsers
    await _enter(marked, portal_hotel)
    await _enter(unmarked, portal_hotel, consents=(AiRecipient.ANTHROPIC,))
    provider = _answer(app, "memo_sign", "Нажмите «Подписать».", None)

    cross_site = await marked.post(ASK, json={"question": "как?"})
    no_mark = await _ask(unmarked)
    empty = await _ask(marked, "   ")
    long_history = await _ask(marked, history=[{"q": "q", "a": "a"}] * 7)
    await _hotel(portal_hotel.tenant_id, staff_help_enabled=False)
    switched_off = await _ask(marked)

    assert (cross_site.status_code, _code(cross_site)) == (403, "ERR-AUTH-009")
    assert (no_mark.status_code, _code(no_mark)) == (403, "ERR-AUTH-003")
    assert empty.status_code == 422 and long_history.status_code == 422
    assert switched_off.status_code == 404
    assert provider.calls == []


async def test_daily_limit_is_per_employee(
    app: FastAPI,
    portal_hotel: PortalHotel,
    browsers: list[AsyncClient],
    helper_env: pytest.MonkeyPatch,
) -> None:
    await _hotel(portal_hotel.tenant_id)
    helper_env.setattr(staff_help_api, "HELP_DAILY_QUESTIONS", 2)
    first, second, _ = browsers
    await _enter(first, portal_hotel)
    await _enter(second, portal_hotel)
    provider = _answer(app, "memo_sign", "Нажмите «Подписать».", None)

    answers = [await _ask(first) for _ in range(3)]
    colleague = await _ask(second)

    assert [answer.status_code for answer in answers] == [200, 200, 429]
    assert _code(answers[2]) == staff_help_api.ERR_HELP_DAILY_LIMIT
    assert colleague.status_code == 200
    assert len(provider.calls) == 3


# ---------------------------------------------------------------------------
# «ИИ-помощники»: «Разделы отеля» и «Сотрудники»
# ---------------------------------------------------------------------------


async def test_switches_are_saved_by_the_superadmin_and_close_the_next_request(
    app: FastAPI, portal_hotel: PortalHotel, browsers: list[AsyncClient]
) -> None:
    await _hotel(portal_hotel.tenant_id)
    employee, superadmin, manager = browsers
    await _enter(employee, portal_hotel)
    assert (await login_as(manager, portal_hotel.login)).status_code == 303
    await _superadmin_session(superadmin, portal_hotel)
    _answer(app, "memo_sign", "Нажмите «Подписать».", None)
    switches = {"staff_help": False, "memo_format": False, "reviews": True}

    refused = await manager.post(AI_SAVE, json=switches, headers=SAME_ORIGIN)
    saved = await superadmin.post(AI_SAVE, json=switches, headers=SAME_ORIGIN)

    assert refused.status_code == 403 and saved.status_code == 200
    config = await _config(portal_hotel.tenant_id)
    assert (config.staff_help_enabled, config.memo_format_enabled) == (False, False)
    assert config.review_replies.enabled  # «Ответы на отзывы» — тем же блоком (spec 0111 §4)
    assert BUTTON not in (await employee.get(HOME)).text
    assert (await _ask(employee)).status_code == 404
    draft = await employee.get(f"{HOME}/memos/new")
    assert draft.status_code == 200 and "data-format-run" not in draft.text
    formatted = await employee.post(
        f"{HOME}/api/memos/format", json={"text": "течёт кран"}, headers=SAME_ORIGIN
    )
    assert formatted.status_code == 404


async def test_format_button_stays_by_default(
    portal_hotel: PortalHotel, browsers: list[AsyncClient]
) -> None:
    """Выкат переключателя «Оформить» не выключает: умолчание — «вкл.»."""
    await _hotel(portal_hotel.tenant_id)
    await _enter(browsers[0], portal_hotel)

    draft = await browsers[0].get(f"{HOME}/memos/new")

    assert f">{memos_texts.FORMAT_BUTTON}</button>" in draft.text


async def test_sections_screen_shows_the_block_and_server_off(
    portal_hotel: PortalHotel, browsers: list[AsyncClient], helper_env: pytest.MonkeyPatch
) -> None:
    await _hotel(portal_hotel.tenant_id)
    helper_env.setenv("LLM_MODEL_STAFF_HELP", "")
    helper_env.setenv("LLM_MODEL_REVIEWS", "claude-sonnet-5")
    get_settings.cache_clear()
    await _superadmin_session(browsers[1], portal_hotel)

    html = (await browsers[1].get(f"{HOME}/sections")).text

    assert staff_help.AI_TITLE in html and staff_help.AI_SUB in html
    assert staff_help.AI_HELP_LABEL in html and staff_help.AI_FORMAT_LABEL in html
    assert staff_help.AI_REVIEWS_LABEL in html
    assert html.count(staff_help.SERVER_OFF) == 1
    assert 'id="ai-off-staff_help"' in html
    assert f'href="{UNANSWERED}"' in html


async def test_manager_sees_the_state_line_in_team(
    portal_hotel: PortalHotel, browsers: list[AsyncClient]
) -> None:
    await _hotel(portal_hotel.tenant_id, memo_format_enabled=False)
    assert (await login_as(browsers[2], portal_hotel.login)).status_code == 303

    html = (await browsers[2].get(f"{HOME}/team")).text

    assert staff_help.TEAM_STATE.format(help="включён", format="выключен") in html
