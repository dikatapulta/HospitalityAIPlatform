"""Жалоба без кода заселения — `/c/{отель}/{место}` (spec 0119 §6, §11 PR 4; ADR-039, #1940).

Дверь анонимная, поэтому проверяется прежде всего то, чего она НЕ делает: не зовёт модель, не
говорит, живёт ли кто в номере, не обещает «передана», пока людей не позвали. Дело читаем
глазами менеджера — тем же `api.py`, что кабинет.
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import select, text
from structlog.testing import capture_logs

from hospitality.app import create_app
from hospitality.channels.common.consent import CONSENT_VERSION
from hospitality.channels.web.complaint import form as complaint_form
from hospitality.channels.web.complaint import page, texts
from hospitality.channels.web.tests.conftest import (
    HOTEL_SLUG,
    RECEPTION_PHONE,
    ROOM,
    WebHotel,
)
from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import TenantConfig, load_tenant_config, store_tenant_config
from hospitality.platform.files import UploadedFile
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context
from tests.conftest import (
    FakeRateLimitRedis,
    fake_file_storage,  # noqa: F401  (фикстура для pytest)
)
from tests.test_file_content import make_png

EMPTY_ROOM = "102"
SERVICE = "guest-relations"
LIFT = {"key": "lift", "names": {"ru": "Лифт", "kk": "Лифт", "en": "Lift"}}
SPA = {"key": "spa", "names": {"ru": "Бассейн", "en": "Pool"}}
LIFT_FORM = f"/c/{HOTEL_SLUG}/lift"
ROOM_FORM = f"/c/{HOTEL_SLUG}/{ROOM}"
PNG = make_png()


async def _configure(tenant_id: uuid.UUID, **complaints: Any) -> None:
    async with platform_session_scope() as session:
        config = await load_tenant_config(session, tenant_id)
        data = config.model_dump()
        data["complaints"] = {
            "enabled": True,
            "form_enabled": True,
            "service_key": SERVICE,
            "places": [LIFT, SPA],
            **complaints,
        }
        data["hotel_rooms"] = [{"number": ROOM}, {"number": EMPTY_ROOM}]
        await store_tenant_config(session, tenant_id, TenantConfig.model_validate(data))


@pytest.fixture
async def hotel(web_hotel: WebHotel) -> WebHotel:
    with tenant_context(web_hotel.tenant_id):
        await requests_api.create_category(
            requests_api.RequestCategoryCreate(key=SERVICE, name="Работа с гостями")
        )
    await _configure(web_hotel.tenant_id)
    return web_hotel


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> FakeRateLimitRedis:
    fake = FakeRateLimitRedis()
    monkeypatch.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: fake)
    return fake


@pytest.fixture
async def client(hotel: WebHotel, redis: FakeRateLimitRedis) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="https://test") as opened:
        yield opened


@pytest.fixture
def photos_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENABLE_GUEST_REQUEST_PHOTOS", "true")
    get_settings.cache_clear()


async def _send(
    client: AsyncClient,
    path: str = LIFT_FORM,
    *,
    device: str | None = None,
    photos: list[bytes] | None = None,
    **fields: str,
) -> Response:
    data = {
        "client_key": str(uuid.uuid4()),
        "language": "ru",
        "text": "в лифте грязно",
        "where": "lift",
        "contact": "",
        "website": "",
        **fields,
    }
    parts: list[tuple[str, Any]] = [(name, (None, value)) for name, value in data.items()]
    parts += [("photo", ("shot.png", photo, "image/png")) for photo in photos or []]
    headers = {page.DEVICE_HEADER: device or str(uuid.uuid4())}
    return await client.post(path, files=parts, headers=headers)


async def _cases(hotel: WebHotel) -> list[feedback_api.ComplaintRead]:
    actor = requests_api.ActingUser(user_id=uuid.uuid4(), display_name="Менеджер")
    by = feedback_api.ComplaintStaff(actor=actor, is_manager=True)
    with tenant_context(hotel.tenant_id):
        found = await feedback_api.list_complaints(by=by, is_open=True, limit=50)
    return sorted(found, key=lambda case: case.number)


async def _cards(hotel: WebHotel) -> list[requests_api.ServiceRequestRead]:
    with tenant_context(hotel.tenant_id):
        page_ = await requests_api.list_requests(limit=100, offset=0)
    return [r for r in page_.items if r.origin is requests_api.ServiceRequestOrigin.COMPLAINT]


async def _files(hotel: WebHotel) -> set[uuid.UUID]:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            return set(await session.scalars(select(UploadedFile.id)))


def _code(response: Response) -> str:
    return str(response.json()["error"]["code"])


async def test_complaint_reaches_the_service_without_the_model(
    client: AsyncClient, hotel: WebHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("the form must not call the model")

    monkeypatch.setattr("hospitality.ai.gateway.service.complete", forbidden)
    with capture_logs() as logs:
        response = await _send(
            client, text="  LEAKMARKER в лифте грязно ", contact=" LEAKCONTACT +7 700 111 22 33 "
        )

    assert (response.status_code, response.json()) == (200, {"number": 1, "emergency": None})
    [case] = await _cases(hotel)
    assert (case.source, case.text) == (
        feedback_api.ComplaintSource.QR_FORM,
        "LEAKMARKER в лифте грязно",
    )
    assert case.contact == "LEAKCONTACT +7 700 111 22 33"
    assert (case.place_key, case.room_number, case.room_confirmed) == ("lift", None, False)
    assert (case.stay_id, case.conversation_id, case.language) == (None, None, "ru")
    [card] = await _cards(hotel)
    assert (card.summary, card.is_urgent) == ("Жалоба №1 — откройте дело", False)
    assert "LEAK" not in str(logs)
    assert "set-cookie" not in response.headers


async def test_answer_does_not_tell_whether_anyone_lives_in_the_room(
    client: AsyncClient, hotel: WebHotel
) -> None:
    """В 101 живёт гость, 102 пустой: страницы и ответы отличаются только самим номером."""
    pages = [await client.get(f"/c/{HOTEL_SLUG}/{room}") for room in (ROOM, EMPTY_ROOM)]
    assert [response.status_code for response in pages] == [200, 200]
    lived_page, empty_page = (response.text for response in pages)
    for label in texts.ROOM.values():
        shown = label.replace("{room}", ROOM)
        assert shown in lived_page
        lived_page = lived_page.replace(shown, label.replace("{room}", EMPTY_ROOM))
    assert lived_page == empty_page
    assert "Wang Li" not in pages[0].text

    lived = await _send(client, ROOM_FORM, where=page.WHERE_ROOM)
    empty = await _send(client, f"/c/{HOTEL_SLUG}/{EMPTY_ROOM}", where=page.WHERE_ROOM)
    assert (lived.json(), empty.json()) == (
        {"number": 1, "emergency": None},
        {"number": 2, "emergency": None},
    )
    first, second = await _cases(hotel)
    assert (first.room_number, first.room_confirmed, first.stay_id) == (ROOM, False, None)
    assert (second.room_number, second.stay_id) == (EMPTY_ROOM, None)


@pytest.mark.parametrize("place", ["999", "cinema", "LIFT"])
async def test_unknown_place_is_404(client: AsyncClient, hotel: WebHotel, place: str) -> None:
    shown = await client.get(f"/c/{HOTEL_SLUG}/{place}")
    sent = await _send(client, f"/c/{HOTEL_SLUG}/{place}")

    assert shown.status_code == 404
    assert "Форма жалоб здесь не работает" in shown.text and RECEPTION_PHONE in shown.text
    assert (sent.status_code, _code(sent)) == (404, feedback_api.ERR_COMPLAINT_DISABLED)
    assert await _cases(hotel) == []


@pytest.mark.parametrize("switch", [{"enabled": False}, {"form_enabled": False}])
async def test_switched_off_form_is_404(
    client: AsyncClient, hotel: WebHotel, switch: dict[str, bool]
) -> None:
    await _configure(hotel.tenant_id, **switch)

    assert (await client.get(LIFT_FORM)).status_code == 404
    refused = await _send(client)
    assert (refused.status_code, _code(refused)) == (404, feedback_api.ERR_COMPLAINT_DISABLED)
    assert await _cases(hotel) == []


async def test_unknown_hotel_is_404(client: AsyncClient) -> None:
    assert _code(await client.get("/c/nobody/lift")) == "ERR-WEB-001"
    assert _code(await _send(client, "/c/nobody/lift")) == "ERR-WEB-001"


async def test_device_limit_is_three_an_hour(client: AsyncClient, hotel: WebHotel) -> None:
    device = str(uuid.uuid4())
    statuses = [(await _send(client, device=device)).status_code for _ in range(4)]

    assert statuses == [200, 200, 200, 429]
    assert (await _send(client)).status_code == 200  # чужому телефону этот предел не мешает
    assert len(await _cases(hotel)) == 4


@pytest.mark.parametrize(
    "scope", [complaint_form.DEVICE_LIMIT, complaint_form.ADDRESS_LIMIT, complaint_form.HOTEL_LIMIT]
)
async def test_limits_are_checked_before_the_body(
    client: AsyncClient, hotel: WebHotel, redis: FakeRateLimitRedis,
    monkeypatch: pytest.MonkeyPatch, scope: tuple[str, int, int]
) -> None:  # fmt: skip
    """Каждая из трёх ступеней: предел исчерпан — тело не читается, счёт — с отелем в ключе."""
    name, limit, _ = scope
    device = str(uuid.uuid4())
    assert (await _send(client, device=device)).status_code == 200
    [key] = [key for key in redis.counters if f":{name}:" in key]
    assert str(hotel.tenant_id) in key
    redis.counters[key] = limit

    async def unread(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("the body must stay unread")

    monkeypatch.setattr(complaint_form, "read_upload_form", unread)
    refused = await _send(client, device=device)

    assert (refused.status_code, _code(refused)) == (429, feedback_api.ERR_COMPLAINT_RATE_LIMITED)
    assert len(await _cases(hotel)) == 1


def test_limits_are_the_ones_of_the_spec() -> None:
    assert complaint_form.DEVICE_LIMIT[1:] == (3, 3600)
    assert complaint_form.ADDRESS_LIMIT[1:] == (20, 3600)
    assert complaint_form.HOTEL_LIMIT[1:] == (100, 86400)


async def test_page_key_is_required(client: AsyncClient, hotel: WebHotel) -> None:
    """Заголовок — щит от формы с чужого сайта: без него тело не читается."""
    refused = await client.post(LIFT_FORM, files={"text": (None, "spam")})

    assert (refused.status_code, _code(refused)) == (422, feedback_api.ERR_COMPLAINT_FORM_INVALID)
    assert await _cases(hotel) == []


@pytest.mark.parametrize(
    "fields",
    [
        {"text": "   "},
        {"text": "x" * 4001},
        {"contact": "x" * 201},
        {"language": "de"},
        {"client_key": "not-a-key"},
        {"stay_id": str(uuid.uuid4())},
    ],
)
async def test_out_of_rules_is_422_without_the_guest_words(
    client: AsyncClient, hotel: WebHotel, fields: dict[str, Any]
) -> None:
    refused = await _send(client, **{"contact": "LEAKMARKER", **fields})

    assert (refused.status_code, _code(refused)) == (422, feedback_api.ERR_COMPLAINT_FORM_INVALID)
    assert "LEAKMARKER" not in refused.text
    assert await _cases(hotel) == []


async def test_trap_field_is_refused_and_never_promises(
    client: AsyncClient, hotel: WebHotel
) -> None:
    """Поле мог заполнить и браузер гостя: ответ «принято» без дела был бы неправдой."""
    refused = await _send(client, website="https://spam.example")

    assert (refused.status_code, _code(refused)) == (422, feedback_api.ERR_COMPLAINT_FORM_INVALID)
    assert await _cases(hotel) == []


async def test_emergency_words_ring_and_tell_where_to_call(
    client: AsyncClient, hotel: WebHotel
) -> None:
    response = await _send(client, text="в номере пожар, помогите")

    assert response.json()["number"] == 1
    assert "Позвоните на ресепшен прямо сейчас" in response.json()["emergency"]
    assert RECEPTION_PHONE in response.json()["emergency"]
    [case] = await _cases(hotel)
    assert case.severity is feedback_api.ComplaintSeverity.SERIOUS
    [card] = await _cards(hotel)
    assert card.is_urgent


async def test_sixth_urgent_card_in_an_hour_does_not_ring(
    client: AsyncClient, hotel: WebHotel
) -> None:
    """Предел — на звонок, а не на тяжесть: дело остаётся серьёзным и видно в списке."""
    for _ in range(6):
        assert (await _send(client, text="у меня украли кошелёк")).status_code == 200

    assert sum(card.is_urgent for card in await _cards(hotel)) == 5
    assert {case.severity for case in await _cases(hotel)} == {
        feedback_api.ComplaintSeverity.SERIOUS
    }
    # Чат этим пределом не связан: там гость с проверенной комнатой.
    with tenant_context(hotel.tenant_id):
        await feedback_api.open_complaint(
            feedback_api.ComplaintCreate(
                source=feedback_api.ComplaintSource.GUEST_CHAT, client_key="m", text="украли сумку"
            )
        )
    assert sum(card.is_urgent for card in await _cards(hotel)) == 6


async def test_repeat_after_a_failure_does_not_promise_until_staff_are_called(
    client: AsyncClient, hotel: WebHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`repeat-without-card` (ревью PR #1936) на пути формы: дело записалось, карточка нет —
    503 и на первой отправке, и на повторе; завелась — номер того же дела."""
    original = requests_api.open_complaint_card

    async def broken(*args: Any, **kwargs: Any) -> requests_api.ServiceRequestRead:
        raise RuntimeError("database is away")

    monkeypatch.setattr(requests_api, "open_complaint_card", broken)
    key = str(uuid.uuid4())
    for _ in range(2):
        failed = await _send(client, client_key=key)
        assert (failed.status_code, _code(failed)) == (503, feedback_api.ERR_COMPLAINT_CARD_FAILED)
        assert "number" not in failed.json()

    monkeypatch.setattr(requests_api, "open_complaint_card", original)
    repeated = await _send(client, client_key=key)

    assert (repeated.status_code, repeated.json()["number"]) == (200, 1)
    assert len(await _cases(hotel)) == len(await _cards(hotel)) == 1


async def test_photos_lie_with_the_case_and_repeat_leaves_no_copies(
    client: AsyncClient, hotel: WebHotel, photos_on: None, fake_file_storage: Any
) -> None:
    key = str(uuid.uuid4())
    sent = await _send(client, client_key=key, photos=[PNG, PNG])
    again = await _send(client, client_key=key, photos=[PNG, PNG])

    assert sent.json() == again.json() == {"number": 1, "emergency": None}
    [case] = await _cases(hotel)
    assert len(case.photo_file_ids) == 2
    assert await _files(hotel) == set(case.photo_file_ids)


async def test_leftover_copy_does_not_turn_an_accepted_complaint_into_a_failure(
    client: AsyncClient, hotel: WebHotel, photos_on: None, fake_file_storage: Any,
    monkeypatch: pytest.MonkeyPatch
) -> None:  # fmt: skip
    async def broken(*args: Any, **kwargs: Any) -> None:
        raise OSError("storage is away")

    key = str(uuid.uuid4())
    await _send(client, client_key=key, photos=[PNG])
    monkeypatch.setattr(fake_file_storage, "delete", broken)
    again = await _send(client, client_key=key, photos=[PNG])

    assert (again.status_code, again.json()["number"]) == (200, 1)


async def test_no_free_slot_promises_nothing_and_keeps_no_photos(
    client: AsyncClient, hotel: WebHotel, photos_on: None, fake_file_storage: Any,
    monkeypatch: pytest.MonkeyPatch
) -> None:  # fmt: skip
    """Запись дел — под местами (#1946): занято — 503, ни дела, ни файлов, а повтор проходит."""
    original = feedback_api.open_complaint

    async def busy(*args: Any, **kwargs: Any) -> None:
        raise AppError(code=feedback_api.ERR_FEEDBACK_BUSY, message="busy", status_code=503)

    key = str(uuid.uuid4())
    monkeypatch.setattr(feedback_api, "open_complaint", busy)
    refused = await _send(client, client_key=key, photos=[PNG])
    assert (refused.status_code, _code(refused)) == (503, feedback_api.ERR_FEEDBACK_BUSY)
    assert await _cases(hotel) == [] and await _files(hotel) == set()

    monkeypatch.setattr(feedback_api, "open_complaint", original)
    assert (await _send(client, client_key=key, photos=[PNG])).json()["number"] == 1


async def test_photo_survives_a_card_failure(
    client: AsyncClient, hotel: WebHotel, photos_on: None, fake_file_storage: Any,
    monkeypatch: pytest.MonkeyPatch
) -> None:  # fmt: skip
    async def broken(*args: Any, **kwargs: Any) -> requests_api.ServiceRequestRead:
        raise RuntimeError("database is away")

    monkeypatch.setattr(requests_api, "open_complaint_card", broken)
    assert (await _send(client, photos=[PNG])).status_code == 503

    [case] = await _cases(hotel)
    assert await _files(hotel) == set(case.photo_file_ids) != set()


@pytest.mark.parametrize(
    ("photos", "status", "code"),
    [
        ([PNG, b"not a photo"], 415, "ERR-FILES-002"),
        ([PNG] * 4, 422, feedback_api.ERR_COMPLAINT_FORM_INVALID),
    ],
)
async def test_bad_photos_leave_neither_case_nor_files(
    client: AsyncClient, hotel: WebHotel, photos_on: None, fake_file_storage: Any,
    photos: list[bytes], status: int, code: str
) -> None:  # fmt: skip
    refused = await _send(client, photos=photos)

    assert (refused.status_code, _code(refused)) == (status, code)
    assert await _cases(hotel) == []
    assert await _files(hotel) == set()


async def test_photos_follow_the_contour_switch(client: AsyncClient, hotel: WebHotel) -> None:
    assert 'id="add-photo"' not in (await client.get(LIFT_FORM)).text
    assert (await _send(client, photos=[PNG])).status_code == 422
    assert await _cases(hotel) == []


async def test_card_number_is_masked_in_words_and_contact(
    client: AsyncClient, hotel: WebHotel
) -> None:
    """NG-3: номер карты не ложится в базу, где бы гость его ни написал."""
    card = "4111 1111 1111 1111"
    await _send(client, text=f"списали дважды с {card}", contact=f"карта {card}")

    [case] = await _cases(hotel)
    assert "1111 1111" not in f"{case.text} {case.contact}"
    assert (case.text or "").startswith("списали дважды с ") and case.contact


async def test_consent_is_kept_as_evidence(client: AsyncClient, hotel: WebHotel) -> None:
    await _send(client)

    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            rows = await session.execute(
                text("SELECT consent_version, room_number FROM consent_records WHERE channel = :c"),
                {"c": complaint_form.CONSENT_CHANNEL},
            )
            assert rows.all() == [(CONSENT_VERSION, None)]


@pytest.mark.parametrize(
    ("where", "expected"),
    [("spa", "spa"), (page.WHERE_OTHER, None), ("closed-place", "lift"), ("", "lift")],
)
async def test_where_is_the_answer_of_the_guest(
    client: AsyncClient, hotel: WebHotel, where: str, expected: str | None
) -> None:
    """Места уже нет в настройке — место самого QR: устаревшая страница жалобу не теряет."""
    assert (await _send(client, where=where)).status_code == 200
    [case] = await _cases(hotel)
    assert case.place_key == expected


@pytest.mark.parametrize(
    ("words", "page_language", "expected"),
    [
        ("в лифте грязно", "ru", "ru"),
        ("ок", "ru", "ru"),
        ("лифт өте лас", "ru", "kk"),
        ("The lift is dirty and smells", "ru", None),
        ("в лифте грязно", "en", "en"),
    ],
)
def test_language_of_the_words(words: str, page_language: str, expected: str | None) -> None:
    """Русский не переводится: на русской странице пишут и по-казахски, и по-английски."""
    assert complaint_form.text_language(words, page_language) == expected


@pytest.mark.parametrize(
    ("header", "language"),
    [("kk-KZ,ru;q=0.8", "kk"), ("de-DE,ru;q=0.5", "ru"), ("zh-CN", "en"), (None, "en")],
)
async def test_page_speaks_the_phone_language(
    client: AsyncClient, header: str | None, language: str
) -> None:
    shown = await client.get(LIFT_FORM, headers={"accept-language": header or ""})

    assert shown.status_code == 200
    assert f'<html lang="{language}">' in shown.text
    assert shown.headers["cache-control"] == "no-store"
    for text_ in (texts.WHERE, texts.EMPTY, texts.SEND):
        assert all(line in shown.text for line in text_.values())
    assert '<option value="lift" selected data-kk="Лифт"' in shown.text
    assert "Pool" in shown.text and "__" not in shown.text.split("<script>")[0]


async def test_page_without_a_phone_has_no_empty_place(
    client: AsyncClient, hotel: WebHotel
) -> None:
    async with platform_session_scope() as session:
        config = await load_tenant_config(session, hotel.tenant_id)
        await store_tenant_config(
            session, hotel.tenant_id, config.model_copy(update={"reception_phone": None})
        )

    shown = (await client.get(LIFT_FORM)).text
    closed = (await client.get(f"/c/{HOTEL_SLUG}/cinema")).text

    assert texts.START_NO_PHONE["ru"] in shown and texts.FAILED_NO_PHONE["ru"] in shown
    assert "{phone}" not in shown + closed
    assert "Скажите на ресепшене." in closed


async def test_code_screen_links_to_the_form(client: AsyncClient, hotel: WebHotel) -> None:
    """Кода у гостя может не быть: ссылка — только где форма открыта и комната есть в списке."""
    link = f'href="{ROOM_FORM}"'
    assert link in (await client.get(f"/g/{HOTEL_SLUG}/{ROOM}")).text
    assert "/c/" not in (await client.get(f"/g/{HOTEL_SLUG}/999")).text

    await _configure(hotel.tenant_id, form_enabled=False)
    assert "/c/" not in (await client.get(f"/g/{HOTEL_SLUG}/{ROOM}")).text


async def test_hotel_words_are_escaped(client: AsyncClient, hotel: WebHotel) -> None:
    evil = {"key": "lift", "names": {"en": '"><script>alert(1)</script>'}}
    await _configure(hotel.tenant_id, places=[evil])

    assert "<script>alert(1)" not in (await client.get(LIFT_FORM)).text
