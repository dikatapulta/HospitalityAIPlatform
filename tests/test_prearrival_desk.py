"""Анкеты до заезда у ресепшена (spec 0104 §5, §8 «Перенос», #1555).

Блок «Заселения» — отправленные анкеты на сегодня и завтра по времени приезда, без данных
документа; показ данных — со строкой журнала; без подтверждения ничего не стирается, а
отправленная заново анкета требует нового показа; видит всё это только служба ресепшена.
Тест на верхнем уровне: Fake PMS живёт в `integrations/`, как у `test_arrival_slips.py`.
"""

# ruff: noqa: F811

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select

from hospitality.integrations.pms import FakePmsAdapter
from hospitality.modules.prearrival import api as prearrival_api
from hospitality.modules.prearrival.form_models import (
    PreRegistration,
    PreRegistrationOutcome,
    PreRegistrationReceipt,
    PreRegistrationState,
)
from hospitality.modules.prearrival.models import ArrivalInvite, InviteState
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.field_encryption import decrypt_field, field_aad
from hospitality.platform.models import StaffAction, StaffActionLog, StaffRole
from hospitality.platform.staff_confirm import ConfirmationProof, ProofStatus, verify_proof
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.ports.pms import pms_or_none, set_pms
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import prearrival_forms
from hospitality.staff_portal.tests.conftest import (  # noqa: F401  (фикстуры для pytest)
    HOTEL_SLUG,
    PortalHotel,
    client,
    portal_hotel,
    second_client,
    submit_login,
)
from tests.conftest import (  # noqa: F401  (реимпорт общих фикстур для pytest)
    TEST_FILE_ENCRYPTION_KEY,
    FakeRateLimitRedis,
    _clean_log_context,
    _frozen_ratelimit_clock,
    canonical_database,
    migrated_database_name,
)
from tests.prearrival_hotel import FORM_STAGE, add_hotel, invites, issue, report, today
from tests.test_staff_auth import PASSWORD, RECEPTION, create_staff_user, unique_login

CHECKIN = f"/staff/{HOTEL_SLUG}/checkin"
API = f"/staff/{HOTEL_SLUG}/api/checkin/forms"
ORIGIN = {"Origin": "https://test"}
COT = {"en": "Baby cot", "ru": "Детская кроватка"}
STAGE = {
    **FORM_STAGE,
    "links_enabled": True,
    "document_fields": True,
    "request_options": [COT],
    "days_ahead": 3,
}
DOCUMENT = {
    "last_name": "Zhaksybekova",
    "first_name": "Aigerim",
    "citizenship": "KZ",
    "birth_date": "1987-03-14",
    "document_kind": "id_card",
    "document_number": "N91827364",
}
SHOWN = {
    **DOCUMENT,
    "birth_date": "14.03.1987",
    "document_kind": "Удостоверение личности",
}
Time = prearrival_api.ArrivalTime


@pytest.fixture(autouse=True)
def _shared_redis() -> Iterator[None]:
    """Один фейк на тест: вызов подтверждения живёт между `begin` и `complete`."""
    fake = FakeRateLimitRedis()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: fake)
        yield


@pytest.fixture(autouse=True)
def _encryption_key(canonical_database: None) -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("FILE_ENCRYPTION_KEY", TEST_FILE_ENCRYPTION_KEY)
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


@pytest.fixture
def pms(client: AsyncClient) -> Iterator[FakePmsAdapter]:
    """Fake-адаптер в порту — после `client`: `create_app` кладёт свой адаптер."""
    previous = pms_or_none()
    adapter = FakePmsAdapter()
    set_pms(adapter)
    try:
        yield adapter
    finally:
        if previous is not None:
            set_pms(previous)


async def configure(tenant_id: uuid.UUID, **prearrival: Any) -> None:
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig.model_validate(
                {
                    "profile": HotelProfile(city="Almaty", country_code="KZ"),
                    "timezone": "Asia/Almaty",
                    "default_language": "ru",
                    "pms_source": "opera_report",
                    "prearrival": {**STAGE, **prearrival},
                }
            ),
        )


async def sign_in(client: AsyncClient, tenant_id: uuid.UUID, **member: Any) -> uuid.UUID:
    login = unique_login()
    user_id = await create_staff_user(login, tenant_id=tenant_id, **member)
    await submit_login(client, login)
    return user_id


@pytest.fixture
async def hotel(portal_hotel: PortalHotel) -> uuid.UUID:
    await configure(portal_hotel.tenant_id)
    return portal_hotel.tenant_id


@pytest.fixture
async def clerk(client: AsyncClient, hotel: uuid.UUID) -> uuid.UUID:
    """Вошедший ресепшен: сотрудник, а не менеджер."""
    return await sign_in(client, hotel, role=StaffRole.STAFF, service_keys=RECEPTION)


async def fill(
    hotel: uuid.UUID,
    booking: str,
    arrival_time: Time = Time.FROM_14_TO_18,
    *,
    cot: bool = False,
    document: dict[str, str] | None = None,
) -> uuid.UUID:
    """Гость отправил анкету брони по своей ссылке; вернуть id приглашения."""
    token = await issue(hotel, booking)
    with tenant_context(hotel):
        view = await prearrival_api.view_arrival_link(token)
        assert view is not None and view.form is not None
        keys = [option.key for option in view.form.request_options] if cot else []
        result = await prearrival_api.submit_pre_registration(
            prearrival_api.PreRegistrationSubmit(
                token=token,
                consent_version="v-test",
                answers=prearrival_api.PrearrivalAnswers.model_validate(
                    {"arrival_time": arrival_time, "requests": keys, "document": document}
                ),
            )
        )
    assert result is prearrival_api.PreRegistrationResult.ACCEPTED
    return (await invites(hotel))[booking].id


async def with_document(pms: FakePmsAdapter, hotel: uuid.UUID) -> uuid.UUID:
    await report(pms, hotel, ("770123", today() + timedelta(days=1)))
    return await fill(hotel, "770123", document=DOCUMENT)


async def set_invite(hotel: uuid.UUID, booking: str, **values: Any) -> None:
    with tenant_context(hotel):
        async with session_scope() as session:
            invite = await session.scalar(
                select(ArrivalInvite).where(ArrivalInvite.booking_ref == booking)
            )
            assert invite is not None
            for name, value in values.items():
                setattr(invite, name, value)


async def act(
    client: AsyncClient, invite_id: uuid.UUID, action: str, body: dict[str, Any] | None = None
) -> Response:
    return await client.post(f"{API}/{invite_id}/{action}", json=body or {}, headers=ORIGIN)


async def show(client: AsyncClient, invite_id: uuid.UUID) -> dict[str, Any]:
    shown = await act(client, invite_id, "document")
    assert shown.status_code == 200, shown.text
    body: dict[str, Any] = shown.json()
    return body


def refusal(response: Response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["code"]


async def form_of(hotel: uuid.UUID, invite_id: uuid.UUID) -> PreRegistration:
    with tenant_context(hotel):
        async with session_scope() as session:
            return await session.get_one(PreRegistration, invite_id)


async def receipts(hotel: uuid.UUID) -> list[PreRegistrationReceipt]:
    with tenant_context(hotel):
        async with session_scope() as session:
            return list(await session.scalars(select(PreRegistrationReceipt)))


async def journal(hotel: uuid.UUID) -> list[StaffActionLog]:
    with tenant_context(hotel):
        async with session_scope() as session:
            return list(
                await session.scalars(
                    select(StaffActionLog).where(
                        StaffActionLog.action == StaffAction.PREARRIVAL_DOCUMENT_SHOWN
                    )
                )
            )


async def untouched(hotel: uuid.UUID, invite_id: uuid.UUID) -> None:
    row = await form_of(hotel, invite_id)
    assert row.state is PreRegistrationState.SUBMITTED and row.payload_ciphertext is not None
    assert await receipts(hotel) == []


def panel(page: str) -> str:
    """Блок «Анкеты до заезда» страницы — текстом, без разметки."""
    _, found, rest = page.partition("data-prearrival-forms>")
    assert found, "блока «Анкеты до заезда» нет"
    text = re.sub(r"<[^>]+>", " ", rest.partition("</section>")[0])
    return re.sub(r"\s+", " ", text)


# --- Блок и карточка ---


async def test_panel_lists_todays_and_tomorrows_forms_by_arrival_time(
    client: AsyncClient, pms: FakePmsAdapter, hotel: uuid.UUID, clerk: uuid.UUID
) -> None:
    tomorrow = today() + timedelta(days=1)
    bookings = ("10", "20", "30", "40", "50", "60")
    await report(pms, hotel, *((ref, tomorrow) for ref in bookings))
    await fill(hotel, "10", Time.UNKNOWN)
    await fill(hotel, "20", Time.AFTER_22)
    await fill(hotel, "30", Time.BEFORE_14, cot=True)
    await fill(hotel, "30", Time.FROM_18_TO_22, cot=True)
    await fill(hotel, "40", document=DOCUMENT)
    await fill(hotel, "50")
    await set_invite(hotel, "20", arrival_date=today())
    await set_invite(hotel, "50", arrival_date=today() + timedelta(days=2))
    # 60 анкеты не отправлял; у 70 бронь отменили — ответы вот-вот сотрёт шаг воркера.
    await report(pms, hotel, *((ref, tomorrow) for ref in ("10", "30", "40", "60", "70")))
    await fill(hotel, "70")
    await set_invite(hotel, "20", arrival_date=today(), state=InviteState.EXPECTED)
    await set_invite(hotel, "70", state=InviteState.EXPIRED)

    page = (await client.get(CHECKIN)).text
    block = panel(page)

    assert "Анкеты до заезда — 4" in block
    order = [
        "Сегодня",
        "Бронь 20 · приедет после 22:00",
        "Завтра",
        "Бронь 40 · приедет 14:00–18:00 · есть данные документа",
        "Бронь 30 · приедет 18:00–22:00 · Детская кроватка · отправлена дважды",
        "Бронь 10 · время приезда пока не знает",
    ]
    positions = [block.find(text) for text in order]
    assert -1 not in positions and positions == sorted(positions), block
    for value in (DOCUMENT["last_name"], DOCUMENT["document_number"]):
        assert value not in page


async def test_card_without_document_is_marked_reviewed_and_keeps_answers(
    client: AsyncClient, pms: FakePmsAdapter, hotel: uuid.UUID, clerk: uuid.UUID
) -> None:
    await report(pms, hotel, ("770123", today() + timedelta(days=1)))
    invite_id = await fill(hotel, "770123", cot=True)
    page = (await client.get(f"{CHECKIN}/forms/{invite_id}")).text
    assert "Приедет 14:00–18:00" in page and "Детская кроватка" in page
    assert "data-form-review>" in page and "data-form-show" not in page
    sha256 = re.search(r'data-review-sha256="([0-9a-f]{64})"', page)
    assert sha256 is not None

    # Гость отправил заново: новых ответов сотрудник не видел.
    await fill(hotel, "770123")
    body = {"shown_sha256": sha256.group(1)}
    assert refusal(await act(client, invite_id, "reviewed", body)) == (409, "ERR-PREARRIVAL-012")
    assert (await form_of(hotel, invite_id)).reviewed_at is None

    body = {"shown_sha256": (await form_of(hotel, invite_id)).content_sha256}
    assert (await act(client, invite_id, "reviewed", body)).status_code == 200
    await untouched(hotel, invite_id)
    assert "просмотрена" in panel((await client.get(CHECKIN)).text)
    page = (await client.get(f"{CHECKIN}/forms/{invite_id}")).text
    assert "Просмотрена" in page and "data-form-review>" not in page

    await fill(hotel, "770123", cot=True)  # новые ответы снова ждут взгляда
    assert "просмотрена" not in panel((await client.get(CHECKIN)).text)


async def test_card_with_document_carries_neither_values_nor_the_hash(
    client: AsyncClient, pms: FakePmsAdapter, hotel: uuid.UUID, clerk: uuid.UUID
) -> None:
    """Открыть карточку — ещё не показ: без «Показать данные» нет ни данных, ни хэша, без
    которого «Сверено и внесено» не подтвердить."""
    invite_id = await with_document(pms, hotel)
    page = (await client.get(f"{CHECKIN}/forms/{invite_id}")).text

    assert "data-form-show>" in page and "data-form-review>" not in page
    labels = [f">{label}</dt>" for label in prearrival_forms.FIELD_LABELS.values()]
    assert [page.find(label) for label in labels] == sorted(page.find(label) for label in labels)
    hidden = (await form_of(hotel, invite_id)).content_sha256
    for value in (*DOCUMENT.values(), SHOWN["birth_date"], hidden):
        assert f">{value}<" not in page and f'"{value}"' not in page
    assert await journal(hotel) == []


# --- Показ, перенос, удаление ---


async def test_every_showing_is_a_journal_row_the_manager_sees(
    client: AsyncClient,
    second_client: AsyncClient,
    pms: FakePmsAdapter,
    portal_hotel: PortalHotel,
    hotel: uuid.UUID,
    clerk: uuid.UUID,
) -> None:
    invite_id = await with_document(pms, hotel)

    shown = await show(client, invite_id)
    assert shown["fields"] == SHOWN
    assert list(shown["fields"]) == [name.value for name in prearrival_api.DOCUMENT_FIELDS]
    await show(client, invite_id)

    rows = await journal(hotel)
    assert [(row.actor_user_id, row.booking_ref) for row in rows] == [(clerk, "770123")] * 2
    await submit_login(second_client, portal_hotel.login)
    page = (await second_client.get(f"/staff/{HOTEL_SLUG}/changes")).text
    assert page.count("бронь 770123") == 2 and "Показаны данные документа" in page
    assert DOCUMENT["last_name"] not in page


async def test_transfer_needs_the_confirmation_then_erases_and_keeps_the_proof(
    client: AsyncClient, pms: FakePmsAdapter, hotel: uuid.UUID, clerk: uuid.UUID
) -> None:
    invite_id = await with_document(pms, hotel)
    sha256 = (await show(client, invite_id))["shown_sha256"]
    intent = {"intent": {"kind": "transfer", "shown_sha256": sha256}}

    forged = {**intent, "challenge_id": "bm90LWEtY2hhbGxlbmdl", "password": PASSWORD}
    assert refusal(await act(client, invite_id, "complete", forged)) == (403, "ERR-AUTH-017")
    begun = await act(client, invite_id, "begin", intent)
    assert begun.status_code == 200 and begun.json()["options"] is None  # ключей нет — пароль
    answer = {**intent, "challenge_id": begun.json()["challenge_id"]}
    wrong = await act(client, invite_id, "complete", {**answer, "password": "wrong-password"})
    assert refusal(wrong) == (403, "ERR-AUTH-017")
    await untouched(hotel, invite_id)

    done = await act(client, invite_id, "complete", {**answer, "password": PASSWORD})

    assert (done.status_code, done.json()) == (200, {"status": "transferred"})
    row = await form_of(hotel, invite_id)
    assert (row.state, row.payload_ciphertext) == (PreRegistrationState.TRANSFERRED, None)
    [receipt] = await receipts(hotel)
    assert (receipt.outcome, receipt.actor_user_id) == (PreRegistrationOutcome.TRANSFERRED, clerk)
    assert receipt.content_sha256 == sha256 and receipt.proof_ciphertext is not None
    aad = field_aad(hotel, "pre_registration_receipts", receipt.id, "proof_ciphertext")
    proof = ConfirmationProof.model_validate_json(decrypt_field(receipt.proof_ciphertext, aad))
    with tenant_context(hotel):
        subject = prearrival_api.transfer_subject(invite_id, sha256)
    assert (await verify_proof(subject, proof, signer_user_id=clerk)) is ProofStatus.PASSWORD_ONLY
    # Анкеты больше нет ни в блоке, ни карточкой.
    assert "Анкеты до заезда — 0" in panel((await client.get(CHECKIN)).text)
    assert prearrival_forms.CLOSED in (await client.get(f"{CHECKIN}/forms/{invite_id}")).text
    assert refusal(await act(client, invite_id, "document")) == (409, "ERR-PREARRIVAL-011")


async def test_form_sent_again_asks_for_a_new_showing(
    client: AsyncClient, pms: FakePmsAdapter, hotel: uuid.UUID, clerk: uuid.UUID
) -> None:
    invite_id = await with_document(pms, hotel)
    sha256 = (await show(client, invite_id))["shown_sha256"]
    intent = {"intent": {"kind": "transfer", "shown_sha256": sha256}}
    challenge = (await act(client, invite_id, "begin", intent)).json()["challenge_id"]

    await fill(hotel, "770123", document={**DOCUMENT, "document_number": "N00000001"})

    changed = (409, "ERR-PREARRIVAL-012")
    complete = {**intent, "challenge_id": challenge, "password": PASSWORD}
    assert refusal(await act(client, invite_id, "complete", complete)) == changed
    assert refusal(await act(client, invite_id, "begin", intent)) == changed
    assert refusal(await act(client, invite_id, "discard", {"shown_sha256": sha256})) == changed
    await untouched(hotel, invite_id)
    assert (await show(client, invite_id))["fields"]["document_number"] == "N00000001"

    # Отправил ещё раз, уже без документа: показывать нечего, и строки журнала нет.
    await fill(hotel, "770123")
    assert refusal(await act(client, invite_id, "document")) == changed
    assert len(await journal(hotel)) == 2


async def test_mismatch_erases_answers_at_once(
    client: AsyncClient, pms: FakePmsAdapter, hotel: uuid.UUID, clerk: uuid.UUID
) -> None:
    invite_id = await with_document(pms, hotel)
    body = {"shown_sha256": (await show(client, invite_id))["shown_sha256"]}

    assert (await act(client, invite_id, "discard", body)).json() == {"status": "discarded"}

    row = await form_of(hotel, invite_id)
    assert (row.state, row.payload_ciphertext) == (PreRegistrationState.DISCARDED, None)
    [receipt] = await receipts(hotel)
    assert (receipt.outcome, receipt.actor_user_id) == (PreRegistrationOutcome.DISCARDED, clerk)
    assert refusal(await act(client, invite_id, "discard", body)) == (409, "ERR-PREARRIVAL-011")


# --- Кому и когда нельзя ---


def every_action(sha256: str) -> list[tuple[str, dict[str, Any]]]:
    intent = {"intent": {"kind": "transfer", "shown_sha256": sha256}}
    return [
        ("document", {}),
        ("reviewed", {"shown_sha256": sha256}),
        ("discard", {"shown_sha256": sha256}),
        ("begin", intent),
        ("complete", {**intent, "challenge_id": "c", "password": PASSWORD}),
    ]


async def test_only_reception_opens_forms(
    client: AsyncClient,
    second_client: AsyncClient,
    pms: FakePmsAdapter,
    portal_hotel: PortalHotel,
    hotel: uuid.UUID,
) -> None:
    invite_id = await with_document(pms, hotel)
    actions = every_action((await form_of(hotel, invite_id)).content_sha256)
    card = f"{CHECKIN}/forms/{invite_id}"

    assert (await client.get(card)).status_code == 303
    for action, body in actions:
        assert (await act(client, invite_id, action, body)).status_code == 401
    # Менеджер без службы ресепшена заселяет гостей, но анкет не видит.
    await submit_login(client, portal_hotel.login)
    page = await client.get(CHECKIN)
    assert page.status_code == 200 and "data-prearrival-forms" not in page.text
    assert (await client.get(card)).status_code == 404
    for action, body in actions:
        assert (await act(client, invite_id, action, body)).status_code == 404
    await sign_in(second_client, hotel, role=StaffRole.SENIOR, service_keys=("housekeeping",))
    assert (await second_client.get(card)).status_code == 403
    for action, body in actions:
        assert (await act(second_client, invite_id, action, body)).status_code == 403
    assert await journal(hotel) == []
    await untouched(hotel, invite_id)


async def test_foreign_page_and_foreign_hotel_get_nothing(
    client: AsyncClient, pms: FakePmsAdapter, hotel: uuid.UUID, clerk: uuid.UUID
) -> None:
    invite_id = await with_document(pms, hotel)
    evil = {"Origin": "https://evil.example"}
    crossed = await client.post(f"{API}/{invite_id}/document", json={}, headers=evil)
    assert refusal(crossed) == (403, "ERR-AUTH-009")

    other = await add_hotel("hotel-other", prearrival=STAGE)
    await report(pms, other, ("990", today() + timedelta(days=1)))
    foreign = await fill(other, "990", document=DOCUMENT)
    for action, body in every_action((await form_of(other, foreign)).content_sha256):
        assert refusal(await act(client, foreign, action, body)) == (409, "ERR-PREARRIVAL-011")
    assert await journal(hotel) == await journal(other) == []
    await untouched(other, foreign)


async def test_disabled_form_hides_the_panel_and_closes_the_routes(
    client: AsyncClient, pms: FakePmsAdapter, hotel: uuid.UUID, clerk: uuid.UUID
) -> None:
    invite_id = await with_document(pms, hotel)
    actions = every_action((await form_of(hotel, invite_id)).content_sha256)
    await configure(hotel, form_enabled=False, document_fields=False)

    page = await client.get(CHECKIN)
    assert page.status_code == 200 and "data-prearrival-forms" not in page.text
    off = (404, "ERR-PREARRIVAL-010")
    assert refusal(await client.get(f"{CHECKIN}/forms/{invite_id}")) == off
    for action, body in actions:
        assert refusal(await act(client, invite_id, action, body)) == off
    await untouched(hotel, invite_id)


async def test_lost_key_leaves_checkin_working_and_shows_nothing(
    client: AsyncClient,
    pms: FakePmsAdapter,
    hotel: uuid.UUID,
    clerk: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invite_id = await with_document(pms, hotel)
    monkeypatch.setenv("FILE_ENCRYPTION_KEY", "")
    get_settings.cache_clear()

    page = await client.get(CHECKIN)
    assert page.status_code == 200
    assert f"Бронь 770123 · {prearrival_forms.UNREADABLE}" in panel(page.text)
    card = (await client.get(f"{CHECKIN}/forms/{invite_id}")).text
    assert prearrival_forms.UNREADABLE_CARD in card
    assert "data-form-show>" not in card and "data-form-review>" not in card
    assert refusal(await act(client, invite_id, "document")) == (503, "ERR-FILES-005")
    assert await journal(hotel) == []
