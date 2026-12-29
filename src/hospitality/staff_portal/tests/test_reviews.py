"""Раздел «Ответы на отзывы» (spec 0111 §4, §6; #1658): права, черновик, настройки, доступ.

Раздел выключен — 404 всем; включён — менеджеру, суперадмину и сотруднику с отметкой
`reviews_access`. Черновик — только с отметкой согласия на ИИ, проверка до модели; модели не
уходят имя и логин сотрудника. «Настройки» — менеджеру, флаг раздела они не трогают. Настройки
одного отеля в запрос другого не попадают (P-4). Провайдер шлюза — Fake-адаптер (ADR-007).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import select, update

from hospitality.ai.gateway.api import MockTurn, ScriptedLlmProvider
from hospitality.app import create_app
from hospitality.platform.config import (
    HotelProfile,
    TenantConfig,
    load_tenant_config,
    store_tenant_config,
)
from hospitality.platform.models import (
    AiRecipient,
    StaffAction,
    StaffActionLog,
    StaffRole,
    Tenant,
    TenantMembership,
)
from hospitality.platform.review_replies_config import (
    MAX_FORBIDDEN,
    MAX_SAMPLES,
    ReviewRepliesConfig,
)
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import ai_consent, reviews
from hospitality.staff_portal.reviews_api import get_review_reply_provider
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel, submit_login
from hospitality.staff_portal.tests.test_superadmin_pages import _superadmin_session
from tests.conftest import FakeRateLimitRedis
from tests.test_staff_auth import create_staff_user, unique_login

HOME = f"/staff/{HOTEL_SLUG}"
PAGE = f"{HOME}/reviews"
API = f"{HOME}/api"
SAME_ORIGIN = {"origin": "https://test"}
MODEL = "claude-sonnet-5"
REVIEW = "Номер чистый, но кондиционер гудел всю ночь."
REPLY = "Спасибо за отзыв! Нам жаль, что кондиционер мешал вам спать."
EMPLOYEE = "Әсел Гость-Релейшн"
SETTINGS: dict[str, Any] = {
    "signature": {"ru": "Ваш отель", "kk": "Сіздің қонақүй", "en": "Your hotel"},
    "forbidden": ["не упоминать ремонт бассейна"],
    "samples": [{"review": "Всё понравилось", "reply": "Рады!"}],
    "contact_line": "Напишите нам: +7 700 000 00 00",
}


@pytest.fixture(autouse=True)
def _reviews_model() -> Iterator[None]:
    """Модель `reviews` задана; фейк Redis — бюджеты входа."""
    fake = FakeRateLimitRedis()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: fake)
        patch.setenv("LLM_MODEL_REVIEWS", MODEL)
        patch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-never-sent")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


@pytest.fixture
async def app() -> FastAPI:
    """Провайдер по умолчанию — фейк без ответов: тест, дошедший до модели без `_answer_with`
    (сломана проверка до вызова), падает, а не идёт к настоящему API."""
    application = create_app()
    silent = ScriptedLlmProvider([], model=MODEL)
    application.dependency_overrides[get_review_reply_provider] = lambda: silent
    return application


def _answer_with(app: FastAPI, *texts: str) -> ScriptedLlmProvider:
    provider = ScriptedLlmProvider([MockTurn(text=text) for text in texts], model=MODEL)
    app.dependency_overrides[get_review_reply_provider] = lambda: provider
    return provider


@pytest.fixture
async def browser(app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as client:
        yield client


async def _hotel(tenant_id: uuid.UUID, settings: ReviewRepliesConfig | None = None) -> None:
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                review_replies=settings or ReviewRepliesConfig(enabled=True),
            ),
        )


@pytest.fixture
async def neighbour(portal_hotel: PortalHotel) -> uuid.UUID:
    """Соседний отель на той же платформе."""
    async with platform_session_scope() as session:
        tenant = Tenant(slug="hotel-b", name="Hotel B")
        session.add(tenant)
        await session.flush()
        return tenant.id


async def _enter(
    client: AsyncClient,
    hotel: PortalHotel,
    role: StaffRole = StaffRole.STAFF,
    *,
    access: bool = False,
    consents: tuple[AiRecipient, ...] = tuple(AiRecipient),
) -> tuple[uuid.UUID, str]:
    staff_login = unique_login()
    user_id = await create_staff_user(
        staff_login,
        tenant_id=hotel.tenant_id,
        role=role,
        display_name=EMPLOYEE,
        ai_consents=consents,
    )
    if access:
        async with platform_session_scope() as session:
            await session.execute(
                update(TenantMembership)
                .where(TenantMembership.user_id == user_id)
                .values(reviews_access=True)
            )
    assert (await submit_login(client, staff_login)).status_code == 303
    return user_id, staff_login


async def _draft(client: AsyncClient, **body: Any) -> Response:
    payload = {"review": REVIEW, "platform": "booking", **body}
    return await client.post(f"{API}/reviews/draft", json=payload, headers=SAME_ORIGIN)


async def _save(client: AsyncClient, body: dict[str, Any]) -> Response:
    return await client.post(f"{API}/reviews/settings", json=body, headers=SAME_ORIGIN)


async def _give(client: AsyncClient, user_id: uuid.UUID, access: bool) -> Response:
    return await client.post(
        f"{API}/team/members/{user_id}/reviews-access",
        json={"access": access},
        headers=SAME_ORIGIN,
    )


async def _stored(tenant_id: uuid.UUID) -> ReviewRepliesConfig:
    async with platform_session_scope() as session:
        return (await load_tenant_config(session, tenant_id)).review_replies


def _code(response: Response) -> str:
    return str(response.json()["error"]["code"])


async def test_draft_is_signed_and_carries_no_employee(
    app: FastAPI, browser: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    _, staff_login = await _enter(browser, portal_hotel, access=True)
    home, page = await browser.get(HOME), await browser.get(PAGE)
    assert f'href="{PAGE}"' in home.text
    assert page.status_code == 200 and "data-review-draft" in page.text
    assert f'href="{PAGE}/settings"' not in page.text
    for text in reviews.DRAFT_TEXTS.values():
        assert text in page.text or text == reviews.DRAFT_TEXTS["no_model"]
    provider = _answer_with(app, REPLY)

    response = await _draft(browser, rating=4, note="починили в тот же день", previous="Прежний")

    assert response.status_code == 200, response.text
    assert response.json() == {"text": f"{REPLY}\n\nАдминистрация отеля"}
    [request] = provider.calls
    assert request.purpose == "reviews"
    [message] = request.messages
    sent = f"{request.system}\n{message.content}"
    assert REVIEW in sent and "Guest's rating: 4 of 10" in sent
    assert "починили в тот же день" in sent and "Прежний" in sent
    assert EMPLOYEE not in sent and staff_login not in sent


async def test_section_is_closed_without_flag_or_mark(
    browser: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Выключен — 404 и с отметкой; включён без отметки — 404; суперадмин видит как менеджер."""
    await _hotel(portal_hotel.tenant_id, ReviewRepliesConfig(enabled=False))
    await _enter(browser, portal_hotel, access=True)
    assert (await browser.get(PAGE)).status_code == 404
    assert (await _draft(browser)).status_code == 404

    await _hotel(portal_hotel.tenant_id)
    browser.cookies.clear()
    await _enter(browser, portal_hotel, StaffRole.SENIOR)
    assert f'href="{PAGE}"' not in (await browser.get(HOME)).text
    assert (await browser.get(PAGE)).status_code == 404
    assert (await _draft(browser)).status_code == 404

    browser.cookies.clear()
    await _superadmin_session(browser, portal_hotel)
    assert f'href="{PAGE}"' in (await browser.get(HOME)).text
    for path in (PAGE, f"{PAGE}/settings"):
        assert (await browser.get(path)).status_code == 200
    await _hotel(portal_hotel.tenant_id, ReviewRepliesConfig(enabled=False))
    assert (await browser.get(PAGE)).status_code == 404
    assert (await _save(browser, SETTINGS)).status_code == 404


async def test_no_consent_closes_the_draft_before_the_model(
    app: FastAPI, browser: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Отметка другого пункта того же получателя раздел не открывает (spec 0082)."""
    await _hotel(portal_hotel.tenant_id)
    others = tuple(set(AiRecipient) - {AiRecipient.ANTHROPIC_REVIEWS})
    await _enter(browser, portal_hotel, access=True, consents=others)
    provider = _answer_with(app, REPLY)

    assert f'href="{PAGE}"' not in (await browser.get(HOME)).text
    page = await browser.get(PAGE)
    assert page.status_code == 403 and ai_consent.CLOSED_TITLE in page.text
    assert "data-review-draft" not in page.text
    refused = await _draft(browser)
    assert (refused.status_code, _code(refused)) == (403, "ERR-AUTH-003")
    assert provider.calls == []


async def test_manager_without_consent_still_reaches_the_settings(
    browser: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    await _enter(browser, portal_hotel, StaffRole.MANAGER, consents=())

    assert f'href="{PAGE}"' in (await browser.get(HOME)).text
    page = await browser.get(PAGE)
    assert page.status_code == 403 and f'href="{PAGE}/settings"' in page.text
    assert (await browser.get(f"{PAGE}/settings")).status_code == 200
    assert (await _draft(browser)).status_code == 403


async def test_no_model_disables_the_button_and_the_action_is_refused(
    app: FastAPI, browser: AsyncClient, portal_hotel: PortalHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _hotel(portal_hotel.tenant_id)
    await _enter(browser, portal_hotel, access=True)
    monkeypatch.setenv("LLM_MODEL_REVIEWS", "")
    get_settings.cache_clear()
    provider = _answer_with(app, REPLY)

    page = (await browser.get(PAGE)).text
    assert reviews.DRAFT_TEXTS["no_model"] in page and "data-draft-run disabled" in page
    refused = await _draft(browser)
    assert (refused.status_code, _code(refused)) == (503, "ERR-AI-006")
    assert provider.calls == []


async def test_spent_budget_is_named_by_its_code(
    app: FastAPI, browser: AsyncClient, portal_hotel: PortalHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Текст «Лимит ответов на сегодня исчерпан» скрипт выбирает по ERR-AI-002."""
    await _hotel(portal_hotel.tenant_id)
    await _enter(browser, portal_hotel, access=True)
    monkeypatch.setenv("LLM_REVIEWS_DAILY_BUDGET_USD", "0")
    get_settings.cache_clear()
    provider = _answer_with(app, REPLY)

    assert _code(await _draft(browser)) == "ERR-AI-002"
    assert provider.calls == []


@pytest.mark.parametrize(
    "body",
    [
        {"review": "  \n "},
        {"review": "я" * 4001},
        {"note": "я" * 501},
        {"platform": "expedia"},
        {"platform": "google", "rating": 6},
        {"rating": 0},
        {"guest_name": "Анна"},
    ],
    ids=["blank", "long-review", "long-note", "unknown-site", "over-scale", "zero", "name"],
)
async def test_bad_fields_are_refused_before_the_model(
    browser: AsyncClient, portal_hotel: PortalHotel, body: dict[str, Any]
) -> None:
    await _hotel(portal_hotel.tenant_id)
    await _enter(browser, portal_hotel, access=True)
    assert (await _draft(browser, **body)).status_code == 422


async def test_longest_review_goes_through(
    app: FastAPI, browser: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    await _enter(browser, portal_hotel, access=True)
    _answer_with(app, REPLY)
    assert (await _draft(browser, review="я" * 4000, note="я" * 500)).status_code == 200


async def test_settings_are_saved_by_the_manager_and_used_in_the_next_draft(
    app: FastAPI,
    browser: AsyncClient,
    portal_hotel: PortalHotel,
    neighbour: uuid.UUID,
) -> None:
    """Флаг раздела «Сохранить» не трогает; журнал — строкой; у другого отеля — своё (P-4)."""
    await _hotel(neighbour)
    await _hotel(portal_hotel.tenant_id)
    await _enter(browser, portal_hotel, StaffRole.MANAGER)

    saved = await _save(browser, SETTINGS)

    assert saved.status_code == 200, saved.text
    assert await _stored(portal_hotel.tenant_id) == ReviewRepliesConfig(enabled=True, **SETTINGS)
    assert await _stored(neighbour) == ReviewRepliesConfig(enabled=True)
    page = (await browser.get(f"{PAGE}/settings")).text
    assert 'value="Ваш отель"' in page and "не упоминать ремонт бассейна" in page
    assert "Всё понравилось" in page and "+7 700 000 00 00" in page
    with tenant_context(portal_hotel.tenant_id):
        async with session_scope() as session:
            actions = list(await session.scalars(select(StaffActionLog.action)))
    assert actions == [StaffAction.REVIEW_SETTINGS_SAVED]
    provider = _answer_with(app, REPLY, REPLY)
    text = (await _draft(browser)).json()["text"]
    assert text == f"{REPLY}\n\n{SETTINGS['contact_line']}\n\nВаш отель"
    assert "не упоминать ремонт бассейна" in str(provider.calls[0].messages[0].content)
    # Ostrovok контакты отеля запрещает.
    assert SETTINGS["contact_line"] not in (await _draft(browser, platform="ostrovok")).text


@pytest.mark.parametrize(
    "change",
    [
        {"signature": {"ru": " ", "kk": "Қонақүй", "en": "Hotel"}},
        {"forbidden": ["запрет"] * (MAX_FORBIDDEN + 1)},
        {"forbidden": ["я" * 201]},
        {"samples": [{"review": "Да", "reply": "Да"}] * (MAX_SAMPLES + 1)},
        {"samples": [{"review": "Да", "reply": " "}]},
        {"contact_line": "нуль\x00"},
        {"enabled": False},
    ],
    ids=["no-signature", "many-bans", "long-ban", "many-samples", "half-sample", "nul", "flag"],
)
async def test_bad_settings_are_refused_and_nothing_changes(
    browser: AsyncClient, portal_hotel: PortalHotel, change: dict[str, Any]
) -> None:
    await _hotel(portal_hotel.tenant_id)
    await _enter(browser, portal_hotel, StaffRole.MANAGER)
    assert (await _save(browser, {**SETTINGS, **change})).status_code == 422
    assert await _stored(portal_hotel.tenant_id) == ReviewRepliesConfig(enabled=True)


async def test_settings_are_for_the_manager_only(
    browser: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    await _enter(browser, portal_hotel, StaffRole.SENIOR, access=True)
    assert (await browser.get(f"{PAGE}/settings")).status_code == 404
    assert (await _save(browser, SETTINGS)).status_code == 403


async def test_manager_gives_and_removes_access_with_a_journal_line(
    app: FastAPI, browser: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as other:
        user_id, _ = await _enter(other, portal_hotel)
        await submit_login(browser, portal_hotel.login)
        assert reviews.TEAM_SET in (await browser.get(f"{HOME}/team")).text

        assert (await _give(browser, user_id, True)).status_code == 200
        assert (await _give(browser, user_id, True)).status_code == 200  # повтор — не строка
        assert (await other.get(PAGE)).status_code == 200
        team = (await browser.get(f"{HOME}/team")).text
        assert reviews.TEAM_NOTE in team and reviews.TEAM_REMOVE in team
        assert (await _give(other, user_id, True)).status_code == 403  # не менеджер

        # Раздел выключен: дать нельзя, снять можно.
        await _hotel(portal_hotel.tenant_id, ReviewRepliesConfig(enabled=False))
        assert (await _give(browser, user_id, True)).status_code == 404
        assert (await _give(browser, user_id, False)).status_code == 200
        await _hotel(portal_hotel.tenant_id)
        assert (await other.get(PAGE)).status_code == 404

    with tenant_context(portal_hotel.tenant_id):
        async with session_scope() as session:
            rows = list(
                await session.scalars(select(StaffActionLog).order_by(StaffActionLog.occurred_at))
            )
    assert [(row.action, row.subject_user_id) for row in rows] == [
        (StaffAction.REVIEWS_ACCESS_SET, user_id),
        (StaffAction.REVIEWS_ACCESS_REMOVED, user_id),
    ]
    changes = (await browser.get(f"{HOME}/changes")).text
    assert "Выдан доступ к ответам на отзывы" in changes and EMPLOYEE in changes


async def test_access_is_refused_to_strangers_and_the_superadmin(
    app: FastAPI,
    browser: AsyncClient,
    portal_hotel: PortalHotel,
    neighbour: uuid.UUID,
) -> None:
    await _hotel(portal_hotel.tenant_id)
    stranger = await create_staff_user(unique_login(), tenant_id=neighbour, role=StaffRole.STAFF)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as other:
        superadmin = await _superadmin_session(other, portal_hotel)
    await submit_login(browser, portal_hotel.login)

    foreign = await _give(browser, stranger, True)
    assert (foreign.status_code, _code(foreign)) == (404, "ERR-AUTH-008")
    admin = await _give(browser, superadmin, True)
    assert (admin.status_code, _code(admin)) == (409, "ERR-AUTH-013")
