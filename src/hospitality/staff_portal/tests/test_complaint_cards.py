"""Карточка жалобы в очереди, на «Обзоре» и в «Сводке дня» (spec 0119 §3, §7, #1938).

Читателю дел — ссылка на дело; ресепшену, которому дело закрыто, — что сделать: ночью он может
быть на месте один. Слов гостя и причины карточка не показывает никому.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform.models import StaffRole
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal.tests.complaint_desk import (
    HOME,
    PAGE,
    QUEUE,
    SERVICE_KEY,
    WORDS,
    act,
    complain,
    enter,
    error_code,
    open_desk,
    queue_card,
    record,
)
from hospitality.staff_portal.tests.conftest import PortalHotel, submit_login
from hospitality.staff_portal.tests.test_queue import _make_request

CALL = "позовите дежурного менеджера"
SUMMARY_PAGE = f"{HOME}/summary"


async def _age_card(hotel: PortalHotel, case: feedback_api.ComplaintRead, minutes: int) -> None:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(
                text("UPDATE service_requests SET created_at = :at WHERE id = :id"),
                {"at": utc_now() - timedelta(minutes=minutes), "id": case.card_request_id},
            )


async def test_reader_opens_the_case_from_the_queue_and_home(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await open_desk(portal_hotel)
    case = await complain(portal_hotel)
    link = f'href="{PAGE}/{case.id}"'
    for enter_as in ("service", "manager"):
        client.cookies.clear()
        if enter_as == "service":
            await enter(client, portal_hotel, SERVICE_KEY)
        else:
            await submit_login(client, portal_hotel.login)
        for path in (QUEUE, f"{QUEUE}/fragment"):
            card = queue_card((await client.get(path)).text, case.number)
            assert f"Жалоба №{case.number} — откройте дело" in card
            # В строке и в панели; действий очереди у карточки нет: домен их отвергнет.
            assert card.count(f"{link}>Открыть дело</a>") == 2
            assert "data-action=" not in card and "data-cancel-form" not in card
            assert WORDS not in card and "Сотрудник" not in card
        home = (await client.get(HOME)).text
        assert f"{link}>Открыть дело</a>" in home and "data-claim=" not in home


@pytest.mark.parametrize("room", ["512", None])
async def test_reception_is_told_what_to_do_without_a_dead_end(
    client: AsyncClient, portal_hotel: PortalHotel, room: str | None
) -> None:
    """Гость просит человека: ресепшен слышит срочную карточку и видит, куда идти и кого звать."""
    await open_desk(portal_hotel)
    case = await complain(portal_hotel, wants_person=True, room_number=room)
    await enter(client, portal_hotel, "reception")

    card = queue_card((await client.get(QUEUE)).text, case.number)
    home = (await client.get(HOME)).text
    for html in (card, home):
        assert f"Жалоба №{case.number} — гость просит подойти, {CALL}" in html
        assert WORDS not in html and str(case.id) not in html
        assert "откройте дело" not in html and "Открыть дело" not in html
    assert "data-action=" not in card and "data-claim=" not in home
    if room:
        assert "Гость в комнате 512 просит, чтобы к нему подошли." in card
        assert "Менеджера нет рядом — подойдите сами." in card
    else:
        assert "Где он, знает дежурный менеджер." in card
    assert "Дело открывают только служба «Работа с гостями» и менеджер отеля." in card


async def test_reception_is_called_only_when_it_is_its_turn(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Обычную жалобу сначала ждёт служба; просроченная и серьёзная зовут и ресепшен."""
    await open_desk(portal_hotel, reminder_minutes_by_category={SERVICE_KEY: 10})
    case = await complain(portal_hotel)
    serious = await complain(portal_hotel, cause=feedback_api.ComplaintCause.SAFETY)
    await enter(client, portal_hotel, "reception")

    html = (await client.get(QUEUE)).text
    fresh = queue_card(html, case.number)
    assert "ждёт службу «Работа с гостями»" in fresh and CALL not in fresh
    urgent = queue_card(html, serious.number)
    assert f"Жалоба №{serious.number} — {CALL}" in urgent and "просит" not in urgent

    await _age_card(portal_hotel, case, 11)
    late = queue_card((await client.get(QUEUE)).text, case.number)
    assert "Просрочена" in late and f"Жалоба №{case.number} — {CALL}" in late


async def test_reception_sees_that_someone_took_it(
    client: AsyncClient, second_client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await open_desk(portal_hotel)
    case = await complain(portal_hotel, wants_person=True)
    await enter(second_client, portal_hotel, SERVICE_KEY, name="Дана")
    await act(second_client, case.id, "take")
    await enter(client, portal_hotel, "reception")

    card = queue_card((await client.get(QUEUE)).text, case.number)
    assert "ей уже занимаются" in card and "Дана" in card and CALL not in card


async def test_replaced_card_is_closed_and_leads_nowhere(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Дело стало срочным: прежняя карточка — отменённый дубль без ссылки и действий."""
    await open_desk(portal_hotel)
    case = await complain(portal_hotel)
    await submit_login(client, portal_hotel.login)
    await act(client, case.id, "update", {"severity": "serious"})

    closed = queue_card((await client.get(f"{QUEUE}?tab=closed")).text, case.number)
    opened = queue_card((await client.get(QUEUE)).text, case.number)
    assert "Отменена" in closed and "Открыть дело" not in closed and "data-action=" not in closed
    assert "вместо неё пришла срочная" in closed and "откройте дело" not in closed
    assert "Срочно" in opened and "Открыть дело" in opened


async def test_old_card_still_leads_to_the_case_until_the_urgent_one_is_made(
    client: AsyncClient,
    second_client: AsyncClient,
    portal_hotel: PortalHotel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Срочная не завелась: прежняя в очереди одна, и «пришла срочная» было бы неправдой."""
    await open_desk(portal_hotel)
    case = await complain(portal_hotel)
    await submit_login(client, portal_hotel.login)
    await enter(second_client, portal_hotel, "reception")

    async def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("queue is down")

    with monkeypatch.context() as patch:
        patch.setattr(requests_api, "open_complaint_card", broken)
        failed = await act(client, case.id, "update", {"severity": "serious"})
    assert (failed.status_code, error_code(failed)) == (503, feedback_api.ERR_COMPLAINT_CARD_FAILED)

    for_reader = queue_card((await client.get(QUEUE)).text, case.number)
    assert f'href="{PAGE}/{case.id}">Открыть дело</a>' in for_reader
    for_reception = queue_card((await second_client.get(QUEUE)).text, case.number)
    assert "ждёт службу «Работа с гостями»" in for_reception and str(case.id) not in for_reception
    assert "пришла срочная" not in for_reader + for_reception

    # Повтор доводит смену: срочная в очереди, прежняя закрыта и говорит об этом.
    assert (await act(client, case.id, "update", {"severity": "serious"})).status_code == 200
    assert "Срочно" in queue_card((await client.get(QUEUE)).text, case.number)
    closed = queue_card((await client.get(f"{QUEUE}?tab=closed")).text, case.number)
    assert "вместо неё пришла срочная" in closed


async def test_maid_sees_her_record_in_sent_without_words(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await open_desk(portal_hotel)
    await enter(client, portal_hotel, "housekeeping")
    await record(client, wants_person=True)

    card = queue_card((await client.get(f"{QUEUE}?tab=sent")).text, 1)
    assert "ждёт службу «Работа с гостями»" in card and CALL not in card
    assert WORDS not in card and "/complaints/" not in card


async def test_ordinary_request_keeps_its_actions(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await open_desk(portal_hotel)
    await complain(portal_hotel)
    await _make_request(portal_hotel.tenant_id, "TOWELS-305", category_key="housekeeping")
    await submit_login(client, portal_hotel.login)
    html = (await client.get(QUEUE)).text
    assert html.count('data-action="claim"') == 2  # строка и панель одной обычной заявки
    assert (await client.get(HOME)).text.count("data-claim=") == 1


async def test_day_summary_counts_cases_not_cards(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Ставшая серьёзной получает вторую карточку: «Создано» — 2, а жалоба одна."""
    await open_desk(portal_hotel)
    await submit_login(client, portal_hotel.login)
    case = await complain(portal_hotel)
    await act(client, case.id, "update", {"severity": "serious"})
    done = await complain(portal_hotel)
    await act(client, done.id, "resolve", {"measures": "м", "outcome": "и"})
    mistaken = await complain(portal_hotel)
    await act(client, mistaken.id, "cancel", {"reason": "mistake"})

    html = (await client.get(SUMMARY_PAGE)).text
    assert "жалоба гостя 4" in html
    assert "новых 2 · не закрыто 1" in html and f'href="{PAGE}"' in html
    # Вчера дел не заводили, а «не закрыто» — всегда про сейчас.
    assert "новых 0 · не закрыто 1" in (await client.get(f"{SUMMARY_PAGE}?day=yesterday")).text


async def test_summary_tile_is_for_readers_only(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await open_desk(portal_hotel)
    await complain(portal_hotel)
    tile = "новых 1 · не закрыто 1"
    await enter(client, portal_hotel, SERVICE_KEY, role=StaffRole.SENIOR)
    assert tile in (await client.get(SUMMARY_PAGE)).text
    for service in ("reception", "housekeeping"):
        await enter(client, portal_hotel, service, role=StaffRole.SENIOR)
        page = await client.get(SUMMARY_PAGE)
        assert page.status_code == 200 and "не закрыто" not in page.text


async def test_queue_actions_on_the_card_are_still_refused(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await open_desk(portal_hotel)
    case = await complain(portal_hotel)
    await submit_login(client, portal_hotel.login)
    response = await client.post(
        f"{HOME}/api/requests/{case.card_request_id}/claim",
        json={},
        headers={"Origin": "https://test"},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == requests_api.ERR_REQUESTS_COMPLAINT_CARD
