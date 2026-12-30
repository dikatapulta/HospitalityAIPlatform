"""Дело о жалобе в кабинете: взять, править, закрыть, отменить, ответ гостя, заявка в службу
(spec 0119 §4, §7, §11 — PR 2). Правила домена — `modules/feedback/tests/test_complaint_work.py`;
здесь — что страница показывает, что действие доходит и что отказ назван кодом.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

from httpx import AsyncClient
from sqlalchemy import text

from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.requests import api as requests_api
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import complaints
from hospitality.staff_portal.tests.complaint_desk import (
    PAGE,
    SERVICE_KEY,
    WORDS,
    act,
    complain,
    enter,
    error_code,
    open_desk,
    read_case,
)
from hospitality.staff_portal.tests.conftest import PortalHotel, submit_login

State = feedback_api.ComplaintState
NOT_APPLICABLE = feedback_api.ERR_COMPLAINT_NOT_APPLICABLE
MEASURES = "поговорили с горничной, извинились"
OUTCOME = "гость принял извинения"


async def _page(client: AsyncClient, complaint_id: uuid.UUID) -> str:
    response = await client.get(f"{PAGE}/{complaint_id}")
    assert response.status_code == 200
    return response.text


async def _card(hotel: PortalHotel, complaint_id: uuid.UUID) -> requests_api.ServiceRequestRead:
    case = await read_case(hotel, complaint_id)
    with tenant_context(hotel.tenant_id):
        return await requests_api.get_request(case.card_request_id)


async def test_take_then_resolve_with_measures_and_outcome(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await open_desk(portal_hotel)
    case = await complain(portal_hotel)
    await enter(client, portal_hotel, SERVICE_KEY, name="Дана")

    fresh = await _page(client, case.id)
    assert "Взять дело" in fresh and "Новая" in fresh and "Гость написал в чат" in fresh
    assert (await act(client, case.id, "take")).status_code == 200
    taken = await _page(client, case.id)
    assert "Взять дело" not in taken and "В работе" in taken and "<dd>Дана</dd>" in taken
    again = await act(client, case.id, "take")
    assert (again.status_code, error_code(again)) == (409, NOT_APPLICABLE)

    for body in (
        {"measures": "", "outcome": OUTCOME},
        {"measures": MEASURES, "outcome": "  "},
    ):
        refused = await act(client, case.id, "resolve", body)
        assert (refused.status_code, error_code(refused)) == (409, NOT_APPLICABLE)
    assert (await read_case(portal_hotel, case.id)).state is State.IN_PROGRESS

    done = await act(client, case.id, "resolve", {"measures": MEASURES, "outcome": OUTCOME})
    assert done.status_code == 200
    closed = await read_case(portal_hotel, case.id)
    assert (closed.state, closed.measures, closed.outcome) == (State.RESOLVED, MEASURES, OUTCOME)
    assert (await _card(portal_hotel, case.id)).status is requests_api.RequestStatus.DONE
    html = await _page(client, case.id)
    assert MEASURES in html and OUTCOME in html and "Решена" in html
    # Закрытое дело не правят: ни полей, ни «Закрыть дело».
    assert "Закрыть дело" not in html and "<textarea" not in html
    late = await act(client, case.id, "update", {"measures": "ещё"})
    assert (late.status_code, error_code(late)) == (409, NOT_APPLICABLE)


async def test_update_changes_only_what_was_sent(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    ids = await open_desk(portal_hotel)
    case = await complain(portal_hotel)
    await submit_login(client, portal_hotel.login)
    await act(client, case.id, "take")

    await act(client, case.id, "update", {"measures": MEASURES})
    await act(client, case.id, "update", {"category_id": str(ids["housekeeping"])})
    saved = await read_case(portal_hotel, case.id)
    assert (saved.measures, saved.category_id) == (MEASURES, ids["housekeeping"])
    assert saved.cause is feedback_api.ComplaintCause.EMPLOYEE and saved.state is State.IN_PROGRESS

    # Причина из серьёзных поднимает тяжесть сама: дело снова зовёт людей срочной карточкой.
    await act(client, case.id, "update", {"cause": "loss"})
    raised = await read_case(portal_hotel, case.id)
    assert raised.severity is feedback_api.ComplaintSeverity.SERIOUS and raised.state is State.NEW
    assert (await _card(portal_hotel, case.id)).is_urgent
    html = await _page(client, case.id)
    assert '<option value="loss" selected>' in html and "Взять дело" in html
    assert f'<option value="{ids["housekeeping"]}" selected>' in html

    for body in ({"outcome": "x"}, {"cause": "gossip"}):
        assert (await act(client, case.id, "update", body)).status_code == 422
    foreign = await act(client, case.id, "update", {"category_id": str(uuid.uuid4())})
    assert error_code(foreign) == requests_api.ERR_REQUESTS_CATEGORY_NOT_FOUND


async def test_cancel_as_duplicate_or_mistake(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await open_desk(portal_hotel)
    await submit_login(client, portal_hotel.login)
    for reason in ("duplicate", "mistake"):
        case = await complain(portal_hotel)
        assert (await act(client, case.id, "cancel", {"reason": reason})).status_code == 200
        assert (await read_case(portal_hotel, case.id)).state is State.CANCELLED
        html = await _page(client, case.id)
        assert "Отменена" in html and "Сейчас всё хорошо?" not in html
    assert (await act(client, case.id, "cancel", {"reason": "by_guest"})).status_code == 422


async def test_staff_enters_the_guest_answer(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """«Не ответил» можно поменять, «не решено» открывает дело срочной карточкой."""
    await open_desk(portal_hotel)
    case = await complain(portal_hotel)
    await submit_login(client, portal_hotel.login)
    early = await act(client, case.id, "answer", {"answer": "resolved"})
    assert (early.status_code, error_code(early)) == (409, NOT_APPLICABLE)
    assert "Сейчас всё хорошо?" not in await _page(client, case.id)

    await act(client, case.id, "resolve", {"measures": MEASURES, "outcome": OUTCOME})
    html = await _page(client, case.id)
    assert all(f'value="{key}"' in html for key in ("resolved", "not_resolved", "no_answer"))
    await act(client, case.id, "answer", {"answer": "no_answer"})
    html = await _page(client, case.id)
    assert "<p>Гость не ответил</p>" in html and 'value="no_answer"' not in html

    assert (await act(client, case.id, "answer", {"answer": "not_resolved"})).status_code == 200
    reopened = await read_case(portal_hotel, case.id)
    assert (reopened.state, reopened.outcome, reopened.measures) == (State.NEW, None, MEASURES)
    assert (await _card(portal_hotel, case.id)).is_urgent
    html = await _page(client, case.id)
    assert "<p>Нет, не решено</p>" in html and "Взять дело" in html and MEASURES in html


async def test_request_from_the_case_goes_to_the_service_without_guest_words(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    ids = await open_desk(portal_hotel)
    case = await complain(portal_hotel, place_key="lift")
    await enter(client, portal_hotel, SERVICE_KEY)

    before = await _page(client, case.id)
    assert "Заявок нет" in before
    # Службе жалоб заявку из дела не предлагаем: чинит другая.
    offered = before.split('id="complaint-request-service"')[1].split("</select>")[0]
    assert str(ids["maintenance"]) in offered and str(ids[SERVICE_KEY]) not in offered

    body = {"category_id": str(ids["maintenance"]), "summary": "Починить замок"}
    assert (await act(client, case.id, "requests", body)).status_code == 200
    (request_id,) = (await read_case(portal_hotel, case.id)).request_ids
    with tenant_context(portal_hotel.tenant_id):
        created = await requests_api.get_request(request_id)
    assert (created.summary, created.details) == ("Починить замок", "Место: Лифт")
    assert (created.room_number, created.category_id) == ("512", ids["maintenance"])
    assert created.origin is requests_api.ServiceRequestOrigin.STAFF_MANUAL
    assert WORDS not in created.model_dump_json()
    html = await _page(client, case.id)
    assert f"#{created.daily_number} · Инженерная служба" in html and "Починить замок" in html
    assert (await act(client, case.id, "requests", {**body, "summary": " "})).status_code == 422


async def test_page_says_who_what_and_why_there_are_no_words(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await open_desk(portal_hotel)
    source = feedback_api.ComplaintSource
    form = await complain(
        portal_hotel, source=source.QR_FORM, room_confirmed=False, place_key="lift"
    )
    rated = await complain(portal_hotel, source=source.RATING, text=None)
    old = await complain(portal_hotel, text="<b>давняя</b>", gist="коротко", room_number=None)
    await submit_login(client, portal_hotel.login)

    html = await _page(client, form.id)
    assert "Комната 512 (номер не подтверждён), Лифт" in html and "Форма по QR" in html
    assert complaints.RATING_WITHOUT_WORDS in await _page(client, rated.id)
    html = await _page(client, old.id)
    assert "&lt;b&gt;давняя&lt;/b&gt;" in html and "коротко" in html and "Место не указано" in html

    with tenant_context(portal_hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(
                text(
                    "UPDATE complaints SET text = NULL, gist = NULL, created_at = :at"
                    " WHERE id IN (:rated, :old)"
                ),
                {"at": utc_now() - timedelta(days=91), "rated": rated.id, "old": old.id},
            )
    for complaint_id in (rated.id, old.id):
        assert "Слова гостя удалены: прошло 90 дней." in await _page(client, complaint_id)


async def test_contact_of_the_form_is_shown_until_its_term(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Контакт спрашивает только форма по QR: пусто — «ответить некуда», а после срока — ничего."""
    await open_desk(portal_hotel)
    form = {"source": feedback_api.ComplaintSource.QR_FORM, "room_confirmed": False}
    answered = await complain(portal_hotel, contact="+7 700 111 22 33", **form)
    silent = await complain(portal_hotel, **form)
    chat = await complain(portal_hotel)
    await enter(client, portal_hotel, SERVICE_KEY)

    shown = await _page(client, answered.id)
    assert "Как связаться" in shown and "+7 700 111 22 33" in shown
    assert "Форма по QR" in shown and "номер не подтверждён" in shown
    assert complaints.NO_CONTACT in await _page(client, silent.id)
    assert "Как связаться" not in await _page(client, chat.id)

    with tenant_context(portal_hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(
                text("UPDATE complaints SET created_at = :old"),
                {"old": utc_now() - timedelta(days=91)},
            )
        await feedback_api.clear_expired_texts(utc_now() - timedelta(days=90))
    expired = await _page(client, answered.id)
    assert "+7 700" not in expired and "Как связаться" not in expired
