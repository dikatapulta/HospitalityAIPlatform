"""Знак отеля в кабинете, иконка приложения и фон на телефоне (spec 0115, #1787, #1793).

Знака нет — буква, общие иконка и манифест. Загружен — картинка в шапке и на входе, свой
манифест и apple-touch-icon на страницах отеля, а на сервере одного отеля — и на общем входе.
Картинки и манифест — без сессии, но только те файлы, что стоят знаком сейчас.
"""

# ruff: noqa: F811

from __future__ import annotations

import io
import re
import uuid

import pytest
from httpx import AsyncClient, Response
from PIL import Image
from sqlalchemy import select

from hospitality.platform import file_sandbox
from hospitality.platform.cabinet_mark import CabinetMark
from hospitality.platform.config import (
    HotelProfile,
    TenantConfig,
    load_tenant_config,
    store_tenant_config,
)
from hospitality.platform.files import (
    FilePurpose,
    UploadedFile,
    read_file,
    store_icons,
    store_upload,
)
from hospitality.platform.models import StaffAction, StaffActionLog, StaffRole, Tenant
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.ports.file_storage import FileStoragePort
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import cabinet_mark
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel, submit_login
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура для pytest)
from tests.test_file_content import make_png
from tests.test_file_icons import make_sign
from tests.test_staff_auth import create_staff_user, unique_login

HOME = f"/staff/{HOTEL_SLUG}"
API = f"{HOME}/api/cabinet-mark"
TEMPLATES = f"{HOME}/memos/templates"
SAME_ORIGIN = {"origin": "https://test"}
GENERAL_MANIFEST = 'rel="manifest" href="/staff/static/manifest.webmanifest?v='


@pytest.fixture
async def hotel(portal_hotel: PortalHotel) -> PortalHotel:
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            portal_hotel.tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                memos_enabled=True,
            ),
        )
    return portal_hotel


async def _mark(hotel: PortalHotel) -> CabinetMark:
    async with platform_session_scope() as session:
        return (await load_tenant_config(session, hotel.tenant_id)).cabinet_mark


async def _upload(client: AsyncClient, data: bytes) -> Response:
    return await client.post(
        f"{API}/sign", files={"sign": ("sign.png", data, "image/png")}, headers=SAME_ORIGIN
    )


async def _save(client: AsyncClient, background: str, app_name: str) -> Response:
    return await client.post(
        API, json={"background": background, "app_name": app_name}, headers=SAME_ORIGIN
    )


async def _files(hotel: PortalHotel) -> set[uuid.UUID]:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            return set(await session.scalars(select(UploadedFile.id)))


def _href(page: str, rel: str) -> str:
    match = re.search(rf'<link rel="{rel}" href="([^"]+)"', page)
    assert match is not None
    return match.group(1)


async def test_without_a_sign_pages_stay_general(client: AsyncClient, hotel: PortalHotel) -> None:
    login = (await client.get(f"{HOME}/login")).text
    await submit_login(client, hotel.login)
    for page in (login, (await client.get(HOME)).text):
        assert GENERAL_MANIFEST in page and "apple-mobile-web-app-title" not in page
        assert "app-brand-sign" not in page and 'class="app-brand-mark"' in page
    card = (await client.get(TEMPLATES)).text
    assert "Знак отеля в кабинете" in card and "Загрузить" in card
    assert "data-mark-remove" not in card


async def test_sign_reaches_header_login_and_home_screen(
    client: AsyncClient, hotel: PortalHotel, fake_file_storage: FileStoragePort
) -> None:
    await submit_login(client, hotel.login)
    assert (await _upload(client, make_sign((200, 200)))).status_code == 200
    assert (await _save(client, "white", "  Отель А ")).status_code == 200
    mark = await _mark(hotel)
    assert mark.icons is not None and mark.app_name == "Отель А"
    sign_url = f"{HOME}/mark/{mark.icons.small}"

    page = (await client.get(HOME)).text
    # Телефон и боковое меню — оба со знаком, буквы нет.
    assert page.count(f'<img src="{sign_url}"') == 2 and 'class="app-brand-mark"' not in page
    client.cookies.clear()
    # Вход отеля, вход суперадмина и — отель на сервере один — общий вход по коду отеля.
    for address in (f"{HOME}/login", f"{HOME}/superadmin", "/staff/login", "/staff/login?hotel=no"):
        anonymous = (await client.get(address)).text
        assert f'<img src="{sign_url}"' in anonymous, address
        assert _href(anonymous, "manifest") == _href(page, "manifest"), address
        assert _href(anonymous, "apple-touch-icon") == f"{HOME}/mark/{mark.icons.apple}", address
        assert '<meta name="apple-mobile-web-app-title" content="Отель А">' in anonymous, address

    # Браузер берёт манифест и картинки без cookie.
    response = await client.get(_href(page, "manifest"))
    assert response.headers["content-type"].startswith("application/manifest+json")
    assert response.headers["cache-control"] == "public, max-age=31536000, immutable"
    manifest = response.json()
    assert (manifest["short_name"], manifest["name"]) == ("Отель А", "Отель А — кабинет персонала")
    # Прежний `id`: у кого кабинет уже стоит, получает обновление, а не второе приложение.
    assert (manifest["id"], manifest["start_url"], manifest["scope"]) == ("/staff/",) * 3
    assert [(i["sizes"], i["purpose"]) for i in manifest["icons"]] == [
        ("192x192", "any"),
        ("512x512", "any"),
        ("512x512", "maskable"),
    ]
    sources = [icon["src"] for icon in manifest["icons"]]
    for src, side in zip(
        [_href(page, "apple-touch-icon"), *sources], (180, 192, 512, 512), strict=True
    ):
        image = await client.get(src)
        assert image.status_code == 200 and image.headers["content-type"] == "image/png"
        assert image.headers["cache-control"] == "public, max-age=31536000, immutable"
        picture = Image.open(io.BytesIO(image.content))
        assert picture.size == (side, side) and picture.getpixel((0, 0)) == (255, 255, 255)
    stale = await client.get(f"{HOME}/manifest.webmanifest?v=00000000")
    assert stale.status_code == 200 and stale.headers["cache-control"] == "no-store"


async def test_replace_repaint_and_remove_leave_no_files(
    client: AsyncClient, hotel: PortalHotel, fake_file_storage: FileStoragePort
) -> None:
    await submit_login(client, hotel.login)
    await _upload(client, make_sign((200, 200)))
    first = await _mark(hotel)
    assert await _files(hotel) == set(first.file_ids) and len(first.file_ids) == 5

    # Другой фон — иконки собраны заново из того же знака, прежние удалены.
    assert (await _save(client, "navy", "")).status_code == 200
    second = await _mark(hotel)
    assert second.sign_file_id == first.sign_file_id and second.icons != first.icons
    assert await _files(hotel) == set(second.file_ids)
    assert second.icons is not None and first.icons is not None
    icon = await client.get(f"{HOME}/mark/{second.icons.apple}")
    assert Image.open(io.BytesIO(icon.content)).getpixel((0, 0)) == (12, 22, 37)
    assert (await client.get(f"{HOME}/mark/{first.icons.apple}")).status_code == 404

    # Только подпись — картинки те же.
    assert (await _save(client, "navy", "Отель")).status_code == 200
    assert (await _mark(hotel)).icons == second.icons

    assert (await _upload(client, make_sign((300, 60)))).status_code == 200
    third = await _mark(hotel)
    assert third.background == "navy" and third.app_name == "Отель"
    assert await _files(hotel) == set(third.file_ids) and third.icons != second.icons

    removed = await client.post(f"{API}/remove", json={}, headers=SAME_ORIGIN)
    assert removed.status_code == 200 and await _files(hotel) == set()
    page = (await client.get(HOME)).text
    # Подпись осталась, картинка — общая.
    assert 'content="Отель"' in page and 'class="app-brand-mark"' in page
    assert _href(page, "apple-touch-icon").startswith("/staff/static/apple-touch-icon.png?v=")
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            actions = list(await session.scalars(select(StaffActionLog.action)))
    assert actions.count(StaffAction.CABINET_MARK_CHANGED) == 5


async def test_failed_icons_keep_the_previous_sign(
    client: AsyncClient,
    hotel: PortalHotel,
    fake_file_storage: FileStoragePort,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await submit_login(client, hotel.login)
    await _upload(client, make_sign((200, 200)))
    before = await _mark(hotel)

    async def broken(sign: bytes, background: str) -> dict[str, bytes]:
        raise file_sandbox.SandboxFailedError("no child")

    monkeypatch.setattr("hospitality.platform.files.render_icons_isolated", broken)
    refused = await _upload(client, make_sign((100, 100)))
    assert refused.status_code == 503 and refused.json()["error"]["code"] == "ERR-FILES-006"
    assert (await _save(client, "sky", "")).status_code == 503
    assert await _mark(hotel) == before and await _files(hotel) == set(before.file_ids)


async def test_concurrent_change_is_refused_without_orphan_files(
    client: AsyncClient,
    hotel: PortalHotel,
    fake_file_storage: FileStoragePort,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Пока собирались иконки, подпись сменил другой менеджер: его правка стоит, наша — отказ."""
    await submit_login(client, hotel.login)

    async def while_other_manager_saves(
        sign_file_id: uuid.UUID, background: str, *, uploaded_by_user_id: uuid.UUID | None = None
    ) -> dict[str, uuid.UUID]:
        assert (await _save(client, "white", "Чужая")).status_code == 200
        return await store_icons(sign_file_id, background, uploaded_by_user_id=uploaded_by_user_id)

    monkeypatch.setattr(cabinet_mark, "store_icons", while_other_manager_saves)
    assert (await _upload(client, make_sign((200, 200)))).status_code == 409
    assert await _mark(hotel) == CabinetMark(app_name="Чужая")
    assert await _files(hotel) == set()


async def test_only_current_mark_files_are_public(
    client: AsyncClient, hotel: PortalHotel, fake_file_storage: FileStoragePort
) -> None:
    """Адрес без сессии отдаёт знак, а не любой файл отеля по id."""
    with tenant_context(hotel.tenant_id):
        photo = await store_upload(FilePurpose.REQUEST_PHOTO, make_png(), "room.png")
    foreign = await client.get(f"{HOME}/mark/{photo.id}")
    assert foreign.status_code == 404 and foreign.json()["error"]["code"] == "ERR-FILES-004"
    assert (await client.get(f"/staff/no-such-hotel/mark/{photo.id}")).status_code == 404
    assert (await client.get("/staff/no-such-hotel/manifest.webmanifest")).status_code == 404


async def test_several_hotels_keep_the_common_entry_general(
    client: AsyncClient, hotel: PortalHotel, fake_file_storage: FileStoragePort
) -> None:
    await submit_login(client, hotel.login)
    await _upload(client, make_sign((200, 200)))
    async with platform_session_scope() as session:
        session.add(Tenant(slug="other-hotel", name="Другой"))
    client.cookies.clear()
    common = (await client.get("/staff/login")).text
    assert GENERAL_MANIFEST in common and "app-brand-sign" not in common
    other = (await client.get("/staff/other-hotel/login")).text
    assert GENERAL_MANIFEST in other and "app-brand-sign" not in other
    assert "app-brand-sign" in (await client.get(f"{HOME}/login")).text


async def test_rights_and_refusals(
    client: AsyncClient, hotel: PortalHotel, fake_file_storage: FileStoragePort
) -> None:
    assert (await _upload(client, make_png())).status_code == 401
    login = unique_login()
    await create_staff_user(login, tenant_id=hotel.tenant_id, role=StaffRole.SENIOR)
    await submit_login(client, login)
    assert (await _upload(client, make_png())).status_code == 403
    assert (await _save(client, "white", "Отель")).status_code == 403
    client.cookies.clear()

    await submit_login(client, hotel.login)
    bad = await _upload(client, b"<svg xmlns='http://www.w3.org/2000/svg'/>")
    assert bad.status_code == 415 and bad.json()["error"]["code"] == "ERR-FILES-002"
    no_origin = await client.post(f"{API}/sign", files={"sign": ("l.png", make_png(), "image/png")})
    assert no_origin.status_code == 403
    for background, app_name in (("red", ""), ("white", "x" * 13), ("white", "a\nb")):
        assert (await _save(client, background, app_name)).status_code == 422
    assert await _mark(hotel) == CabinetMark() and await _files(hotel) == set()


async def test_app_name_is_escaped(client: AsyncClient, hotel: PortalHotel) -> None:
    await submit_login(client, hotel.login)
    assert (await _save(client, "white", '"><b>A&B')).status_code == 200
    page = (await client.get(HOME)).text
    assert "<b>A&B" not in page and "&lt;b&gt;A&amp;B" in page
    manifest = (await client.get(_href(page, "manifest"))).json()
    assert manifest["short_name"] == '"><b>A&B'


async def test_mark_survives_reading_by_id(
    client: AsyncClient, hotel: PortalHotel, fake_file_storage: FileStoragePort
) -> None:
    """Исходник знака хранится картинкой узла файлов: из него собирают иконки другого фона."""
    await submit_login(client, hotel.login)
    await _upload(client, make_sign((1800, 900), canvas=(2000, 1000)))
    mark = await _mark(hotel)
    assert mark.sign_file_id is not None
    with tenant_context(hotel.tenant_id):
        stored = await read_file(mark.sign_file_id)
    assert stored.meta.content_type == "image/webp"
    assert max(Image.open(io.BytesIO(stored.data)).size) == 1024
    with tenant_context(hotel.tenant_id), pytest.raises(AppError):
        await read_file(uuid.uuid4())


async def _save_phone_background(client: AsyncClient, background: str) -> Response:
    return await client.post(
        f"{API}/phone-background", json={"background": background}, headers=SAME_ORIGIN
    )


async def test_phone_background_reaches_hotel_pages_and_login(
    client: AsyncClient, hotel: PortalHotel, fake_file_storage: FileStoragePort
) -> None:
    """§8: умолчание — «Узор», страницы прежние; «Алматы» — на страницах отеля и на входе."""
    chosen = '<html lang="ru" data-phone-background="almaty">'
    await submit_login(client, hotel.login)
    card = (await client.get(TEMPLATES)).text
    assert '<html lang="ru">' in card and 'value="pattern" checked' in card

    for _ in range(2):  # тот же выбор ещё раз — не изменение: строка журнала одна
        assert (await _save_phone_background(client, "almaty")).status_code == 200
    assert (await _upload(client, make_sign((200, 200)))).status_code == 200
    page = (await client.get(TEMPLATES)).text
    assert chosen in page and 'value="almaty" checked' in page
    client.cookies.clear()
    for address in (f"{HOME}/login", f"{HOME}/superadmin", "/staff/login"):
        assert chosen in (await client.get(address)).text, address

    await submit_login(client, hotel.login)
    assert (await _save_phone_background(client, "pattern")).status_code == 200
    assert '<html lang="ru">' in (await client.get(HOME)).text
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            actions = list(await session.scalars(select(StaffActionLog.action)))
    assert actions.count(StaffAction.CABINET_PHONE_BACKGROUND_CHANGED) == 2


async def test_phone_background_alone_keeps_the_general_icon(
    client: AsyncClient, hotel: PortalHotel
) -> None:
    """Знака нет, фон выбран: буква, общая иконка и общая подпись на месте."""
    await submit_login(client, hotel.login)
    await _save_phone_background(client, "almaty")
    page = (await client.get(HOME)).text
    assert 'class="app-brand-mark"' in page and "app-brand-sign" not in page
    assert _href(page, "apple-touch-icon").startswith("/staff/static/apple-touch-icon.png?v=")
    manifest = (await client.get(_href(page, "manifest"))).json()
    general = (await client.get("/staff/static/manifest.webmanifest")).json()
    assert manifest == general


async def test_phone_background_rights_and_refusals(
    client: AsyncClient, hotel: PortalHotel
) -> None:
    assert (await _save_phone_background(client, "almaty")).status_code == 401
    login = unique_login()
    await create_staff_user(login, tenant_id=hotel.tenant_id, role=StaffRole.SENIOR)
    await submit_login(client, login)
    assert (await _save_phone_background(client, "almaty")).status_code == 403
    client.cookies.clear()
    await submit_login(client, hotel.login)
    assert (await _save_phone_background(client, "beach")).status_code == 422
    foreign = await client.post(f"{API}/phone-background", json={"background": "almaty"})
    assert foreign.status_code == 403
    assert '<html lang="ru">' in (await client.get(HOME)).text
