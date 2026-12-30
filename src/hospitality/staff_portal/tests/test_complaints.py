"""Раздел «Жалобы»: кому открыт, список, форма «Записать жалобу» (spec 0119 §3, §7, §11 — PR 2).

Право читать — главное: чужая служба и ресепшен получают 404 на список, дело, фото, диалог и
каждое действие, а горничная записывает жалобу и не читает её.
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from httpx import AsyncClient
from structlog.testing import capture_logs

from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform.files import FilePurpose, store_upload
from hospitality.platform.models import StaffRole
from hospitality.shared.config import get_settings
from hospitality.shared.db import utc_now
from hospitality.shared.ports.file_storage import FileStoragePort
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import complaints, entry_limits
from hospitality.staff_portal.tests.complaint_desk import (
    API,
    HEADERS,
    HOME,
    PAGE,
    SERVICE_KEY,
    SERVICE_NAME,
    WORDS,
    act,
    all_cases,
    complain,
    enter,
    error_code,
    open_desk,
    record,
    set_complaints,
)
from hospitality.staff_portal.tests.conftest import PortalHotel, store_hotel_config, submit_login
from hospitality.staff_portal.tests.test_conversations import _guest, _say
from hospitality.staff_portal.tests.test_entry_flood import shared_limits  # noqa: F401
from tests.conftest import FakeRateLimitRedis, fake_file_storage  # noqa: F401  (фикстура)
from tests.test_file_content import make_png

NOT_FOUND = feedback_api.ERR_COMPLAINT_NOT_FOUND
ACTIONS: dict[str, dict[str, object]] = {
    "take": {},
    "update": {"measures": "поговорили"},
    "resolve": {"measures": "поговорили", "outcome": "гость доволен"},
    "cancel": {"reason": "mistake"},
    "answer": {"answer": "resolved"},
}


@pytest.fixture(autouse=True)
def _conversations_on() -> Iterator[None]:
    patcher = pytest.MonkeyPatch()
    patcher.setenv("ENABLE_STAFF_CONVERSATIONS", "true")
    get_settings.cache_clear()
    yield
    patcher.undo()
    get_settings.cache_clear()


async def _case_with_everything(hotel: PortalHotel) -> tuple[feedback_api.ComplaintRead, str]:
    """Дело с фото и диалогом; вернуть его и адрес фото."""
    _, conversation_id = await _guest(hotel.tenant_id, "512")
    await _say(hotel.tenant_id, conversation_id, "СЕКРЕТ-ДИАЛОГА", at=utc_now())
    with tenant_context(hotel.tenant_id):
        photo = await store_upload(FilePurpose.REQUEST_PHOTO, make_png(), "a.png")
    case = await complain(hotel, conversation_id=conversation_id, photo_file_ids=(photo.id,))
    return case, f"{PAGE}/{case.id}/photos/{photo.id}"


@pytest.mark.parametrize(
    ("services", "role"),
    [
        (("housekeeping",), StaffRole.STAFF),
        (("reception",), StaffRole.STAFF),
        (("reception", "housekeeping"), StaffRole.SENIOR),
        ((), StaffRole.STAFF),
    ],
)
async def test_foreign_service_and_reception_get_404_everywhere(
    client: AsyncClient,
    portal_hotel: PortalHotel,
    fake_file_storage: FileStoragePort,
    services: tuple[str, ...],
    role: StaffRole,
) -> None:
    ids = await open_desk(portal_hotel)
    case, photo = await _case_with_everything(portal_hotel)
    await enter(client, portal_hotel, *services, role=role)

    page = f"{PAGE}/{case.id}"
    report = f"{PAGE}/report"
    pages = (PAGE, f"{PAGE}?tab=closed", report, f"{report}/export", page, photo)
    for path in (*pages, f"{page}/conversation"):
        response = await client.get(path)
        assert response.status_code == 404, path
        assert WORDS not in response.text and "СЕКРЕТ" not in response.text
    for action, body in ACTIONS.items():
        response = await act(client, case.id, action, body)
        assert (response.status_code, error_code(response)) == (404, NOT_FOUND), action
    request = {"category_id": str(ids["maintenance"]), "summary": "починить"}
    refused = await act(client, case.id, "requests", request)
    assert (refused.status_code, error_code(refused)) == (404, NOT_FOUND)
    with tenant_context(portal_hotel.tenant_id):
        created = await requests_api.list_requests(limit=10, offset=0)
    assert [item.id for item in created.items] == [case.card_request_id]
    # В меню раздела нет, а «Обзор» и очередь слов гостя не показывают.
    for path in (HOME, f"{HOME}/requests"):
        html = (await client.get(path)).text
        assert f'href="{PAGE}"' not in html and WORDS not in html


@pytest.mark.parametrize("as_manager", [True, False])
async def test_reader_sees_the_list_the_case_the_photo_and_the_dialog(
    client: AsyncClient,
    portal_hotel: PortalHotel,
    fake_file_storage: FileStoragePort,
    as_manager: bool,
) -> None:
    await open_desk(portal_hotel)
    case, photo = await _case_with_everything(portal_hotel)
    if as_manager:
        await submit_login(client, portal_hotel.login)
    else:
        await enter(client, portal_hotel, SERVICE_KEY)

    listed = (await client.get(PAGE)).text
    with capture_logs() as logs:
        opened = await client.get(f"{PAGE}/{case.id}")
    picture = await client.get(photo)
    dialog = await client.get(f"{PAGE}/{case.id}/conversation")

    assert f'href="{PAGE}"' in (await client.get(HOME)).text
    assert WORDS in listed and f'href="{PAGE}/{case.id}"' in listed
    assert "Комната 512 · Сотрудник" in listed
    assert opened.status_code == 200 and WORDS in opened.text
    assert f'<img src="{photo}"' in opened.text
    assert picture.status_code == 200 and picture.headers["content-type"] == "image/webp"
    assert "СЕКРЕТ-ДИАЛОГА" in dialog.text and f'href="{PAGE}/{case.id}"' in dialog.text
    # Открытие дела — в логе, слов гостя в нём нет.
    assert [row["complaint_id"] for row in logs if row["event"] == "staff.complaint_opened"] == [
        str(case.id)
    ]
    assert WORDS not in str(logs)


async def test_photo_of_another_case_is_404(
    client: AsyncClient, portal_hotel: PortalHotel, fake_file_storage: FileStoragePort
) -> None:
    await open_desk(portal_hotel)
    _, photo = await _case_with_everything(portal_hotel)
    other = await complain(portal_hotel)
    await submit_login(client, portal_hotel.login)

    assert (await client.get(photo)).status_code == 200
    foreign = await client.get(f"{PAGE}/{other.id}/photos/{photo.rsplit('/', 1)[1]}")
    assert (foreign.status_code, error_code(foreign)) == (404, NOT_FOUND)


async def test_unknown_case_and_broken_id_are_404(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await open_desk(portal_hotel)
    await submit_login(client, portal_hotel.login)
    for tail in (uuid.uuid4(), "nonsense"):
        assert (await client.get(f"{PAGE}/{tail}")).status_code == 404


async def test_maid_records_and_cannot_read(client: AsyncClient, portal_hotel: PortalHotel) -> None:
    """Записать вправе любой; ответ — только номер: ни ссылки, ни слов гостя."""
    ids = await open_desk(portal_hotel)
    maid = await enter(client, portal_hotel, "housekeeping", name="Горничная")

    form = (await client.get(f"{PAGE}/new")).text
    with capture_logs() as logs:
        response = await record(
            client,
            cause="noise",
            category_id=str(ids["maintenance"]),
            place_key="lift",
            wants_person=True,
        )

    assert "Прочитать её потом смогут только эта служба" in form and SERVICE_NAME in form
    assert "Имя и телефон гостя не пишите — хватит номера комнаты" in form
    assert '<option value="lift">Лифт</option>' in form
    assert response.status_code == 200
    assert response.json() == {"number": 1, "href": None}
    (case,) = await all_cases(portal_hotel)
    assert (case.source.value, case.text, case.room_number, case.place_key) == (
        "staff",
        WORDS,
        "512",
        "lift",
    )
    assert (case.cause.value, case.category_id) == ("noise", ids["maintenance"])
    assert case.wants_person and case.severity is feedback_api.ComplaintSeverity.NORMAL
    assert case.created_by_display_name == "Горничная"
    assert (await client.get(f"{PAGE}/{case.id}")).status_code == 404
    recorded = [row for row in logs if row["event"] == "staff.complaint_recorded"]
    assert [row["user_id"] for row in recorded] == [str(maid)]
    assert WORDS not in str(logs)


async def test_reader_gets_the_link_and_a_repeat_is_the_same_case(
    client: AsyncClient, second_client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await open_desk(portal_hotel)
    await enter(client, portal_hotel, SERVICE_KEY)
    key = str(uuid.uuid4())

    first = await record(client, client_key=key)
    again = await record(client, client_key=key)
    (case,) = await all_cases(portal_hotel)
    assert first.json() == again.json() == {"number": 1, "href": f"{PAGE}/{case.id}"}

    # Тот же ключ у горничной: номер — да, дело — нет.
    await enter(second_client, portal_hotel, "housekeeping")
    assert (await record(second_client, client_key=key)).json() == {"number": 1, "href": None}


async def test_failed_card_is_not_called_success_and_a_repeat_calls_staff(
    client: AsyncClient, portal_hotel: PortalHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Дело записано, людей не позвали: «передано» форма не говорит, повтор доводит то же дело."""
    await open_desk(portal_hotel)
    await enter(client, portal_hotel, "housekeeping")
    key = str(uuid.uuid4())

    async def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("queue is down")

    with monkeypatch.context() as patch:
        patch.setattr(requests_api, "open_complaint_card", broken)
        failed = await record(client, client_key=key)
    assert (failed.status_code, error_code(failed)) == (503, feedback_api.ERR_COMPLAINT_CARD_FAILED)
    (case,) = await all_cases(portal_hotel)
    assert not case.card_created

    await submit_login(client, portal_hotel.login)
    notice = "Карточка этой жалобы не попала в очередь"
    assert notice in (await client.get(f"{PAGE}/{case.id}")).text

    assert (await record(client, client_key=key)).status_code == 200
    (case,) = await all_cases(portal_hotel)
    assert case.card_created
    assert notice not in (await client.get(f"{PAGE}/{case.id}")).text


async def test_form_checks_the_fields_and_the_origin(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await open_desk(portal_hotel)
    await enter(client, portal_hotel, "housekeeping")

    assert (await record(client, text="   ")).status_code == 422
    assert (await record(client, cause="unknown")).status_code == 422
    assert (await record(client, source="guest_chat")).status_code == 422
    body = {"client_key": str(uuid.uuid4()), "text": WORDS}
    cross = await client.post(API, json=body, headers={**HEADERS, "Origin": "https://evil.test"})
    assert (cross.status_code, error_code(cross)) == (403, "ERR-AUTH-009")
    client.cookies.clear()
    assert (await record(client)).status_code == 401
    assert await all_cases(portal_hotel) == []


async def test_recording_shares_the_limit_of_manual_requests(
    client: AsyncClient, portal_hotel: PortalHotel, shared_limits: FakeRateLimitRedis
) -> None:
    await open_desk(portal_hotel)
    await enter(client, portal_hotel, "housekeeping")
    limit = entry_limits.MANUAL_REQUESTS_PER_WINDOW
    codes = [(await record(client)).status_code for _ in range(limit + 1)]
    assert codes == [200] * limit + [429]
    assert len(await all_cases(portal_hotel)) == limit


async def test_switched_off_hotel_keeps_open_cases_and_takes_no_new(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Карточку жалобы очередь закрыть не может: раздел остаётся, пока служба назначена."""
    await open_desk(portal_hotel)
    case = await complain(portal_hotel)
    await set_complaints(portal_hotel.tenant_id, enabled=False)
    await submit_login(client, portal_hotel.login)

    listed = (await client.get(PAGE)).text
    assert "Жалобы у отеля выключены: новые не записываются" in listed
    assert f'href="{PAGE}/new"' not in listed and f'href="{PAGE}/{case.id}"' in listed
    assert (await client.get(f"{PAGE}/new")).status_code == 404
    refused = await record(client)
    assert (refused.status_code, error_code(refused)) == (404, feedback_api.ERR_COMPLAINT_DISABLED)
    done = await act(client, case.id, "resolve", ACTIONS["resolve"])
    assert done.status_code == 200


async def test_hotel_without_complaints_has_no_section(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await store_hotel_config(portal_hotel.tenant_id)
    with tenant_context(portal_hotel.tenant_id):
        await requests_api.create_category(
            requests_api.RequestCategoryCreate(key="housekeeping", name="Уборка")
        )
    await submit_login(client, portal_hotel.login)
    for path in (PAGE, f"{PAGE}/new"):
        assert (await client.get(path)).status_code == 404
    for path in (HOME, f"{HOME}/requests/new", f"{HOME}/requests/new/fields"):
        assert "/complaints" not in (await client.get(path)).text


async def test_new_request_form_offers_to_record_a_complaint(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """И страница, и окно «Новая заявка» — у любого сотрудника (spec 0119 §7)."""
    await open_desk(portal_hotel)
    await enter(client, portal_hotel, "housekeeping")
    for path in (f"{HOME}/requests/new", f"{HOME}/requests/new/fields"):
        assert f'<a href="{PAGE}/new">Записать жалобу</a>' in (await client.get(path)).text


async def test_list_tabs_badges_and_pages(
    client: AsyncClient, portal_hotel: PortalHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    await open_desk(portal_hotel)
    monkeypatch.setattr(complaints, "PAGE_SIZE", 2)
    first = await complain(portal_hotel, text="первая")
    await complain(portal_hotel, text="вторая", cause=feedback_api.ComplaintCause.SAFETY)
    await complain(portal_hotel, text="третья", wants_person=True)
    await submit_login(client, portal_hotel.login)

    newest = (await client.get(PAGE)).text
    older = (await client.get(f"{PAGE}?page=2")).text
    assert newest.index("третья") < newest.index("вторая") and "первая" not in newest
    assert "Серьёзная" in newest and "Просит подойти" in newest
    assert f'href="{PAGE}?page=2"' in newest
    assert "первая" in older and "третья" not in older and "Серьёзная" not in older
    assert (await client.get(f"{PAGE}?page=x")).status_code == 200

    await act(client, first.id, "resolve", ACTIONS["resolve"])
    closed = (await client.get(f"{PAGE}?tab=closed")).text
    assert "первая" in closed and "Решена" in closed and "вторая" not in closed
