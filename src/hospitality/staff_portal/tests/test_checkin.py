"""Страница заселения и JSON-действия карточки Stay (spec 0033 §6/§10, PR E).

Смоук страницы (аутентифицированность, роли, форма, карточка) + действия:
заселение с guests_count и выездом «12:00 по поясу отеля → UTC», QR ссылки
привязки до выезда и печатный листок гостю, перевыпуск кода и QR,
переселение/продление/выезд, счётчик привязок, CSRF-контракт JSON-действий.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
from httpx import AsyncClient

from hospitality.modules.guests import api as guests_api
from hospitality.platform.models import StaffRole
from hospitality.shared.config import get_settings
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import browser, checkin
from hospitality.staff_portal.rendering import STATIC_ASSETS
from hospitality.staff_portal.tests.conftest import (
    HOTEL_SLUG,
    PortalHotel,
    store_hotel_config,
    submit_login,
)
from tests.conftest import FakeRateLimitRedis
from tests.test_staff_auth import RECEPTION, create_staff_user, unique_login

SAME_ORIGIN = {"origin": "https://test"}
CHECKIN_PAGE = f"/staff/{HOTEL_SLUG}/checkin"
STAYS_API = f"/staff/{HOTEL_SLUG}/api/stays"
HOTEL_ZONE = ZoneInfo("Asia/Almaty")

# Код заселения — 6 цифр в показе «482-913» (Ф-2, spec 0033 §11).
CODE_PATTERN = re.compile(r"\b\d{3}-\d{3}\b")


def _token_from(bind_url: str) -> str:
    return bind_url.rsplit("/b/", 1)[1]


def _bind(token: str) -> guests_api.GuestSessionBind:
    return guests_api.GuestSessionBind(
        bind_token=token, identity_external_id=str(uuid.uuid4()), consent_version="v1"
    )


async def _submit_checkin(
    client: AsyncClient, room: str, *, nights: str = "1", guests: str = "1", guests_custom: str = ""
) -> httpx.Response:
    return await client.post(
        CHECKIN_PAGE,
        data={"room": room, "nights": nights, "guests": guests, "guests_custom": guests_custom},
    )


async def _checked_in_stay(client: AsyncClient, portal_hotel: PortalHotel) -> guests_api.StayRead:
    """Заселить комнату 101 через страницу и вернуть Stay из БД."""
    response = await _submit_checkin(client, "101")
    assert response.status_code == 200
    with tenant_context(portal_hotel.tenant_id):
        stay = await guests_api.find_active_stay("101")
    assert stay is not None
    return stay


async def test_checkin_requires_session_and_role(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Без сессии — логин; роль staff — «нет доступа» (мини-матрица §3.2)."""
    response = await client.get(CHECKIN_PAGE)
    assert response.status_code == 303
    login = browser.hotel_login_path("demo-hotel", next_path=CHECKIN_PAGE)  # назад после входа
    assert response.headers["location"] == login

    staff_login = unique_login()
    await create_staff_user(staff_login, tenant_id=portal_hotel.tenant_id, role=StaffRole.STAFF)
    await submit_login(client, staff_login)
    forbidden = await client.get(CHECKIN_PAGE)
    assert forbidden.status_code == 403
    assert "Нет доступа" in forbidden.text


async def test_checkin_form_renders_for_receptionist(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    staff_login = unique_login()
    await create_staff_user(
        staff_login, tenant_id=portal_hotel.tenant_id, role=StaffRole.STAFF, service_keys=RECEPTION
    )
    await submit_login(client, staff_login)
    response = await client.get(CHECKIN_PAGE)
    assert response.status_code == 200
    assert "Заселить" in response.text
    assert 'name="room"' in response.text
    assert 'name="nights"' in response.text
    # Гости: кнопки 1–4 и поле «другое» (#227), «3+» больше нет.
    assert 'name="guests" value="4"' in response.text
    assert 'name="guests_custom"' in response.text
    assert "3+" not in response.text
    assert "/staff/static/checkin.js" in response.text


def test_parse_checkin_form_guests_custom_wins_and_is_bounded() -> None:
    """«Другое» число гостей побеждает кнопку; опечатка выше потолка — отказ (#227)."""
    form = checkin.parse_checkin_form("101", "1", "", "2", " 6 ")
    assert form.guests_count == 6
    assert checkin.parse_checkin_form("101", "1", "", "4").guests_count == 4
    for bad in ("0", "21", "пять"):
        with pytest.raises(checkin.CheckinFormError, match="Число гостей"):
            checkin.parse_checkin_form("101", "1", "", "1", bad)
    with pytest.raises(checkin.CheckinFormError, match="кнопкой"):
        checkin.parse_checkin_form("101", "1", "", "5")


def test_parse_checkin_form_rejects_slash_in_room() -> None:
    """«/» в номере ломает адрес чата комнаты (#359): отказ под полем номера."""
    with pytest.raises(checkin.CheckinFormError, match="без знака «/»") as error:
        checkin.parse_checkin_form(" 2/1 ", "1", "", "1")
    assert error.value.field == "room"
    # «Переселить» отказывает тем же текстом до запроса — checkin.js.
    script = Path(checkin.__file__).parent / "static" / "checkin.js"
    assert f'"{checkin.ROOM_NUMBER_SLASH_MESSAGE}"' in script.read_text(encoding="utf-8")


async def test_checkin_form_error_is_under_its_field_and_keeps_input(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Ошибка формы — под своим полем, введённое не стирается (кабинет v3, #641)."""
    await submit_login(client, portal_hotel.login)
    response = await client.post(
        CHECKIN_PAGE,
        data={"room": "305", "nights": "2", "nights_custom": "200", "guests": "3"},
    )
    assert response.status_code == 422
    page = response.text
    assert re.search(r'id="nights_custom"[^>]*aria-invalid="true"', page)
    assert (
        '<p class="field-error" id="nights-error" role="alert">Число ночей — от 1 до 90.</p>'
        in page
    )
    assert 'id="room-error"' not in page
    assert 'value="305"' in page
    assert re.search(r'id="nights_custom"[^>]*value="200"', page)
    assert re.search(r'name="guests" value="3"\s*checked', page)

    empty = await client.post(CHECKIN_PAGE, data={"room": " "})
    assert empty.status_code == 422
    assert '<p class="field-error" id="room-error" role="alert">Укажите номер комнаты' in empty.text


async def test_checkin_creates_stay_with_code_qr_and_hotel_noon(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Заселение: код цифрами один раз, QR bind-ссылки, guests_count и
    check_out = заезд + ночи, 12:00 по поясу отеля → UTC (Q3)."""
    await store_hotel_config(portal_hotel.tenant_id)
    await submit_login(client, portal_hotel.login)
    response = await _submit_checkin(client, "305", nights="2", guests="3", guests_custom="5")
    assert response.status_code == 200
    assert CODE_PATTERN.search(response.text), "код заселения не показан"
    assert "<svg" in response.text  # QR серверным SVG (segno)
    # Белая подложка внутри картинки: без неё QR не сканируется в тёмной теме.
    assert 'fill="#fff"' in response.text
    assert "Выселить" in response.text
    # QR — ссылка привязки до выезда, им же печатается листок гостю (#354).
    assert "QR действует до выезда" in response.text
    assert "Распечатать QR и код" in response.text

    with tenant_context(portal_hotel.tenant_id):
        stay = await guests_api.find_active_stay("305")
    assert stay is not None
    assert stay.guests_count == 5  # семья из пяти — не «3+» (#227)
    expected_local = datetime.now(tz=HOTEL_ZONE).date() + timedelta(days=2)
    assert stay.check_out_at == datetime.combine(
        expected_local, time(12), tzinfo=HOTEL_ZONE
    ).astimezone(UTC)


async def test_checkin_uses_hotel_checkout_hour_from_config(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Расчётный час — из конфига отеля (spec 0058 §3): форма его называет, Stay его получает."""
    await store_hotel_config(portal_hotel.tenant_id, checkout_hour=11)
    await submit_login(client, portal_hotel.login)

    form = await client.get(CHECKIN_PAGE)
    assert "выезд в 11:00 по времени отеля" in form.text

    response = await _submit_checkin(client, "305", nights="1")
    assert response.status_code == 200
    with tenant_context(portal_hotel.tenant_id):
        stay = await guests_api.find_active_stay("305")
    assert stay is not None
    expected_local = datetime.now(tz=HOTEL_ZONE).date() + timedelta(days=1)
    assert stay.check_out_at == datetime.combine(
        expected_local, time(11), tzinfo=HOTEL_ZONE
    ).astimezone(UTC)


async def test_checkin_occupied_room_shows_existing_card(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Повторный submit (refresh) — не дубль: карточка занятой комнаты."""
    await submit_login(client, portal_hotel.login)
    await _checked_in_stay(client, portal_hotel)
    repeat = await _submit_checkin(client, "101")
    assert repeat.status_code == 409
    assert "уже заселена" in repeat.text
    assert "Выселить" in repeat.text  # карточка, а не форма
    with tenant_context(portal_hotel.tenant_id):
        stays = await guests_api.list_active_stays()
    assert len(stays) == 1


async def test_checkin_search_finds_card_or_offers_form(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await submit_login(client, portal_hotel.login)
    await _checked_in_stay(client, portal_hotel)

    occupied = await client.get(CHECKIN_PAGE, params={"room": "101"})
    assert occupied.status_code == 200
    assert "Комната 101" in occupied.text
    assert "Выселить" in occupied.text

    free = await client.get(CHECKIN_PAGE, params={"room": "999"})
    assert free.status_code == 200
    assert "свободна" in free.text
    assert "Заселить" in free.text


async def test_reopened_card_waits_for_guest_only_until_first_connection(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """«ждём гостя…» — пока подключений ноль; после — только счётчик (#1691)."""
    await submit_login(client, portal_hotel.login)
    stay = await _checked_in_stay(client, portal_hotel)
    fresh = (await client.get(CHECKIN_PAGE, params={"room": "101"})).text
    assert "Подключений: <span data-bindings-count>0</span> — ждём гостя…" in fresh

    with tenant_context(portal_hotel.tenant_id):
        token = await guests_api.issue_bind_link(stay.id)
        assert await guests_api.start_guest_session_by_bind_link(_bind(token)) is not None
    reopened = (await client.get(CHECKIN_PAGE, params={"room": "101"})).text
    assert "Подключений: <span data-bindings-count>1</span></p>" in reopened
    assert "ждём гостя" not in reopened


def test_room_chat_url_encodes_free_form_room() -> None:
    """Содержимое комнатного QR — /g/{slug}/{room}; комната — свободный ввод."""
    assert checkin.room_chat_url(HOTEL_SLUG, "305").endswith(f"/g/{HOTEL_SLUG}/305")
    assert checkin.room_chat_url(HOTEL_SLUG, "2/A 1").endswith(f"/g/{HOTEL_SLUG}/2%2FA%201")


async def test_stay_card_print_slip_has_bind_qr_and_code(
    client: AsyncClient, portal_hotel: PortalHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Печатный листок гостю: QR — та же ссылка привязки, что на экране (#354:
    живёт до выезда), и код сразу после заселения. Карточка по поиску не знает
    ни токена, ни кода (в БД хэши): QR листку выпустит кнопка печати, строка
    кода печатается линией под ручку."""
    issued: list[str] = []
    issue_bind_link = guests_api.issue_bind_link

    async def spy(stay_id: uuid.UUID) -> str:
        token = await issue_bind_link(stay_id)
        issued.append(token)
        return token

    monkeypatch.setattr(guests_api, "issue_bind_link", spy)
    await submit_login(client, portal_hotel.login)
    response = await _submit_checkin(client, "305")
    assert response.status_code == 200
    assert 'data-action="print"' in response.text
    bind_qr = checkin.qr_svg(checkin.bind_link_url(HOTEL_SLUG, issued[0]))
    assert "viewBox=" in bind_qr  # размер задаёт CSS: 28 мм на листке
    screen, slip = response.text.split("data-print-slip", 1)
    assert bind_qr in screen
    assert '<p class="print-head">Room 305</p>' in slip
    assert "Консьерж" not in slip
    assert '<p class="print-code-line">Code <span' in slip
    assert "Код" not in slip
    assert f"data-print-qr>{bind_qr}</div>" in slip
    code = CODE_PATTERN.search(response.text)
    assert code is not None
    assert f"data-print-code>{code.group()}</span>" in slip

    found = await client.get(CHECKIN_PAGE, params={"room": "305"})
    assert "data-print-qr></div>" in found.text
    assert "data-print-code></span>" in found.text
    # Пустой код не повод перевыпускать: перевыпуск гасит листок в номере.
    assert "печатайте без него: по QR гость войдёт и так" in found.text
    assert "перевыпустите его" not in found.text


def test_print_slip_is_one_page_with_big_room_number() -> None:
    """#869: именованная страница `slip` — у body, а не у листка (на листке Chrome
    рвал поток перед ним и печатал пустую первую страницу), и номер комнаты на
    листке не мельче строки кода. Сам вид бумаги — снимком печати в PR."""
    css = str(STATIC_ASSETS["styles.css"].content)
    assert "body:has(.print-slip) { page: slip; }" in css
    assert not re.search(r"\.print-slip\s*\{[^}]*\bpage\s*:", css)
    head = re.search(r"\.print-head \{ font-size: (\d+)pt", css)
    code = re.search(r"\.print-code-line \{ font-size: (\d+)pt", css)
    assert head is not None and code is not None
    assert int(head.group(1)) >= int(code.group(1))


async def test_bind_link_action_returns_qr_and_respects_csrf(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await submit_login(client, portal_hotel.login)
    stay = await _checked_in_stay(client, portal_hotel)

    issued = await client.post(f"{STAYS_API}/{stay.id}/bind-link", json={}, headers=SAME_ORIGIN)
    assert issued.status_code == 200
    body = issued.json()
    assert f"/w/{HOTEL_SLUG}/b/" in body["bind_url"]
    assert body["qr_svg"].startswith("<svg")
    assert 'fill="#fff"' in body["qr_svg"]  # подложка едет и в перевыпущенном QR
    assert body["qr_svg"] == checkin.qr_svg(body["bind_url"])
    # Ссылка многоразова: одним листком входит вся семья.
    with tenant_context(portal_hotel.tenant_id):
        for _ in range(2):
            assert await guests_api.start_guest_session_by_bind_link(
                _bind(_token_from(body["bind_url"]))
            )

    # CSRF-щит: без Origin (канон ERR-AUTH-009).
    rejected = await client.post(f"{STAYS_API}/{stay.id}/bind-link", json={})
    assert rejected.status_code == 403
    assert rejected.json()["error"]["code"] == "ERR-AUTH-009"


async def test_reissue_returns_new_code_and_qr_and_kills_old_qr(
    client: AsyncClient, portal_hotel: PortalHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """«Гость потерял листок»: новый код и новый QR одним нажатием, старый QR
    с потерянной бумаги мёртв, а новый впускает гостя (#354). Токен нового QR
    перехватывается на выпуске: выпусти кабинет ссылку до перевыпуска кода, тот
    погасил бы её, и на экран и листок ушёл бы мёртвый QR."""
    await submit_login(client, portal_hotel.login)
    stay = await _checked_in_stay(client, portal_hotel)
    issued = await client.post(f"{STAYS_API}/{stay.id}/bind-link", json={}, headers=SAME_ORIGIN)
    lost_token = _token_from(issued.json()["bind_url"])

    tokens: list[str] = []
    issue_bind_link = guests_api.issue_bind_link

    async def spy(stay_id: uuid.UUID) -> str:
        token = await issue_bind_link(stay_id)
        tokens.append(token)
        return token

    monkeypatch.setattr(guests_api, "issue_bind_link", spy)
    reissued = await client.post(
        f"{STAYS_API}/{stay.id}/reissue-code", json={}, headers=SAME_ORIGIN
    )
    assert reissued.status_code == 200
    body = reissued.json()
    assert CODE_PATTERN.fullmatch(body["access_code"])
    assert len(tokens) == 1
    assert body["qr_svg"] == checkin.qr_svg(checkin.bind_link_url(HOTEL_SLUG, tokens[0]))
    with tenant_context(portal_hotel.tenant_id):
        assert await guests_api.start_guest_session_by_bind_link(_bind(lost_token)) is None
        assert await guests_api.start_guest_session_by_bind_link(_bind(tokens[0])) is not None


async def test_reissue_shares_bind_link_issue_limit(
    client: AsyncClient, portal_hotel: PortalHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Перевыпуск рождает ссылку, поэтому стоит под тем же лимитом (tenant, stay),
    что «Показать QR» (ERR-AUTH-010). Отказ лимита не трогает код: листок гостя
    продолжает работать. Соседний Stay лимит не делит."""
    await submit_login(client, portal_hotel.login)
    stay = await _checked_in_stay(client, portal_hotel)
    with tenant_context(portal_hotel.tenant_id):
        neighbour = await guests_api.check_in(
            guests_api.StayCheckIn(room_number="102", check_out_at=stay.check_out_at)
        )
    # Один инстанс на тест: счётчик обязан копиться между запросами.
    fake_limits = FakeRateLimitRedis()
    monkeypatch.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: fake_limits)
    monkeypatch.setenv("GUEST_BIND_LINK_ISSUE_RATE_LIMIT_ATTEMPTS", "1")
    get_settings.cache_clear()
    try:
        issued = await client.post(f"{STAYS_API}/{stay.id}/bind-link", json={}, headers=SAME_ORIGIN)
        assert issued.status_code == 200
        printed_token = _token_from(issued.json()["bind_url"])

        limited = await client.post(
            f"{STAYS_API}/{stay.id}/reissue-code", json={}, headers=SAME_ORIGIN
        )
        assert limited.status_code == 429
        assert limited.json()["error"]["code"] == "ERR-AUTH-010"
        with tenant_context(portal_hotel.tenant_id):
            assert await guests_api.start_guest_session_by_bind_link(_bind(printed_token))

        other = await client.post(
            f"{STAYS_API}/{neighbour.stay.id}/reissue-code", json={}, headers=SAME_ORIGIN
        )
        assert other.status_code == 200
    finally:
        get_settings.cache_clear()


async def test_stay_actions_move_extend_checkout_and_bindings(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await store_hotel_config(portal_hotel.tenant_id)
    await submit_login(client, portal_hotel.login)
    stay = await _checked_in_stay(client, portal_hotel)
    with tenant_context(portal_hotel.tenant_id):
        await guests_api.check_in(
            guests_api.StayCheckIn(
                room_number="102", check_out_at=stay.check_out_at + timedelta(days=1)
            )
        )

    # Переселение в занятую — дружелюбный 409 кодом домена.
    conflict = await client.post(
        f"{STAYS_API}/{stay.id}/move", json={"room_number": "102"}, headers=SAME_ORIGIN
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "ERR-GUESTS-002"

    # Номер со «/» — отказ схемы (#359); понятный текст раньше показывает checkin.js.
    slash = await client.post(
        f"{STAYS_API}/{stay.id}/move", json={"room_number": "2/1"}, headers=SAME_ORIGIN
    )
    assert slash.status_code == 422

    moved = await client.post(
        f"{STAYS_API}/{stay.id}/move", json={"room_number": "205"}, headers=SAME_ORIGIN
    )
    assert moved.status_code == 200
    assert moved.json()["room_number"] == "205"

    # Продление на 1 ночь — дата в ответе локальная и сдвинута на день.
    before_local = stay.check_out_at.astimezone(HOTEL_ZONE)
    extended = await client.post(
        f"{STAYS_API}/{stay.id}/extend", json={"nights": 1}, headers=SAME_ORIGIN
    )
    assert extended.status_code == 200
    assert extended.json()["check_out_local"] == (before_local + timedelta(days=1)).strftime(
        "%d.%m.%Y %H:%M"
    )

    # Счётчик привязок: 0 → привязка по bind-пути → 1.
    zero = await client.get(f"{STAYS_API}/{stay.id}/bindings")
    assert zero.status_code == 200
    assert zero.json()["count"] == 0
    with tenant_context(portal_hotel.tenant_id):
        token = await guests_api.issue_bind_link(stay.id)
        grant = await guests_api.start_guest_session_by_bind_link(_bind(token))
    assert grant is not None
    one = await client.get(f"{STAYS_API}/{stay.id}/bindings")
    assert one.json()["count"] == 1

    closed = await client.post(f"{STAYS_API}/{stay.id}/checkout", json={}, headers=SAME_ORIGIN)
    assert closed.status_code == 200
    with tenant_context(portal_hotel.tenant_id):
        assert await guests_api.find_active_stay("205") is None


async def test_stay_actions_forbidden_for_staff_role(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Мини-матрица §3.2: роль staff не заселяет и не трогает Stay."""
    await submit_login(client, portal_hotel.login)
    stay = await _checked_in_stay(client, portal_hotel)

    staff_login = unique_login()
    await create_staff_user(staff_login, tenant_id=portal_hotel.tenant_id, role=StaffRole.STAFF)
    await submit_login(client, staff_login)
    actions: tuple[tuple[str, dict[str, str]], ...] = (("bind-link", {}), ("checkout", {}))
    for action, payload in actions:
        response = await client.post(
            f"{STAYS_API}/{stay.id}/{action}", json=payload, headers=SAME_ORIGIN
        )
        assert response.status_code == 403, action
        assert response.json()["error"]["code"] == "ERR-AUTH-003", action
    bindings = await client.get(f"{STAYS_API}/{stay.id}/bindings")
    assert bindings.status_code == 403
