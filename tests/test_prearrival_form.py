"""Анкета до заезда: страница и приём `/w/{slug}/b/{token}/form` (spec 0104 §2–§4, #1554).

Страница показывает только то, что включил отель, и никогда — присланное; ответы ложатся
в базу одним шифртекстом, согласие — с версией; поле вне перечня и вне настроек отеля —
отказ; тело анкеты не доходит ни до лога, ни до Sentry. Стирание — `test_prearrival_form_erasure`.
"""

# ruff: noqa: F811

from __future__ import annotations

import json
import secrets
import string
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import date, timedelta
from typing import Any

import pytest
import sentry_sdk
from httpx import ASGITransport, AsyncClient, Response
from sentry_sdk.types import Event
from sqlalchemy import select, text, update

from hospitality.app import create_app
from hospitality.channels.common.consent import CONSENT_VERSION, prearrival_consent_text
from hospitality.channels.web.arrival import form as form_page
from hospitality.channels.web.arrival import texts
from hospitality.integrations.pms import FakePmsAdapter
from hospitality.modules.guests.models import ConsentRecord, GuestSession
from hospitality.modules.prearrival import api as prearrival_api
from hospitality.modules.prearrival.form_models import PreRegistration, PreRegistrationState
from hospitality.modules.prearrival.form_schemas import StoredAnswers
from hospitality.modules.prearrival.models import ArrivalInvite, InviteState
from hospitality.platform.config import mutate_tenant_config
from hospitality.platform.field_encryption import decrypt_field, field_aad
from hospitality.shared.config import Settings, get_settings
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.logging import configure_logging
from hospitality.shared.sentry import init_sentry
from hospitality.shared.tenancy import tenant_context
from tests.conftest import (  # noqa: F401  (реимпорт общих фикстур для pytest)
    TEST_FILE_ENCRYPTION_KEY,
    FakeRateLimitRedis,
    _clean_log_context,
    _frozen_ratelimit_clock,
    canonical_database,
    migrated_database_name,
)
from tests.prearrival_hotel import (  # noqa: F401  (фикстуры для pytest)
    FORM_STAGE,
    add_hotel,
    invites,
    issue,
    pms,
    report,
    today,
)
from tests.test_logging import read_log_records
from tests.test_sentry import CapturingTransport

SLUG = "hotel-prearrival"
BASE = f"/w/{SLUG}/b"

COT = {"en": "Baby cot", "ru": "Детская кроватка", "kk": "Балалар төсегі"}
EARLY = {"en": "Early check-in"}
WITH_DOCUMENT = {**FORM_STAGE, "document_fields": True, "request_options": [COT, EARLY]}


# Маркеры данных документа: ни в базе открытым текстом, ни в логе, ни в Sentry, ни на странице.
# Случайные: Sentry прикладывает к фреймам строки исходника, и литерал совпал бы сам с собой.
def _letters() -> str:
    return "Q" + "".join(secrets.choice(string.ascii_lowercase) for _ in range(12))


DOCUMENT: dict[str, str] = {
    "last_name": _letters(),
    "first_name": _letters(),
    "citizenship": "KZ",
    "birth_date": f"19{secrets.randbelow(80) + 10}-03-14",
    "document_kind": "passport",
    "document_number": f"N{secrets.randbelow(10**8):08}",
}
MARKERS = tuple(
    DOCUMENT[name] for name in ("last_name", "first_name", "birth_date", "document_number")
)


@pytest.fixture(autouse=True)
def _fake_rate_limit() -> Iterator[None]:
    """Свой MonkeyPatch — канон `staff_portal/tests/conftest.py::_fake_rate_limit`."""
    patcher = pytest.MonkeyPatch()
    redis = FakeRateLimitRedis()
    patcher.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: redis)
    yield
    patcher.undo()


@pytest.fixture(autouse=True)
def _encryption_key(canonical_database: None) -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("FILE_ENCRYPTION_KEY", TEST_FILE_ENCRYPTION_KEY)
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    """Первым в тесте: `create_app` кладёт в порт свой адаптер PMS, `pms` — поверх него."""
    async with AsyncClient(
        transport=ASGITransport(app=create_app(), raise_app_exceptions=False),
        base_url="https://test",
    ) as client:
        yield client


@pytest.fixture
async def hotel(canonical_database: None) -> uuid.UUID:
    """Отель с анкетой, блоком документа и двумя галочками."""
    return await add_hotel(SLUG, prearrival=WITH_DOCUMENT)


@pytest.fixture
async def token(client: AsyncClient, pms: FakePmsAdapter, hotel: uuid.UUID) -> str:
    """Ссылка брони A1, заезд завтра."""
    await report(pms, hotel, ("A1", tomorrow()))
    return await issue(hotel, "A1")


def tomorrow() -> date:
    return today() + timedelta(days=1)


async def send(client: AsyncClient, token: str, **answers: Any) -> Response:
    return await client.post(f"{BASE}/{token}/form", json={"arrival_time": "14_18", **answers})


def option_key(page: str, label: str) -> str:
    """Ключ галочки с этой подписью — как его увидит скрипт страницы."""
    before, found, _ = page.partition(f"<span>{label}")
    assert found, label
    return before.rpartition('value="')[2].partition('"')[0]


async def stored(hotel: uuid.UUID) -> PreRegistration | None:
    invite = (await invites(hotel))["A1"]
    with tenant_context(hotel):
        async with session_scope() as session:
            return await session.get(PreRegistration, invite.id)


def opened(hotel: uuid.UUID, row: PreRegistration) -> StoredAnswers:
    assert row.payload_ciphertext is not None
    aad = field_aad(hotel, "pre_registrations", row.invite_id, "payload_ciphertext")
    return StoredAnswers.model_validate_json(decrypt_field(row.payload_ciphertext, aad))


async def consents(hotel: uuid.UUID) -> list[ConsentRecord]:
    with tenant_context(hotel):
        async with session_scope() as session:
            return list(await session.scalars(select(ConsentRecord)))


async def _nothing_written(hotel: uuid.UUID) -> None:
    assert await stored(hotel) is None
    assert await consents(hotel) == []


def _refused(response: Response, status: int, message: str) -> None:
    error = response.json()["error"]
    assert (response.status_code, error["code"], error["message"]) == (
        status,
        "ERR-WEB-008",
        message,
    )


# --- Страница ---


async def test_page_shows_only_what_the_hotel_turned_on(
    client: AsyncClient, pms: FakePmsAdapter, canonical_database: None
) -> None:
    hotel = await add_hotel(SLUG, prearrival=FORM_STAGE)
    await report(pms, hotel, ("A1", tomorrow()))
    page = (await client.get(f"{BASE}/{await issue(hotel, 'A1')}")).text

    assert texts.expected_on(SLUG, tomorrow()) in page and texts.FORM_INVITE in page
    assert 'value="after_22"' in page and 'value="unknown" checked' in page
    # Согласие — тремя языками со ссылкой на политику отеля и версией; кнопка — согласие.
    assert f"/legal/privacy/{SLUG}" in page and CONSENT_VERSION in page
    for language in ("kk", "ru", "en"):
        consent = prearrival_consent_text(language, tenant_slug=SLUG)
        assert consent.partition(": http")[0] in page
    for absent in ('name="requests"', 'id="document"', "document_number", "A1", "<form"):
        assert absent not in page.partition("<script id=")[0]


async def test_page_with_document_block_and_hotel_options(client: AsyncClient, token: str) -> None:
    page = (await client.get(f"{BASE}/{token}")).text

    assert "Балалар төсегі · Детская кроватка · Baby cot" in page
    assert "<span>Early check-in</span>" in page  # перевода нет — одна строка
    for name in ("last_name", "first_name", "citizenship", "birth_date", "document_number"):
        assert f'id="{name}"' in page
    assert texts.FORM_NO_PHOTO in page and 'type="file"' not in page


async def test_opening_the_page_changes_nothing_and_never_shows_answers(
    client: AsyncClient, token: str, hotel: uuid.UUID
) -> None:
    before = (await client.get(f"{BASE}/{token}")).text
    await _nothing_written(hotel)

    sent = await send(client, token, document=DOCUMENT)

    assert (sent.status_code, sent.content) == (204, b"")
    # Страница после отправки — та же, что до неё: чужому читателю письма она не говорит ничего.
    assert (await client.get(f"{BASE}/{token}")).text == before


async def test_without_the_flag_there_is_no_form(
    client: AsyncClient, pms: FakePmsAdapter, canonical_database: None
) -> None:
    hotel = await add_hotel(SLUG)
    await report(pms, hotel, ("A1", tomorrow()))
    token = await issue(hotel, "A1")

    page = (await client.get(f"{BASE}/{token}")).text
    assert texts.CHAT_AFTER_CHECK_IN in page and "<button" not in page
    refused = await send(client, token)
    assert (refused.status_code, refused.json()["error"]["code"]) == (404, "ERR-PREARRIVAL-010")
    await _nothing_written(hotel)


# --- Приём ---


async def test_answers_are_one_ciphertext_and_consent_has_its_version(
    client: AsyncClient, token: str, hotel: uuid.UUID
) -> None:
    key = option_key((await client.get(f"{BASE}/{token}")).text, "Балалар төсегі")

    assert (await send(client, token, requests=[key], document=DOCUMENT)).status_code == 204

    row = await stored(hotel)
    assert row is not None
    assert (row.state, row.submissions) == (PreRegistrationState.SUBMITTED, 1)
    assert row.consent_version == CONSENT_VERSION
    answers = opened(hotel, row)
    assert answers.arrival_time is prearrival_api.ArrivalTime.FROM_14_TO_18
    assert [option.as_json() for option in answers.requests] == [COT]
    assert answers.document is not None
    assert answers.document.model_dump(mode="json") == DOCUMENT
    # В базе открытым текстом нет ничего из ответов — ни в одной колонке строки.
    with tenant_context(hotel):
        async with session_scope() as session:
            raw = await session.scalar(
                text("SELECT string_agg(p::text, ' ') FROM pre_registrations p")
            )
    assert raw and str(row.invite_id) in raw
    for marker in (*MARKERS, "14_18", "cot"):
        assert marker not in raw and marker.encode().hex() not in raw
    [consent] = await consents(hotel)
    assert (consent.channel, consent.consent_version) == ("prearrival", CONSENT_VERSION)
    assert (consent.room_number, consent.check_in_at, consent.check_out_at) == (None, None, None)


async def test_second_sending_replaces_the_first(
    client: AsyncClient, token: str, hotel: uuid.UUID
) -> None:
    await send(client, token, document=DOCUMENT)
    first = await stored(hotel)
    await send(client, token, arrival_time="after_22")
    second = await stored(hotel)

    assert first is not None and second is not None
    answers = opened(hotel, second)
    assert answers.arrival_time is prearrival_api.ArrivalTime.AFTER_22
    assert answers.document is None  # прежних данных документа не осталось
    assert (first.submissions, second.submissions) == (1, 2)
    assert first.content_sha256 != second.content_sha256
    assert len(await consents(hotel)) == 2


async def test_hash_is_salted(client: AsyncClient, token: str, hotel: uuid.UUID) -> None:
    """Ответов всего пять на галочки — без соли хэш в квитанции подбирался бы перебором."""
    hashes = set()
    for _ in range(2):
        await send(client, token)
        row = await stored(hotel)
        assert row is not None
        hashes.add(row.content_sha256)
    assert len(hashes) == 2


async def test_spelling_is_normalized(client: AsyncClient, token: str, hotel: uuid.UUID) -> None:
    document = {
        **DOCUMENT,
        "last_name": " O’Brien-Müller ",
        "first_name": "Nguyễn",
        "document_number": "n 9182-7364",
    }
    assert (await send(client, token, document=document)).status_code == 204
    row = await stored(hotel)
    assert row is not None
    answers = opened(hotel, row).document
    assert answers is not None
    assert (answers.last_name, answers.document_number) == ("O'Brien-Müller", "N91827364")


@pytest.mark.parametrize(
    "answers",
    [
        {"arrival_time": "midnight"},
        {"comment": "аллергия"},  # поля вне перечня нет: свободный текст не принимается
        {"room_number": "305"},
        {"document": {"last_name": DOCUMENT["last_name"]}},  # половина документа
        {"document": {**DOCUMENT, "photo": "data:"}},
        {"document": {**DOCUMENT, "last_name": "Иванова"}},
        {"document": {**DOCUMENT, "first_name": "R2D2"}},
        {"document": {**DOCUMENT, "citizenship": "XX"}},
        {"document": {**DOCUMENT, "birth_date": "2999-01-01"}},
        {"document": {**DOCUMENT, "birth_date": "1850-01-01"}},
        {"document": {**DOCUMENT, "document_kind": "driving_licence"}},
        {"document": {**DOCUMENT, "document_number": "4111111111111111"}},  # номер карты (NG-3)
        {"requests": ["x"] * 9},
    ],
    ids=lambda answers: next(iter(answers)),
)
async def test_answer_outside_the_list_is_refused(
    client: AsyncClient, token: str, hotel: uuid.UUID, answers: dict[str, Any]
) -> None:
    refused = await send(client, token, **answers)

    assert (refused.status_code, refused.json()["error"]["code"]) == (422, "ERR-PLATFORM-002")
    assert not any(marker in refused.text for marker in MARKERS)
    await _nothing_written(hotel)


async def test_answer_the_hotel_did_not_turn_on_is_refused(
    client: AsyncClient, token: str, hotel: uuid.UUID
) -> None:
    """Страница открыта, а отель выключил блок документа и убрал галочку."""
    key = option_key((await client.get(f"{BASE}/{token}")).text, "Балалар төсегі")
    async with platform_session_scope() as session:
        await mutate_tenant_config(
            session,
            hotel,
            lambda config: config.model_copy(
                update={
                    "prearrival": config.prearrival.model_copy(
                        update={"document_fields": False, "request_options": ()}
                    )
                }
            ),
        )

    _refused(await send(client, token, requests=[key]), 409, texts.FORM_CHANGED)
    _refused(await send(client, token, document=DOCUMENT), 409, texts.FORM_CHANGED)
    await _nothing_written(hotel)
    assert (await send(client, token)).status_code == 204


async def test_reordered_options_keep_their_meaning(
    client: AsyncClient, token: str, hotel: uuid.UUID
) -> None:
    key = option_key((await client.get(f"{BASE}/{token}")).text, "Early check-in")
    async with platform_session_scope() as session:
        await mutate_tenant_config(
            session,
            hotel,
            lambda config: config.model_copy(
                update={
                    "prearrival": config.prearrival.model_copy(
                        update={"request_options": config.prearrival.request_options[::-1]}
                    )
                }
            ),
        )

    await send(client, token, requests=[key])

    row = await stored(hotel)
    assert row is not None
    assert [option.en for option in opened(hotel, row).requests] == ["Early check-in"]


async def test_on_arrival_day_page_asks_the_room_and_form_is_over(
    client: AsyncClient, pms: FakePmsAdapter, hotel: uuid.UUID
) -> None:
    await report(pms, hotel, ("A1", today()))
    token = await issue(hotel, "A1")

    page = (await client.get(f"{BASE}/{token}")).text
    assert texts.WELCOME in page and texts.FORM_INVITE not in page
    _refused(await send(client, token, document=DOCUMENT), 409, texts.FORM_DAY_HAS_COME)
    await _nothing_written(hotel)


async def test_booking_gone_while_the_guest_was_sending(
    client: AsyncClient, token: str, hotel: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Сверка погасила приглашение между проверкой и записью: данных в базе не остаётся."""

    async def booking_gone(**_: Any) -> None:
        async with session_scope() as session:
            await session.execute(update(ArrivalInvite).values(state=InviteState.EXPIRED))

    monkeypatch.setattr(
        "hospitality.modules.prearrival.forms.guests_api.record_consent_evidence", booking_gone
    )
    _refused(await send(client, token, document=DOCUMENT), 403, texts.EXPIRED)
    assert await stored(hotel) is None


async def test_unknown_foreign_and_revoked_links_accept_nothing(
    client: AsyncClient, token: str, hotel: uuid.UUID, pms: FakePmsAdapter
) -> None:
    other = await add_hotel("hotel-other", prearrival=WITH_DOCUMENT)

    _refused(await send(client, uuid.uuid4().hex, document=DOCUMENT), 403, texts.EXPIRED)
    foreign = await client.post(f"/w/hotel-other/b/{token}/form", json={"arrival_time": "14_18"})
    _refused(foreign, 403, texts.EXPIRED)
    for _ in range(2):  # брони нет в двух отчётах подряд — ссылка погасла
        await report(pms, hotel, ("B1", tomorrow()))
    _refused(await send(client, token, document=DOCUMENT), 403, texts.EXPIRED)
    await _nothing_written(hotel)
    # RLS: анкету одного отеля другой не видит.
    await report(pms, hotel, ("A1", tomorrow()))
    await send(client, await issue(hotel, "A1"))
    for tenant, seen in ((hotel, 1), (other, 0)):
        with tenant_context(tenant):
            async with session_scope() as session:
                assert len(list(await session.scalars(select(PreRegistration)))) == seen


async def test_sending_is_under_both_limits(
    client: AsyncClient, token: str, hotel: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GUEST_ARRIVAL_LINK_RATE_LIMIT_ATTEMPTS", "2")
    monkeypatch.setenv("GUEST_BIND_LINK_CONSUME_RATE_LIMIT_ATTEMPTS", "1")
    get_settings.cache_clear()

    statuses = [(await send(client, token)).status_code for _ in range(3)]
    assert statuses == [204, 204, 429]  # по ссылке; принятая анкета бюджет адреса не тратит
    assert (await send(client, uuid.uuid4().hex)).status_code == 403
    walled = await send(client, uuid.uuid4().hex)
    assert (walled.status_code, walled.json()["error"]["code"]) == (429, "ERR-WEB-005")


async def test_without_encryption_key_nothing_is_written(
    client: AsyncClient, token: str, hotel: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FILE_ENCRYPTION_KEY", "")
    get_settings.cache_clear()

    refused = await send(client, token, document=DOCUMENT)

    assert (refused.status_code, refused.json()["error"]["code"]) == (503, "ERR-FILES-005")
    await _nothing_written(hotel)


async def test_cross_site_form_sends_nothing(
    client: AsyncClient, token: str, hotel: uuid.UUID
) -> None:
    """Форма с чужого сайта JSON без preflight не отправит (#160)."""
    response = await client.post(f"{BASE}/{token}/form", data={"arrival_time": "14_18"})
    assert response.status_code == 422
    await _nothing_written(hotel)


async def test_form_gives_no_session(client: AsyncClient, token: str, hotel: uuid.UUID) -> None:
    sent = await send(client, token)
    assert "set-cookie" not in sent.headers
    with tenant_context(hotel):
        async with session_scope() as session:
            assert list(await session.scalars(select(GuestSession))) == []


# --- Тело анкеты не доходит до лога и Sentry (§6) ---


@pytest.fixture
def sentry_events() -> Iterator[list[Event]]:
    transport = CapturingTransport()
    init_sentry(
        Settings(sentry_dsn="https://public@sentry.invalid/1", sentry_environment="test"),
        transport=transport,
    )
    yield transport.events
    sentry_sdk.get_client().flush()
    sentry_sdk.get_global_scope().set_client(None)


async def test_answers_reach_neither_the_log_nor_sentry(
    client: AsyncClient,
    token: str,
    hotel: uuid.UUID,
    sentry_events: list[Event],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Принятая, отвергнутая и упавшая на записи анкета: ни маркеров, ни токена."""
    configure_logging()
    capsys.readouterr()
    assert (await send(client, token, document=DOCUMENT)).status_code == 204
    broken = {**DOCUMENT, "citizenship": "XX", "document_kind": DOCUMENT["last_name"]}
    assert (await send(client, token, document=broken)).status_code == 422

    async def db_down(*_: Any, **__: Any) -> None:
        raise RuntimeError("database is gone")

    monkeypatch.setattr(
        "hospitality.modules.prearrival.forms.guests_api.record_consent_evidence", db_down
    )
    assert (await send(client, token, document=DOCUMENT)).status_code == 500

    sentry_sdk.get_client().flush()
    assert sentry_events, "упавшая анкета обязана дойти до Sentry — иначе проверять нечего"
    records = read_log_records(capsys)
    assert {"pre_registration_submitted", "request_validation_failed", "unhandled_error"} <= {
        record["event"] for record in records
    }
    leaks = json.dumps(sentry_events, default=str) + json.dumps(records)
    for secret in (*MARKERS, token):
        assert secret not in leaks


def test_page_controls_follow_the_answer_schema() -> None:
    """Поля перечня, подписи и элементы страницы и схема ответа — одно множество."""
    schema = prearrival_api.PrearrivalAnswers.model_json_schema()
    document = schema["$defs"]["GuestDocument"]["properties"]
    assert {field.value for field in prearrival_api.PrearrivalField} == (
        set(schema["properties"]) - {"document"} | set(document)
    )
    assert set(form_page._LABELS) == set(prearrival_api.PrearrivalField)
    assert set(form_page._CONTROLS) == set(prearrival_api.DOCUMENT_FIELDS)
    assert set(form_page._ARRIVAL_TIMES) == set(prearrival_api.ArrivalTime)
    assert set(form_page._DOCUMENT_KINDS) == set(prearrival_api.DocumentKind)
