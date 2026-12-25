"""«Предложить ответ» в карточке запроса (spec 0098 §7, ADR-030; #1517): кому видна кнопка, что
уходит модели и что возвращается менеджеру. Провайдер шлюза — Fake-адаптер (ADR-007).

Кнопки нет и действие закрыто без выключателя контура или модели (404), без отметки согласия
своего пункта бланка (403 до модели) и у «смотрит» (403).
"""

# ruff: noqa: F811

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Protocol

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response

from hospitality.ai.gateway.api import MockLlmProvider, MockTurn, ScriptedLlmProvider
from hospitality.app import create_app
from hospitality.modules.sales import api as sales_api
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import AiRecipient, StaffRole
from hospitality.platform.sales_config import SalesConfig
from hospitality.platform.staff_sales_access import set_member_sales_access
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.ports.mailbox import IncomingMail, MailboxPort, set_mailbox
from hospitality.staff_portal import ai_consent, sales_draft
from hospitality.staff_portal.sales_draft_api import get_sales_draft_provider
from hospitality.staff_portal.tests.conftest import (
    HOTEL_NAME,
    HOTEL_SLUG,
    PortalHotel,
    submit_login,
)
from tests.conftest import (  # noqa: F401  (фикстуры)
    fake_file_storage,
    fake_mailbox,
    fake_text_anonymizer,
)
from tests.test_staff_auth import create_staff_user, unique_login

SALES = f"/staff/{HOTEL_SLUG}/sales"
API = f"/staff/{HOTEL_SLUG}/api/sales"
SAME_ORIGIN = {"origin": "https://test"}
MODEL = "claude-sonnet-5"
BUTTON = "data-sales-draft"
SELLER = "Марина Продажникова"
COMPANY = "ТОО «Ромашка Трэвел»"
CONTACT = "Пётр Образцов"
MAIL = "p.obraztsov@client.test"
BOX = "sales@hotel.test"
SUMMARY = "Просят цену для Ромашки, звонил Образцов"
CHOICE = {"letter": "reply", "language": "ru"}


@dataclass(frozen=True)
class Card:
    client: AsyncClient
    href: str
    action: str

    async def propose(self, **choice: Any) -> Response:
        return await self.client.post(self.action, json={**CHOICE, **choice}, headers=SAME_ORIGIN)


@pytest.fixture(autouse=True)
def draft_env() -> Iterator[pytest.MonkeyPatch]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ENABLE_SALES_DRAFT", "true")
        patch.setenv("LLM_MODEL_SALES", MODEL)
        patch.setenv("LLM_MAX_ATTEMPTS", "1")
        patch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-never-sent")
        get_settings.cache_clear()
        yield patch
    get_settings.cache_clear()


@pytest.fixture
async def app() -> FastAPI:
    """Провайдер по умолчанию — фейк без ответов: тест, дошедший до модели без `_answer_with`,
    падает, а не идёт к настоящему API."""
    application = create_app()
    silent = ScriptedLlmProvider([], model=MODEL)
    application.dependency_overrides[get_sales_draft_provider] = lambda: silent
    return application


@pytest.fixture
async def browser(app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as client:
        yield client


def _answer_with(app: FastAPI, *turns: MockTurn) -> ScriptedLlmProvider:
    provider = ScriptedLlmProvider(list(turns), model=MODEL)
    app.dependency_overrides[get_sales_draft_provider] = lambda: provider
    return provider


async def _enter(
    client: AsyncClient,
    hotel: PortalHotel,
    *marks: str,
    consents: tuple[AiRecipient, ...] = tuple(AiRecipient),
) -> None:
    login = unique_login()
    user_id = await create_staff_user(
        login,
        tenant_id=hotel.tenant_id,
        role=StaffRole.STAFF,
        display_name=SELLER,
        ai_consents=consents,
    )
    await set_member_sales_access(
        user_id,
        hotel.tenant_id,
        sales_api.SalesAccess.from_marks(marks),
        actor_user_id=hotel.user_id,
    )
    assert (await submit_login(client, login)).status_code == 303


async def _card(client: AsyncClient, hotel: PortalHotel, **sales: Any) -> Card:
    """Группа на 20 номеров с клиентом, контактом и черновиком расчёта — руками сотрудника."""
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            hotel.tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                sales_enabled=True,
                sales=SalesConfig.model_validate(sales),
            ),
        )
    await _enter(client, hotel, "rooms:head")

    async def post(path: str, payload: object) -> Any:
        response = await client.post(f"{API}{path}", json=payload, headers=SAME_ORIGIN)
        assert response.status_code == 200, response.text
        return response.json()

    client_id = (await post("/clients", {"kind": "agency", "name": COMPANY}))["id"]
    await post(
        f"/clients/{client_id}/contacts",
        {"full_name": CONTACT, "phone": "+7 701 000 00 00", "email": MAIL, "language": "en"},
    )
    check_in = utc_now().date() + timedelta(days=60)
    dates = {
        "check_in": check_in.isoformat(),
        "check_out": (check_in + timedelta(days=3)).isoformat(),
    }
    inquiry = {
        "department": "rooms",
        "source": "phone",
        "summary": SUMMARY,
        "client_id": client_id,
        "rooms_count": 20,
        **dates,
    }
    created = await post("/inquiries", inquiry)
    line = {"kind": "room", "room_type": "Стандарт", "rooms": 20, "price": "25000", **dates}
    terms = f"Оплачивает {COMPANY} за 10 дней до заезда"
    await post(
        f"/inquiries/{created['id']}/quote",
        {"lines": [line], "valid_until": None, "payment_terms": terms, "cancellation_terms": None},
    )
    return Card(client, created["href"], f"{API}/inquiries/{created['id']}/draft")


async def test_draft_hides_names_from_the_model_and_returns_them_to_the_manager(
    app: FastAPI, browser: AsyncClient, portal_hotel: PortalHotel
) -> None:
    card = await _card(browser, portal_hotel, group_price_needs_approval=False)
    contact_id = await _contact_id(card)
    update = {"contact_id": contact_id}
    edited = await browser.post(
        card.action.removesuffix("/draft"), json=update, headers=SAME_ORIGIN
    )
    assert edited.status_code == 200, edited.text
    page = (await browser.get(card.href)).text
    assert BUTTON in page and "built-in method" not in page
    for key, label in sales_draft.TEXTS.items():  # каждая надпись — на странице
        # «Вставить в письмо» — только с ящиком, подсказка о письме — только со своим режимом.
        assert (label in page) is (key not in {"insert", "from_letter"}), key
    assert '<option value="en" selected>English</option>' in page  # язык контактного лица
    checked = f"{card.action.removesuffix('/draft')}/availability"
    assert (await browser.post(checked, json={}, headers=SAME_ORIGIN)).status_code == 200

    answer = "Dear {контакт},\n\nTotal {итог}. Terms: {условия оплаты}. Extra 900 KZT, {скидка}."
    provider = _answer_with(app, MockTurn(text=answer))
    response = await card.propose(language="en")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["text"] == (
        f"Dear {CONTACT},\n\nTotal 1,500,000\u00a0KZT. Terms: Оплачивает {COMPANY} за 10 дней до "
        f"заезда. Extra 900 KZT, {{скидка}}.\n\nKind regards,\n{SELLER}\n{HOTEL_NAME}"
    )
    assert body["sums"] == ["900 KZT"] and body["unfilled"] == ["{скидка}"]
    assert body["price_note"] is None

    [request] = provider.calls
    assert request.purpose == "sales"
    sent = json.dumps(request.model_dump(mode="json"), ensure_ascii=False)
    for secret in (COMPANY, "Ромашк", CONTACT, "Образцов", SELLER, SUMMARY, "701", "25000"):
        assert secret not in sent
    assert body["seen"] in request.messages[0].content
    assert "Условия оплаты: {условия оплаты}" in body["seen"]


async def _contact_id(card: Card) -> str:
    page = (await card.client.get(card.href)).text
    contacts = page.split('name="contact_id"', 1)[1].split("</select>", 1)[0]
    marker = f">{CONTACT}</option>"
    return contacts.split(marker, 1)[0].rsplit('value="', 1)[1].split('"', 1)[0]


async def test_unapproved_price_is_not_in_the_draft(
    app: FastAPI, browser: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Цену группы утверждает руководитель: черновик её клиенту не называет, даже если модель
    вписала место для суммы, — а менеджер видит почему."""
    card = await _card(browser, portal_hotel)
    _answer_with(app, MockTurn(text="Здравствуйте! Всего {итог}."))

    body = (await card.propose()).json()

    assert "500" not in body["text"] and body["unfilled"] == ["{итог}"]
    assert body["price_note"] == sales_draft.PRICE_NOTES[sales_api.DraftPrice.UNAPPROVED]


async def test_shorter_and_longer_are_new_drafts_of_the_same_card(
    app: FastAPI, browser: AsyncClient, portal_hotel: PortalHotel
) -> None:
    card = await _card(browser, portal_hotel)
    provider = _answer_with(app, MockTurn(text="Коротко."), MockTurn(text="Подробно."))
    assert (await card.propose(length="shorter")).status_code == 200
    assert (await card.propose(length="longer")).status_code == 200
    shorter, longer = (call.messages[0].content for call in provider.calls)
    assert "Длина: короче обычной" in shorter and "Длина: подробнее обычной" in longer
    assert "Коротко" not in longer  # прежний черновик модели не возвращается


@pytest.mark.parametrize(
    ("name", "value"), [("ENABLE_SALES_DRAFT", "false"), ("LLM_MODEL_SALES", "")]
)
async def test_switched_off_there_is_no_button_and_no_action(
    browser: AsyncClient,
    portal_hotel: PortalHotel,
    draft_env: pytest.MonkeyPatch,
    name: str,
    value: str,
) -> None:
    card = await _card(browser, portal_hotel)
    draft_env.setenv(name, value)
    get_settings.cache_clear()

    assert BUTTON not in (await browser.get(card.href)).text
    assert (await card.propose()).status_code == 404


async def test_only_the_own_mark_of_consent_opens_the_button(
    app: FastAPI, browser: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Отметка пункта 3 («Идеи», «Оформить») подписана за другое: кнопку она не открывает."""
    card = await _card(browser, portal_hotel)
    provider = _answer_with(app, MockTurn(text="Здравствуйте!"))
    others = tuple(mark for mark in AiRecipient if mark is not AiRecipient.ANTHROPIC_SALES)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as other:
        await _enter(other, portal_hotel, "rooms:member", consents=others)
        assert BUTTON not in (await other.get(card.href)).text
        refused = await Card(other, card.href, card.action).propose()
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == "ERR-AUTH-003"
    assert provider.calls == []


async def test_viewer_has_no_button_and_no_draft(
    app: FastAPI, browser: AsyncClient, portal_hotel: PortalHotel
) -> None:
    card = await _card(browser, portal_hotel)
    provider = _answer_with(app, MockTurn(text="Здравствуйте!"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as viewer:
        await _enter(viewer, portal_hotel, "viewer")
        assert BUTTON not in (await viewer.get(card.href)).text
        refused = await Card(viewer, card.href, card.action).propose()
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == "ERR-SALES-006"
    assert provider.calls == []


async def test_gateway_failure_keeps_the_card_working(
    app: FastAPI, browser: AsyncClient, portal_hotel: PortalHotel, draft_env: pytest.MonkeyPatch
) -> None:
    """Дневной бюджет исчерпан — код шлюза; карточка и текст «Черновик сейчас не получить» есть."""
    card = await _card(browser, portal_hotel)
    draft_env.setenv("LLM_SALES_DAILY_BUDGET_USD", "0")
    get_settings.cache_clear()
    app.dependency_overrides[get_sales_draft_provider] = lambda: MockLlmProvider(model=MODEL)

    response = await card.propose()

    assert response.status_code == 429
    assert response.json()["error"]["code"] == "ERR-AI-002"
    assert (
        f'data-msg-failed="{sales_draft.MESSAGES["failed"]}"' in (await browser.get(card.href)).text
    )


async def test_action_needs_the_same_origin_and_known_choices(
    browser: AsyncClient, portal_hotel: PortalHotel
) -> None:
    card = await _card(browser, portal_hotel)
    assert (await browser.post(card.action, json=CHOICE)).status_code == 403
    assert (await card.propose(language="de")).status_code == 422
    unknown = card.action.replace(card.action.split("/")[-2], str(uuid.uuid4()))
    assert (await Card(browser, card.href, unknown).propose()).status_code == 404


# --- «Ответ на письмо клиента» (spec 0100 §10; #1530) ------------------------

BY_LETTER = 'value="client_letter"'
FROM_LETTER = {"letter": "client_letter"}
CLIENT_TEXT = f"Марина, нас 38 гостей. Можно ли поздний выезд? {CONTACT}, +7 701 000 00 00"


class MailboxJournal(MailboxPort, Protocol):
    def deliver(self, tenant_id: uuid.UUID, mailbox: str, mail: IncomingMail) -> None: ...


@pytest.fixture
def letter_env(draft_env: pytest.MonkeyPatch, fake_file_storage: object) -> pytest.MonkeyPatch:
    """Выключатель режима — до `app`: обезличиватель кладёт в порт composition root. Ключ, которым
    шифруются письма, — у фикстуры хранилища."""
    draft_env.setenv("ENABLE_SALES_DRAFT_FROM_LETTER", "true")
    get_settings.cache_clear()
    return draft_env


async def _card_with_letter(
    client: AsyncClient, hotel: PortalHotel, mailbox: MailboxJournal, text: str = CLIENT_TEXT
) -> Card:
    """Карточка и письмо контактного лица: разбор почты кладёт его в этот запрос."""
    card = await _card(client, hotel, mailboxes=[{"department": "rooms", "address": BOX}])
    mail = IncomingMail(
        message_id="<one@client.test>",
        from_address=MAIL,
        to_addresses=(BOX,),
        subject=f"Группа {COMPANY}",
        text=text,
        received_at=utc_now(),
    )
    mailbox.deliver(hotel.tenant_id, BOX, mail)
    await sales_api.sync_mailboxes()
    return card


async def test_letter_reaches_the_model_only_with_tags(
    letter_env: pytest.MonkeyPatch,
    app: FastAPI,
    browser: AsyncClient,
    portal_hotel: PortalHotel,
    fake_mailbox: MailboxJournal,
) -> None:
    card = await _card_with_letter(browser, portal_hotel, fake_mailbox)
    page = (await browser.get(card.href)).text
    assert BY_LETTER in page and sales_draft.TEXTS["from_letter"] in page
    assert f"{BY_LETTER} selected" not in page  # отдать письмо ИИ решает менеджер

    provider = _answer_with(app, MockTurn(text="Здравствуйте, [ИМЯ_2]! Поздний выезд уточним."))
    response = await card.propose(**FROM_LETTER)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["text"].startswith(f"Здравствуйте, {CONTACT}! Поздний выезд уточним.")
    assert (body["unfilled"], body["letter_note"]) == ([], None)
    [request] = provider.calls
    sent = json.dumps(request.model_dump(mode="json"), ensure_ascii=False)
    for secret in ("Ромашк", "Образцов", "Марина", "client.test", "701", SUMMARY):
        assert secret not in sent
    assert "нас 38 гостей. Можно ли поздний выезд?" in sent
    assert "Письмо клиента:" in body["seen"] and "Образцов" not in body["seen"]


async def test_other_options_never_send_the_letter(
    letter_env: pytest.MonkeyPatch,
    app: FastAPI,
    browser: AsyncClient,
    portal_hotel: PortalHotel,
    fake_mailbox: MailboxJournal,
) -> None:
    card = await _card_with_letter(browser, portal_hotel, fake_mailbox)
    provider = _answer_with(app, MockTurn(text="Здравствуйте!"))
    assert (await card.propose()).status_code == 200
    assert "38 гостей" not in provider.calls[0].model_dump_json()


async def test_long_letter_is_marked(
    letter_env: pytest.MonkeyPatch,
    app: FastAPI,
    browser: AsyncClient,
    portal_hotel: PortalHotel,
    fake_mailbox: MailboxJournal,
) -> None:
    card = await _card_with_letter(browser, portal_hotel, fake_mailbox, "слово " * 3000)
    _answer_with(app, MockTurn(text="Здравствуйте!"))
    body = (await card.propose(**FROM_LETTER)).json()
    assert body["letter_note"] == sales_draft.LETTER_CUT_NOTE


async def test_broken_anonymizer_sends_nothing(
    letter_env: pytest.MonkeyPatch,
    app: FastAPI,
    browser: AsyncClient,
    portal_hotel: PortalHotel,
    fake_mailbox: MailboxJournal,
    fake_text_anonymizer: Any,
) -> None:
    card = await _card_with_letter(browser, portal_hotel, fake_mailbox)
    provider = _answer_with(app, MockTurn(text="Здравствуйте!"))
    fake_text_anonymizer.unavailable = True
    refused = await card.propose(**FROM_LETTER)
    assert refused.status_code == 503
    assert refused.json()["error"]["code"] == "ERR-ANONYMIZER-001"
    assert provider.calls == []
    message = sales_draft.MESSAGES["not_anonymized"]
    assert f'data-msg-not-anonymized="{message}"' in (await browser.get(card.href)).text


async def test_without_a_letter_there_is_no_option(
    letter_env: pytest.MonkeyPatch, app: FastAPI, browser: AsyncClient, portal_hotel: PortalHotel
) -> None:
    card = await _card(browser, portal_hotel)
    provider = _answer_with(app, MockTurn(text="Здравствуйте!"))
    page = (await browser.get(card.href)).text
    assert BUTTON in page and BY_LETTER not in page
    refused = await card.propose(**FROM_LETTER)
    assert refused.json()["error"]["code"] == "ERR-SALES-001"
    assert provider.calls == []


@pytest.mark.parametrize("contour", ["switched_off", "hotel_copy"])
async def test_mode_is_closed_without_its_switch_and_on_the_hotel_copy(
    draft_env: pytest.MonkeyPatch,
    browser: AsyncClient,
    portal_hotel: PortalHotel,
    fake_file_storage: object,
    fake_mailbox: MailboxJournal,
    contour: str,
) -> None:
    """Выключателя нет — режима нет. На копии отеля нет и с выключателем: Fake не подключается."""
    if contour == "hotel_copy":
        draft_env.setenv("ENABLE_SALES_DRAFT_FROM_LETTER", "true")
        draft_env.setenv("SENTRY_ENVIRONMENT", "pilot")
        get_settings.cache_clear()
    application = create_app()
    set_mailbox(fake_mailbox)  # `create_app` поставил свой ящик: без этого письма в карточке нет
    provider = _answer_with(application, MockTurn(text="Здравствуйте!"))
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="https://test"
    ) as client:
        card = await _card_with_letter(client, portal_hotel, fake_mailbox)
        page = (await client.get(card.href)).text
        assert "нас 38 гостей" in page  # письмо в карточке есть — дело не в нём
        assert BUTTON in page and BY_LETTER not in page
        refused = await card.propose(**FROM_LETTER)
        assert refused.status_code == 404
        assert "ERR-SALES-001" not in refused.text  # «письма нет» — тоже 404
    assert provider.calls == []


def test_consent_chip_and_form_point_appear_with_the_switch(
    draft_env: pytest.MonkeyPatch,
) -> None:
    config = TenantConfig(
        profile=HotelProfile(city="Almaty", country_code="KZ"),
        timezone="Asia/Almaty",
        default_language="ru",
        sales_enabled=True,
    )
    assert ai_consent.team_recipients(config) == [AiRecipient.ANTHROPIC_SALES]
    assert "по пункту 2, 3 или 6." in ai_consent.team_hint([AiRecipient.ANTHROPIC_SALES])
    assert ai_consent.team_recipients(config.model_copy(update={"sales_enabled": False})) == []
    draft_env.setenv("ENABLE_SALES_DRAFT", "false")
    get_settings.cache_clear()
    assert ai_consent.team_recipients(config) == []
