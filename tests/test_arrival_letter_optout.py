"""«Не присылать такие письма» — страница и одношаговая отписка (spec 0101 §6, #1553).

Адрес отписки берётся из ушедшего письма, как его возьмёт почтовая программа гостя:
письмо → `List-Unsubscribe` → POST → следующая бронь с этим адресом письма не получает.
Там же — команда оператора `tools/arrival_optout`.
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from urllib.parse import urlsplit

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, update
from structlog.testing import capture_logs

from hospitality.app import create_app
from hospitality.channels.web import letter_optout
from hospitality.integrations.mailbox import FakeMailboxAdapter
from hospitality.integrations.pms import FakePmsAdapter
from hospitality.modules.prearrival import api as prearrival_api
from hospitality.modules.prearrival.models import ArrivalInvite, ArrivalLink, ArrivalOptout
from hospitality.shared.config import get_settings
from hospitality.shared.db import session_scope
from hospitality.shared.ports.mailbox import mailbox_or_none, set_mailbox
from hospitality.shared.ports.pms import pms_or_none, set_pms
from hospitality.shared.tenancy import tenant_context
from hospitality.tools import arrival_optout
from tests.arrival_letters import (  # noqa: F401  (фикстуры для pytest)
    EMAIL,
    MAILBOX,
    Clock,
    booking,
    clock,
    field_key,
    letters,
    letters_hotel,
    recipients,
    report,
)
from tests.conftest import (  # noqa: F401  (реимпорт общих фикстур для pytest)
    FakeRateLimitRedis,
    canonical_database,
    migrated_database_name,
)
from tests.test_guest_static_texts import (
    test_static_guest_text_is_kazakh_russian_english as speaks_three_languages,
)

send = prearrival_api.send_arrival_invites
ONE_CLICK = {"List-Unsubscribe": "One-Click"}
BUTTON = "Не присылать такие письма"


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    redis = FakeRateLimitRedis()  # один на тест: в CI живого Redis нет
    previous = pms_or_none(), mailbox_or_none()  # `create_app` кладёт в порты свои адаптеры
    transport = ASGITransport(app=create_app())
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: redis)
        async with AsyncClient(transport=transport, base_url="https://test") as http:
            yield http
    if previous[0] is not None:
        set_pms(previous[0])
    if previous[1] is not None:
        set_mailbox(previous[1])


@pytest.fixture
def pms(client: AsyncClient) -> FakePmsAdapter:
    adapter = FakePmsAdapter()
    set_pms(adapter)
    return adapter


@pytest.fixture
def mailbox(client: AsyncClient) -> FakeMailboxAdapter:
    adapter = FakeMailboxAdapter()
    set_mailbox(adapter)
    return adapter


@pytest.fixture
async def optout_path(
    pms: FakePmsAdapter, mailbox: FakeMailboxAdapter, letters_hotel: uuid.UUID, clock: Clock
) -> str:
    """Письмо ушло; адрес отписки — из его заголовка."""
    await report(pms, letters_hotel, clock, booking("A1"))
    assert await send() == 1
    (mail,) = letters(mailbox, letters_hotel)
    assert mail.list_unsubscribe is not None
    return urlsplit(mail.list_unsubscribe).path


async def optouts(hotel: uuid.UUID) -> int:
    with tenant_context(hotel):
        async with session_scope() as session:
            return await session.scalar(select(func.count()).select_from(ArrivalOptout)) or 0


@pytest.mark.parametrize(
    "text",
    [letter_optout._ASK, letter_optout._DONE, letter_optout._UNKNOWN, letter_optout._TOO_MANY],
)
def test_page_speaks_kazakh_russian_and_english(text: str) -> None:
    speaks_three_languages(text)


async def test_get_changes_nothing_and_shows_the_button(
    client: AsyncClient, optout_path: str, letters_hotel: uuid.UUID
) -> None:
    page = await client.get(optout_path)

    assert page.status_code == 200
    assert BUTTON in page.text and '<form method="post">' in page.text
    assert "hotel-letters" in page.text  # шапка с отелем
    assert page.headers["referrer-policy"] == "no-referrer"
    assert "noindex" in page.headers["x-robots-tag"]
    assert EMAIL not in page.text
    # Вторая ссылка письма: открытие тоже ничего не меняет — ни отказа, ни попыток, ни сессии.
    link = await client.get(optout_path.removesuffix(prearrival_api.OPTOUT_PATH))
    assert link.status_code == 200 and "set-cookie" not in link.headers
    assert await optouts(letters_hotel) == 0


async def test_one_click_from_the_mail_program_stops_letters(
    client: AsyncClient,
    optout_path: str,
    letters_hotel: uuid.UUID,
    pms: FakePmsAdapter,
    mailbox: FakeMailboxAdapter,
    clock: Clock,
) -> None:
    done = await client.post(optout_path, data=ONE_CLICK)
    again = await client.post(optout_path)

    assert [done.status_code, again.status_code] == [200, 200]
    assert "Готово" in done.text and BUTTON not in done.text
    assert await optouts(letters_hotel) == 1  # повтор второй строки не пишет
    assert "Готово" in (await client.get(optout_path)).text

    clock.forward(hours=1)
    await report(pms, letters_hotel, clock, booking("A1"), booking("B1", EMAIL.upper()))
    assert await send() == 0
    assert recipients(mailbox, letters_hotel) == [EMAIL]
    with tenant_context(letters_hotel):  # ссылка из письма отказом не гасится
        async with session_scope() as session:
            assert await session.scalar(select(ArrivalLink.revoked_at)) is None


async def test_expired_link_still_accepts_the_refusal(
    client: AsyncClient, optout_path: str, letters_hotel: uuid.UUID, clock: Clock
) -> None:
    with tenant_context(letters_hotel):
        async with session_scope() as session:
            await session.execute(update(ArrivalLink).values(revoked_at=clock.now))

    assert (await client.post(optout_path, data=ONE_CLICK)).status_code == 200
    assert await optouts(letters_hotel) == 1


async def test_unknown_link_is_404_without_promises(
    client: AsyncClient, optout_path: str, letters_hotel: uuid.UUID
) -> None:
    unknown = f"/w/hotel-letters/b/{uuid.uuid4().hex}/letters"
    for response in (await client.get(unknown), await client.post(unknown, data=ONE_CLICK)):
        assert response.status_code == 404
        assert "больше не действует" in response.text and "Готово" not in response.text
    assert (await client.get("/w/no-such-hotel/b/x/letters")).status_code == 404

    # Письма по брони не отправляли (или ключ сменили) — отказывать не от чего, «Готово» — неправда.
    with tenant_context(letters_hotel):
        async with session_scope() as session:
            await session.execute(update(ArrivalInvite).values(email_hmac=None))
    assert (await client.post(optout_path)).status_code == 404
    assert await optouts(letters_hotel) == 0


async def test_rate_limits_by_address_and_by_link(
    client: AsyncClient, optout_path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GUEST_BIND_LINK_CONSUME_RATE_LIMIT_ATTEMPTS", "2")
    get_settings.cache_clear()
    try:
        assert [(await client.post(optout_path)).status_code for _ in range(3)] == [200, 200, 429]
        # Верная ссылка бюджет адреса не тратит, неизвестная — тратит.
        assert (await client.get(optout_path)).status_code == 200
        unknown = f"/w/hotel-letters/b/{uuid.uuid4().hex}/letters"
        assert [(await client.get(unknown)).status_code for _ in range(3)] == [404, 404, 429]
        assert (await client.get(optout_path)).status_code == 429
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


async def test_token_stays_out_of_the_log(client: AsyncClient, optout_path: str) -> None:
    token = optout_path.split("/")[-2]
    with capture_logs() as logs:
        await client.post(optout_path, data=ONE_CLICK)
    paths = [entry["path"] for entry in logs if entry["event"] == "http_request"]
    assert paths == ["/w/hotel-letters/b/***/letters"]
    assert token not in str(logs) and EMAIL not in str(logs)


async def test_operator_records_and_removes_the_refusal(
    letters_hotel: uuid.UUID, pms: FakePmsAdapter, mailbox: FakeMailboxAdapter, clock: Clock
) -> None:
    change = arrival_optout.change_optout
    assert await change("add", "hotel-letters", f" {EMAIL.upper()} ") == "Отказ записан."
    assert await change("add", "hotel-letters", EMAIL) == "Отказ уже был записан."
    await report(pms, letters_hotel, clock, booking("A1"))
    assert await send() == 0

    assert await change("remove", "hotel-letters", EMAIL) == "Отказ удалён."
    assert await change("remove", "hotel-letters", EMAIL) == "Отказа с этим адресом нет."
    clock.now += timedelta(minutes=30)
    await report(pms, letters_hotel, clock, booking("A1"))
    assert await send() == 1


@pytest.mark.parametrize(
    ("slug", "address", "reason"),
    [("no-such-hotel", EMAIL, "не найден"), ("hotel-letters", "гость", "не адрес почты")],
)
async def test_operator_sees_plain_words_on_a_mistake(
    letters_hotel: uuid.UUID, slug: str, address: str, reason: str
) -> None:
    with pytest.raises(arrival_optout.ArrivalOptoutError, match=reason):
        await arrival_optout.change_optout("add", slug, address)


async def test_operator_hears_about_a_missing_key(
    letters_hotel: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        patch.setenv("FILE_ENCRYPTION_KEY", "")
        get_settings.cache_clear()
        with pytest.raises(arrival_optout.ArrivalOptoutError, match="ERR-FILES-005"):
            await arrival_optout.change_optout("add", "hotel-letters", EMAIL)
    get_settings.cache_clear()
