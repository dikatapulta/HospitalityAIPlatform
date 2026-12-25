"""Страница гостя и вход по ссылке заезда `/w/{slug}/b/{token}` (spec 0101 §4, §10, #1552).

До дня заезда — «ждём вас» без кнопок, сессии и записей; со дня заезда — номер комнаты и
вход каноном ссылки привязки; без проживания брони — один ответ; замок, погашенная ссылка,
лимиты по адресу и по ссылке; заголовки страницы; токен не попадает в `http_request`.
Тест на верхнем уровне: Fake PMS живёт в `integrations/` (контракт 2 import-linter).
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import date, timedelta

import pytest
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import func, select

from hospitality.app import create_app
from hospitality.channels.common.consent import CONSENT_VERSION, consent_button_label
from hospitality.channels.web.arrival import texts
from hospitality.integrations.pms import FakePmsAdapter
from hospitality.modules.guests import api as guests_api
from hospitality.modules.guests.models import ConsentRecord, GuestSession
from hospitality.modules.prearrival import api as prearrival_api
from hospitality.modules.prearrival.api import LinkDelivery
from hospitality.shared.config import get_settings
from hospitality.shared.db import session_scope
from hospitality.shared.logging import configure_logging
from hospitality.shared.tenancy import tenant_context
from tests.conftest import (  # noqa: F401  (реимпорт общих фикстур для pytest)
    FakeRateLimitRedis,
    _clean_log_context,
    _frozen_ratelimit_clock,
    canonical_database,
    migrated_database_name,
)
from tests.prearrival_hotel import (  # noqa: F401  (фикстуры для pytest)
    add_hotel,
    check_in_booking,
    check_out_booking,
    hotel,
    invite_links,
    invites,
    issue,
    pms,
    report,
    today,
)
from tests.test_logging import read_log_records

SLUG = "hotel-prearrival"
BASE = f"/w/{SLUG}/b"


@pytest.fixture(autouse=True)
def _fake_rate_limit() -> Iterator[None]:
    """Свой MonkeyPatch — канон `staff_portal/tests/conftest.py::_fake_rate_limit`."""
    patcher = pytest.MonkeyPatch()
    redis = FakeRateLimitRedis()
    patcher.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: redis)
    yield
    patcher.undo()


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    """Первым в тесте: `create_app` кладёт в порт свой адаптер PMS, `pms` — поверх него."""
    async with AsyncClient(
        transport=ASGITransport(app=create_app()), base_url="https://test"
    ) as client:
        yield client


@pytest.fixture
def limits(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    yield monkeypatch
    get_settings.cache_clear()


async def _enter(client: AsyncClient, token: str, room: str | None) -> Response:
    body = {} if room is None else {"room_number": room}
    return await client.post(f"{BASE}/{token}/room", json=body)


def _refused(response: Response, status: int, message: str) -> None:
    error = response.json()["error"]
    assert (response.status_code, error["code"], error["message"]) == (
        status,
        "ERR-WEB-008",
        message,
    )
    assert "guest_session" not in response.cookies


async def _sessions(hotel: uuid.UUID) -> int:
    with tenant_context(hotel):
        async with session_scope() as session:
            return await session.scalar(select(func.count()).select_from(GuestSession)) or 0


async def _arrival_token(
    pms: FakePmsAdapter, hotel: uuid.UUID, *, day: date | None = None, room: str | None = None
) -> str:
    """Бронь A1 с заездом `day` (сегодня) и ссылкой; `room` — уже заселена в эту комнату."""
    await report(pms, hotel, ("A1", day or today()))
    token = await issue(hotel, "A1", LinkDelivery.PAPER)
    if room is not None:
        await check_in_booking(pms, hotel, room, "A1")
    return token


async def test_before_arrival_day_page_only_says_when(
    client: AsyncClient, pms: FakePmsAdapter, hotel: uuid.UUID
) -> None:
    tomorrow = today() + timedelta(days=1)
    token = await _arrival_token(pms, hotel, day=tomorrow)

    page = await client.get(f"{BASE}/{token}")

    assert page.status_code == 200
    assert texts.expected_on(SLUG, tomorrow) in page.text
    assert texts.CHAT_AFTER_CHECK_IN in page.text
    assert "A1" not in page.text  # номер брони страница не показывает
    for absent in ("<button", "<input", CONSENT_VERSION, "/room"):
        assert absent not in page.text
    # Запрос мимо страницы: сессии нет, попытка не считается.
    _refused(await _enter(client, token, "305"), 409, texts.expected_on(SLUG, tomorrow))
    assert await _sessions(hotel) == 0
    [link] = await invite_links(hotel, (await invites(hotel))["A1"].id)
    assert link.room_attempts == 0


async def test_arrival_day_page_asks_room_and_consent(
    client: AsyncClient, pms: FakePmsAdapter, hotel: uuid.UUID
) -> None:
    token = await _arrival_token(pms, hotel)

    page = await client.get(f"{BASE}/{token}")

    assert texts.WELCOME in page.text
    assert 'id="room"' in page.text and 'location.pathname + "/room"' in page.text
    assert CONSENT_VERSION in page.text and consent_button_label(None) in page.text
    assert "A1" not in page.text and token not in page.text
    assert await _sessions(hotel) == 0  # открытие страницы — не вход


async def test_token_pages_hide_their_address_and_stay_out_of_search(
    client: AsyncClient, pms: FakePmsAdapter, hotel: uuid.UUID
) -> None:
    """И у ссылки заезда, и у ссылки с листка: токен стоит в адресе страницы."""
    arrival = await _arrival_token(pms, hotel)
    for token in (arrival, uuid.uuid4().hex):
        headers = (await client.get(f"{BASE}/{token}")).headers
        assert headers["referrer-policy"] == "no-referrer"
        assert "noindex" in headers["x-robots-tag"]
        assert headers["cache-control"] == "no-store"


async def test_right_room_opens_the_chat_and_same_browser_returns_without_room(
    client: AsyncClient, pms: FakePmsAdapter, hotel: uuid.UUID
) -> None:
    token = await _arrival_token(pms, hotel, room="305")

    entered = await _enter(client, token, " 305 ")

    assert entered.status_code == 200, entered.text
    assert entered.json() == {"room_number": "305", "chat_url": f"/g/{SLUG}/305"}
    assert (await client.get(f"/g/{SLUG}/305/messages")).status_code == 200
    with tenant_context(hotel):
        async with session_scope() as session:
            assert await session.scalar(select(func.count()).select_from(ConsentRecord)) == 1

    # Тот же браузер номер не вводит (§4 п. 4) и остаётся в своём диалоге (#223).
    again = await client.get(f"{BASE}/{token}")
    assert 'id="room"' not in again.text and 'location.pathname + "/room"' in again.text
    assert (await _enter(client, token, None)).status_code == 200
    with tenant_context(hotel):
        async with session_scope() as session:
            identities = await session.scalars(select(GuestSession.guest_identity_id))
            assert len(set(identities)) == 1

    # Другой браузер — снова с номером; без номера и без сессии — 401, страница спросит заново.
    client.cookies.clear()
    assert 'id="room"' in (await client.get(f"{BASE}/{token}")).text
    without_room = await _enter(client, token, None)
    assert (without_room.status_code, without_room.json()["error"]["code"]) == (401, "ERR-WEB-002")


async def test_session_of_another_booking_still_asks_room(
    client: AsyncClient, pms: FakePmsAdapter, hotel: uuid.UUID
) -> None:
    await report(pms, hotel, ("A1", today()), ("B1", today()))
    token_a, token_b = await issue(hotel, "A1"), await issue(hotel, "B1")
    await check_in_booking(pms, hotel, "305", "A1")
    await check_in_booking(pms, hotel, "410", "B1")
    assert (await _enter(client, token_a, "305")).status_code == 200

    assert 'id="room"' in (await client.get(f"{BASE}/{token_b}")).text
    _refused(await _enter(client, token_b, None), 403, texts.WRONG_ROOM)


async def test_without_stay_one_answer_attempts_and_ip_budget_untouched(
    client: AsyncClient, pms: FakePmsAdapter, hotel: uuid.UUID, limits: pytest.MonkeyPatch
) -> None:
    """Снимок «в доме» ещё не пришёл: ответ один на любой номер; гости с одного адреса
    отеля от этих повторов вход не теряют."""
    limits.setenv("GUEST_BIND_LINK_CONSUME_RATE_LIMIT_ATTEMPTS", "1")
    get_settings.cache_clear()
    token = await _arrival_token(pms, hotel)

    for room in ("305", "999", "1"):
        _refused(await _enter(client, token, room), 409, texts.NOT_IN_HOUSE)

    [link] = await invite_links(hotel, (await invites(hotel))["A1"].id)
    assert link.room_attempts == 0
    await check_in_booking(pms, hotel, "305", "A1")
    assert (await _enter(client, token, "305")).status_code == 200


async def test_wrong_rooms_lock_the_link_and_page_says_so(
    client: AsyncClient, pms: FakePmsAdapter, hotel: uuid.UUID
) -> None:
    token = await _arrival_token(pms, hotel, room="305")

    for n in range(4):
        _refused(await _enter(client, token, f"40{n}"), 403, texts.WRONG_ROOM)
    _refused(await _enter(client, token, "404"), 403, texts.LOCKED)
    _refused(await _enter(client, token, "305"), 403, texts.LOCKED)

    page = await client.get(f"{BASE}/{token}")
    assert texts.LOCKED in page.text and "<button" not in page.text


async def test_room_under_limit_is_not_called_a_locked_link(
    client: AsyncClient, pms: FakePmsAdapter, hotel: uuid.UUID, limits: pytest.MonkeyPatch
) -> None:
    """Комната заперта чужими попытками: ссылка гостя цела — «заблокирована» было бы неправдой."""
    limits.setattr("hospitality.modules.prearrival.links._room_limit", lambda: (1, 600))
    await report(pms, hotel, ("A1", today()), ("B1", today()))
    token_a, token_b = await issue(hotel, "A1"), await issue(hotel, "B1")
    await check_in_booking(pms, hotel, "305", "A1")
    await check_in_booking(pms, hotel, "410", "B1")
    _refused(await _enter(client, token_b, "305"), 403, texts.WRONG_ROOM)

    walled = await _enter(client, token_a, "305")

    assert (walled.status_code, walled.json()["error"]["code"]) == (429, "ERR-WEB-005")
    assert 'id="room"' in (await client.get(f"{BASE}/{token_a}")).text


async def test_revoked_link_and_checked_out_booking_say_link_is_over(
    client: AsyncClient, pms: FakePmsAdapter, hotel: uuid.UUID
) -> None:
    await report(pms, hotel, ("A1", today()))
    old = await issue(hotel, "A1", LinkDelivery.PAPER)
    new = await issue(hotel, "A1", LinkDelivery.PAPER)  # повторная печать гасит прежний листок

    page = await client.get(f"{BASE}/{old}")
    assert texts.EXPIRED in page.text and "<button" not in page.text
    _refused(await _enter(client, old, "305"), 403, texts.EXPIRED)

    await check_in_booking(pms, hotel, "305", "A1")
    assert (await _enter(client, new, "305")).status_code == 200
    await check_out_booking(pms, hotel, "A1")
    client.cookies.clear()
    _refused(await _enter(client, new, "305"), 403, texts.EXPIRED)


async def test_every_attempt_spends_the_link_budget(
    client: AsyncClient, pms: FakePmsAdapter, hotel: uuid.UUID, limits: pytest.MonkeyPatch
) -> None:
    limits.setenv("GUEST_ARRIVAL_LINK_RATE_LIMIT_ATTEMPTS", "2")
    get_settings.cache_clear()
    await report(pms, hotel, ("A1", today()), ("B1", today()))
    token_a, token_b = await issue(hotel, "A1"), await issue(hotel, "B1")

    statuses = [(await _enter(client, token_a, "305")).status_code for _ in range(3)]

    assert statuses == [409, 409, 429]
    assert (await _enter(client, token_b, "410")).status_code == 409  # у соседа свой счёт


async def test_refused_tokens_spend_the_ip_budget_shared_with_sheets(
    client: AsyncClient, pms: FakePmsAdapter, hotel: uuid.UUID, limits: pytest.MonkeyPatch
) -> None:
    limits.setenv("GUEST_BIND_LINK_CONSUME_RATE_LIMIT_ATTEMPTS", "2")
    get_settings.cache_clear()
    token = await _arrival_token(pms, hotel, room="305")
    for _ in range(2):
        _refused(await _enter(client, uuid.uuid4().hex, "305"), 403, texts.EXPIRED)

    walled = await _enter(client, token, "305")

    assert (walled.status_code, walled.json()["error"]["code"]) == (429, "ERR-WEB-005")
    # Страница этому адресу о токене больше ничего не говорит: общая, с кнопкой.
    page = await client.get(f"{BASE}/{token}")
    assert page.status_code == 200 and texts.WELCOME not in page.text


async def test_cross_site_form_does_not_bind(
    client: AsyncClient, pms: FakePmsAdapter, hotel: uuid.UUID
) -> None:
    """Login-CSRF (#160): форма с чужого сайта JSON без preflight не отправит."""
    token = await _arrival_token(pms, hotel, room="305")

    response = await client.post(f"{BASE}/{token}/room", data={"room_number": "305"})

    assert (response.status_code, response.json()["error"]["code"]) == (422, "ERR-PLATFORM-002")
    assert await _sessions(hotel) == 0


async def test_links_disabled_page_is_the_sheet_one_and_entry_is_404(
    client: AsyncClient, pms: FakePmsAdapter, canonical_database: None
) -> None:
    await add_hotel(SLUG, links=False)
    token = uuid.uuid4().hex

    page = await client.get(f"{BASE}/{token}")
    assert page.status_code == 200 and 'location.pathname + "/session"' in page.text
    refused = await _enter(client, token, "305")
    assert (refused.status_code, refused.json()["error"]["code"]) == (404, "ERR-PREARRIVAL-003")


async def test_token_of_another_hotel_is_unknown_here(
    client: AsyncClient, pms: FakePmsAdapter, hotel: uuid.UUID
) -> None:
    await add_hotel("hotel-other")
    token = await _arrival_token(pms, hotel, room="305")

    page = await client.get(f"/w/hotel-other/b/{token}")
    assert texts.WELCOME not in page.text
    entered = await client.post(f"/w/hotel-other/b/{token}/room", json={"room_number": "305"})
    _refused(entered, 403, texts.EXPIRED)


async def test_token_never_reaches_the_log(
    client: AsyncClient,
    pms: FakePmsAdapter,
    hotel: uuid.UUID,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Токен ссылки — пропуск: в `http_request` и остальных записях его нет, и у подпути тоже."""
    token = await _arrival_token(pms, hotel, room="305")
    configure_logging()
    capsys.readouterr()

    await client.get(f"{BASE}/{token}")
    await _enter(client, token, "999")
    await _enter(client, token, "305")

    records = read_log_records(capsys)
    paths = [record["path"] for record in records if record["event"] == "http_request"]
    assert paths == [f"{BASE}/***", f"{BASE}/***/room", f"{BASE}/***/room"]
    assert token not in str(records)


async def test_stay_card_flag_needs_paper_entry(
    client: AsyncClient, pms: FakePmsAdapter, hotel: uuid.UUID
) -> None:
    """Вошёл по ссылке письма — листок на карточке не назван, вошёл листком — назван."""
    await report(pms, hotel, ("A1", today()))
    paper = await issue(hotel, "A1", LinkDelivery.PAPER)
    email = await issue(hotel, "A1", LinkDelivery.EMAIL)
    await check_in_booking(pms, hotel, "305", "A1")
    with tenant_context(hotel):
        stay = await guests_api.find_active_stay("305")
        assert stay is not None
        assert await prearrival_api.arrival_entries(stay.id) == frozenset()

    assert (await _enter(client, email, "305")).status_code == 200
    with tenant_context(hotel):
        assert await prearrival_api.arrival_entries(stay.id) == {LinkDelivery.EMAIL}
    assert (await _enter(client, paper, "305")).status_code == 200
    with tenant_context(hotel):
        assert await prearrival_api.arrival_entries(stay.id) == set(LinkDelivery)
