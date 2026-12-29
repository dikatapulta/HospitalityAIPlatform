"""Логин виден в кабинете (#1816): свой — в меню профиля и в «Ещё», чужие — в строке
и карточке «Сотрудников» (подпись «Логин» и «Скопировать»). Права прежние: чужие
логины видит только тот, кому открыта страница «Сотрудники». Кнопка «Скопировать» —
team_list.js; здесь — разметка, на которую он опирается.
"""

from __future__ import annotations

import re

from httpx import AsyncClient

from hospitality.platform.models import StaffRole
from hospitality.platform.staff_invites import create_invite
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel, submit_login
from tests.test_staff_auth import RECEPTION, create_staff_user

HOME = f"/staff/{HOTEL_SLUG}"
TEAM_PAGE = f"/staff/{HOTEL_SLUG}/team"


def _side_profile(page: str) -> str:
    match = re.search(r'<button type="button" class="app-profile".*?</button>', page, re.S)
    assert match is not None, "no profile button"
    return match.group(0)


def _more_head(page: str) -> str:
    match = re.search(r'<header class="app-sheet-head">.*?</header>', page, re.S)
    assert match is not None, "no «Ещё» sheet"
    return match.group(0)


async def test_staff_sees_own_login_and_no_one_elses(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await create_staff_user(
        "AIGUL12CHARS",
        tenant_id=portal_hotel.tenant_id,
        role=StaffRole.STAFF,
        service_keys=RECEPTION,
        display_name="Айгуль Сапарова",
    )
    await submit_login(client, "AIGUL12CHARS")

    page = (await client.get(HOME)).text

    own = '<span class="app-user-login">Логин: AIGUL12CHARS</span>'
    assert own in _side_profile(page)
    assert own in _more_head(page)
    assert "логин AIGUL12CHARS. Тема" in _side_profile(page)  # и в имени кнопки для чтеца
    assert portal_hotel.login not in page  # логин менеджера рядовому не показан
    assert "data-login-copy" not in page


async def test_team_shows_login_in_row_and_labelled_card(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    member = await create_staff_user(
        "AIGU", tenant_id=portal_hotel.tenant_id, role=StaffRole.STAFF, display_name="Айгуль"
    )
    invite = await create_invite(
        portal_hotel.tenant_id, StaffRole.STAFF, "Дана", "DANA", invited_by=portal_hotel.user_id
    )
    await submit_login(client, portal_hotel.login)

    page = (await client.get(TEAM_PAGE)).text

    opener = page.index(f'data-card-open="member-{member}"')
    row = page[page.rindex("data-team-row", 0, opener) : opener]
    assert '<span class="team-row-login">логин AIGU</span>' in row
    invite_opener = page.index(f'data-card-open="invite-{invite.invite_id}"')
    invite_row = page[page.rindex("data-team-row", 0, invite_opener) : invite_opener]
    assert '<span class="team-row-login">логин DANA</span>' in invite_row
    for card_id, login in ((f"member-{member}", "AIGU"), (f"invite-{invite.invite_id}", "DANA")):
        card = page[page.index(f'id="{card_id}"') :]
        line = card[card.index('<div class="team-login-line">') :]
        line = line[: line.index("</div>")]
        assert '<span class="team-login-label">Логин</span>' in line
        assert f'data-known-login="{login}">{login}</span>' in line  # подсказка «списком»
        assert f'data-login-copy="{login}"' in line and ">Скопировать</button>" in line
    # Свой логин менеджера — в меню профиля и на этой странице.
    assert f"Логин: {portal_hotel.login}" in _side_profile(page)
