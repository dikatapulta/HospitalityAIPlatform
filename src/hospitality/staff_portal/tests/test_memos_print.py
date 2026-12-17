"""Печатный лист записки — как бумажный (spec 0077 §5.1, §12; #1225).

Лист отправленной записи участнику: шапка с логотипом, поля «Кому / От / Дата / Тема» с
должностью, подписи без рамки на одной строке с именем, «Согласующие» мелко, решение; без
решения — статус, объяснительная — без него. Способ подтверждения печатается (положение о
записках, п. 2.2). Логотип — файл тенанта: грузит менеджер, по адресу отдаётся только
текущий. Должность пишет менеджер в «Сотрудниках», прав она не даёт.
"""

# ruff: noqa: F811

from __future__ import annotations

import io
import re
import uuid
from datetime import UTC, datetime

import pytest
from httpx import AsyncClient, Response
from PIL import Image
from sqlalchemy import select, update

from hospitality.modules.memos import api as memos_api
from hospitality.platform.config import (
    TenantConfig,
    load_tenant_config,
    mutate_tenant_config,
)
from hospitality.platform.files import FilePurpose, read_file, store_upload
from hospitality.platform.guest_chat_look import GuestChatLook
from hospitality.platform.models import StaffRole, Tenant, TenantMembership, User
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.ports.file_storage import FileStoragePort
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import memos_card, memos_print
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.rendering import STATIC_ASSETS
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel, submit_login
from hospitality.staff_portal.tests.test_memos_screens import (
    API,
    HOME,
    MEMOS,
    SAME_ORIGIN,
    TITLE,
    _confirmed,
    _draft,
    _hotel,
    _member,
    _row,
    app,  # noqa: F401  (фикстура для pytest)
    shared_redis,  # noqa: F401  (фикстура для pytest)
    stand,  # noqa: F401  (фикстура для pytest)
)
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура для pytest)
from tests.test_file_content import make_png
from tests.test_staff_auth import PASSWORD, create_staff_user, unique_login
from tests.test_staff_superadmin import create_superadmin

TEAM = f"{HOME}/team"
LOGO_API = f"{API}/logo"


async def _set_title(client: AsyncClient, user_id: uuid.UUID, job_title: str) -> Response:
    return await client.post(
        f"{HOME}/api/team/members/{user_id}/job-title",
        json={"job_title": job_title, "password": PASSWORD},
        headers=SAME_ORIGIN,
    )


async def _stored_title(user_id: uuid.UUID) -> str | None:
    async with platform_session_scope() as session:
        stored: str | None = await session.scalar(
            select(TenantMembership.job_title).where(TenantMembership.user_id == user_id)
        )
        return stored


async def _config(hotel: PortalHotel) -> TenantConfig:
    async with platform_session_scope() as session:
        return await load_tenant_config(session, hotel.tenant_id)


async def _upload(client: AsyncClient, data: bytes) -> Response:
    return await client.post(
        LOGO_API, files={"logo": ("logo.png", data, "image/png")}, headers=SAME_ORIGIN
    )


async def _sheet(client: AsyncClient, memo_id: str) -> str:
    page = await client.get(f"{MEMOS}/{memo_id}/print")
    assert page.status_code == 200, page.text
    return page.text


async def test_print_sheet(stand: dict[str, AsyncClient], portal_hotel: PortalHotel) -> None:
    await _hotel(portal_hotel.tenant_id)
    author, signer, boss, stranger = (
        stand[who] for who in ("author", "signer", "boss", "stranger")
    )
    await _member(author, portal_hotel, "Айгуль Автор")
    signer_id = await _member(signer, portal_hotel, "Дана Подписант")
    boss_id = await _member(boss, portal_hotel, "Ерлан Старший", StaffRole.SENIOR)
    await _member(stranger, portal_hotel, "Посторонний")

    memo_id = await _draft(author, boss_id, [signer_id])
    assert (await author.get(f"{MEMOS}/{memo_id}/print")).status_code == 404  # черновик
    assert f"/{memo_id}/print" not in (await author.get(f"{MEMOS}/{memo_id}")).text

    assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"
    assert await _confirmed(signer, memo_id, {"kind": "sign"}) == "signing"
    assert await _confirmed(boss, memo_id, {"kind": "sign"}) == "approved"

    assert f"/{memo_id}/print" in (await author.get(f"{MEMOS}/{memo_id}")).text
    assert (await stranger.get(f"{MEMOS}/{memo_id}/print")).status_code == 404

    sheet = await _sheet(boss, memo_id)
    for expected in (
        '<h1 class="memo-paper-title">СЛУЖЕБНАЯ ЗАПИСКА № СЗ-',
        # Номер внизу каждой печатной страницы (#1418); «Стр. N из M» — в CSS.
        '<p class="memo-paper-running" aria-hidden="true">Служебная записка № СЗ-',
        "<dt>Кому</dt><dd>Ерлан Старший (Старший службы)</dd>",
        "<dt>От</dt><dd>Айгуль Автор (Сотрудник)</dd>",
        "<dt>Дата</dt>",
        f"<dt>Тема</dt><dd>{TITLE}</dd>",
        "<p>Прошу закупить 40 полотенец.</p><p>К пятнице.</p>",
        "<b>ИНИЦИАТОР:</b> Айгуль Автор",
        "<h2>Согласующие</h2>",
        "<h3>Этап 1</h3>",
        "Дана Подписант<small>Сотрудник</small>",
        "<h3>Этап 2</h3>",
        "Ерлан Старший<small>Старший службы</small>",
        '<p class="memo-paper-status">Статус: Согласовано</p>',
        '<span class="memo-paper-hotel">',
        "Печать / сохранить в PDF",
        "создана и подписана в электронном виде.",
        "запись не является электронным документом с ЭЦП. Распечатано ",
    ):
        assert expected in sheet, expected
    # Подписи троих — рисунком без экранной рамки; способ подтверждения — мелко у каждой.
    assert sheet.count("<polyline") == 3 and 'class="memo-sample"' not in sheet
    assert sheet.count("<small>подтверждено паролем кабинета</small>") == 3
    assert "Просмотры" not in sheet and "memo-paper-remark" not in sheet
    assert "necturn" not in _paper(sheet).lower()  # слово основателя 01.12 (#1225)
    # Экран карточки прежний: лист подписей с образцами.
    assert 'class="memo-sample"' in (await author.get(f"{MEMOS}/{memo_id}")).text
    # Руководитель решил по API и карточку не открывал: его просмотр — от печати.
    assert "Ерлан Старший —" in (await author.get(f"{MEMOS}/{memo_id}")).text

    await _hotel(portal_hotel.tenant_id, enabled=False)
    assert (await author.get(f"{MEMOS}/{memo_id}/print")).status_code == 404


@pytest.mark.parametrize(
    ("act", "status", "label"),
    [
        ("sign", "approved", "Согласовано"),
        ("reject", "rejected", "Отказ"),
        ("return", "returned", "На переделку"),
    ],
)
async def test_three_outcomes(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, act: str, status: str, label: str
) -> None:
    """Итог записки — строкой «Статус», комментарий «на переделку» и отказа — у строки (#1278)."""
    await _hotel(portal_hotel.tenant_id)
    author, boss = stand["author"], stand["boss"]
    await _member(author, portal_hotel, "Айгуль Автор")
    boss_id = await _member(boss, portal_hotel, "Ерлан Старший", StaffRole.SENIOR)
    memo_id = await _draft(author, boss_id, [])
    assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"
    intent = {"kind": act} if act == "sign" else {"kind": act, "comment": "Причина"}
    assert await _confirmed(boss, memo_id, intent) == status

    sheet = await _sheet(author, memo_id)
    assert f'<p class="memo-paper-status">Статус: {label}</p>' in sheet
    assert ('<small class="memo-paper-remark">Причина</small>' in sheet) is (act != "sign")


async def test_sheet_without_decision_names_status(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    """Без решения — «Статус»: отозванная записка на бумаге не выглядит живой."""
    await _hotel(portal_hotel.tenant_id)
    author, signer, boss = stand["author"], stand["signer"], stand["boss"]
    await _member(author, portal_hotel, "Айгуль Автор")
    signer_id = await _member(signer, portal_hotel, "Дана Подписант")
    boss_id = await _member(boss, portal_hotel, "Ерлан Старший", StaffRole.SENIOR)
    memo_id = await _draft(author, boss_id, [signer_id])
    assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"

    waiting = await _sheet(author, memo_id)
    assert '<p class="memo-paper-status">Статус: На подписи — этап 1</p>' in waiting
    assert texts.WAITING in waiting and texts.NOT_YET in waiting
    assert waiting.count("<polyline") == 1  # подписал только автор

    withdrawn = await author.post(f"{API}/{memo_id}/withdraw", json={}, headers=SAME_ORIGIN)
    assert withdrawn.status_code == 200, withdrawn.text
    closed = await _sheet(author, memo_id)
    assert "Статус: Отозвана" in closed and texts.CLOSED_BEFORE in closed


async def test_explanation_sheet(stand: dict[str, AsyncClient], portal_hotel: PortalHotel) -> None:
    await _hotel(portal_hotel.tenant_id)
    author, boss = stand["author"], stand["boss"]
    await _member(author, portal_hotel, "Айгуль Автор")
    boss_id = await _member(boss, portal_hotel, "Ерлан Старший", StaffRole.SENIOR)
    created = await author.post(
        f"{API}/explanations",
        json={"title": "Опоздание", "body": "Пробка.", "addressee_id": str(boss_id)},
        headers=SAME_ORIGIN,
    )
    assert created.status_code == 200, created.text
    memo_id = created.json()["id"]
    assert await _confirmed(author, memo_id, {"kind": "send"}) == "submitted"

    sheet = await _sheet(boss, memo_id)
    assert '<h1 class="memo-paper-title">ОБЪЯСНИТЕЛЬНАЯ № ' in sheet
    assert 'aria-hidden="true">Объяснительная № ОБ-' in sheet
    assert "<b>АВТОР:</b> Айгуль Автор" in sheet
    for absent in ("ИНИЦИАТОР", "Согласующие", "Статус:", "СОГЛАСОВАНО"):
        assert absent not in sheet, absent


async def test_changed_text_and_supersession_are_named(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Правка текста в базе и «Взамен» на бумаге названы теми же словами, что на карточке."""
    await _hotel(portal_hotel.tenant_id)
    author, boss = stand["author"], stand["boss"]
    await _member(author, portal_hotel, "Айгуль Автор")
    boss_id = await _member(boss, portal_hotel, "Ерлан Старший", StaffRole.SENIOR)
    memo_id = await _draft(author, boss_id, [])
    assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"
    assert texts.CONTENT_CHANGED not in await _sheet(author, memo_id)

    read = memos_api.get_memo

    async def changed(*args: object, **kwargs: object) -> memos_api.MemoCard:
        card = await read(*args, **kwargs)  # type: ignore[arg-type]
        return card.model_copy(update={"content_intact": False, "based_on_number": "СЗ-2026-7"})

    monkeypatch.setattr(memos_api, "get_memo", changed)
    sheet = await _sheet(author, memo_id)
    assert f'<p class="memo-paper-alert">{texts.CONTENT_CHANGED}</p>' in sheet
    assert "Взамен СЗ-2026-7" in sheet


async def test_job_title_on_sheet_and_in_team(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    author, signer, manager = stand["author"], stand["signer"], stand["boss"]
    author_id = await _member(author, portal_hotel, "Айгуль Автор")
    signer_id = await _member(signer, portal_hotel, "Дана Подписант")
    await submit_login(manager, portal_hotel.login)
    boss_id = portal_hotel.user_id

    saved = await _set_title(manager, author_id, "  Старшая\n горничная ")
    assert saved.status_code == 200, saved.text
    assert await _stored_title(author_id) == "Старшая горничная"
    assert (await _set_title(manager, signer_id, "Шеф-повар")).status_code == 200
    assert (await _set_title(manager, boss_id, "Директор")).status_code == 200  # себе — можно
    page = (await manager.get(TEAM)).text
    assert 'value="Старшая горничная"' in page and 'value="Директор"' in page
    assert page.count("data-job-title-form data-user-id") == 3

    memo_id = await _draft(author, boss_id, [signer_id])
    assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"
    sheet = await _sheet(author, memo_id)
    assert "<dt>От</dt><dd>Старшая горничная Айгуль Автор</dd>" in sheet
    assert "<dt>Кому</dt><dd>Директор " in sheet
    assert "Дана Подписант<small>Шеф-повар</small>" in sheet

    assert (await _set_title(manager, author_id, "  ")).status_code == 200
    assert await _stored_title(author_id) is None
    # Отправленная записка — с должностью на день отправки (#1335), новая — без неё.
    sheet = await _sheet(author, memo_id)
    assert "<dt>От</dt><dd>Старшая горничная Айгуль Автор</dd>" in sheet
    later = await _draft(author, boss_id, [signer_id])
    assert await _confirmed(author, later, {"kind": "send"}) == "signing"
    sheet = await _sheet(author, later)
    assert "<dt>От</dt><dd>Айгуль Автор (Сотрудник)</dd>" in sheet

    # Записки у отеля выключены — другой цели у поля нет: ни поля, ни действия.
    await _hotel(portal_hotel.tenant_id, enabled=False)
    page = (await manager.get(TEAM)).text
    assert "data-job-title-form" not in page and "Шеф-повар" not in page
    assert (await _set_title(manager, author_id, "Х")).status_code == 404


async def test_job_title_rights(stand: dict[str, AsyncClient], portal_hotel: PortalHotel) -> None:
    await _hotel(portal_hotel.tenant_id)
    manager, senior = stand["author"], stand["boss"]
    await submit_login(manager, portal_hotel.login)
    senior_id = await _member(senior, portal_hotel, "Ерлан Старший", StaffRole.SENIOR)

    assert (await _set_title(senior, senior_id, "Директор")).status_code == 403
    superadmin_id, _ = await create_superadmin(portal_hotel.tenant_id, unique_login())
    refused = await _set_title(manager, superadmin_id, "Директор")
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "ERR-AUTH-013"
    async with platform_session_scope() as session:
        other = Tenant(slug="other-hotel", name="Другой")
        session.add(other)
        await session.flush()
        other_id = other.id
    stranger_id = await create_staff_user(unique_login(), tenant_id=other_id, role=StaffRole.STAFF)
    missing = await _set_title(manager, stranger_id, "Директор")
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "ERR-AUTH-008"
    assert await _stored_title(stranger_id) is None
    assert (await _set_title(manager, senior_id, "x" * 121)).status_code == 422
    no_origin = await manager.post(
        f"{HOME}/api/team/members/{senior_id}/job-title", json={"job_title": "Директор"}
    )
    assert no_origin.status_code == 403
    assert await _stored_title(senior_id) is None


async def test_logo_set_replace_remove(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, fake_file_storage: FileStoragePort
) -> None:
    await _hotel(portal_hotel.tenant_id)
    author, manager = stand["author"], stand["boss"]
    await _member(author, portal_hotel, "Айгуль Автор")
    await submit_login(manager, portal_hotel.login)
    memo_id = await _draft(author, portal_hotel.user_id, [])
    assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"
    assert "<img" not in _paper(await _sheet(author, memo_id))

    assert (await _upload(author, make_png())).status_code == 403
    assert (await _upload(manager, make_png((1800, 900)))).status_code == 200
    first_id = (await _config(portal_hotel)).document_logo_file_id
    assert first_id is not None
    address = f"{MEMOS}/logo/{first_id}"
    paper = _paper(await _sheet(author, memo_id))
    assert f'<img class="memo-paper-logo" src="{address}"' in paper
    assert "memo-paper-hotel" not in paper  # название отеля — в самом логотипе
    image = await author.get(address)
    assert image.status_code == 200 and image.headers["content-type"] == "image/webp"
    assert max(Image.open(io.BytesIO(image.content)).size) == 1024
    templates = (await manager.get(f"{MEMOS}/templates")).text
    assert f'class="memo-logo-preview" src="{address}"' in templates and "Заменить" in templates

    assert (await _upload(manager, make_png())).status_code == 200
    second_id = (await _config(portal_hotel)).document_logo_file_id
    assert second_id not in (None, first_id)
    assert (await author.get(address)).status_code == 404
    assert await _file_gone(portal_hotel, first_id)

    removed = await manager.post(f"{LOGO_API}/remove", json={}, headers=SAME_ORIGIN)
    assert removed.status_code == 200
    assert (await _config(portal_hotel)).document_logo_file_id is None
    assert second_id is not None and await _file_gone(portal_hotel, second_id)
    assert "<img" not in _paper(await _sheet(author, memo_id))
    assert "Загрузить" in (await manager.get(f"{MEMOS}/templates")).text


async def test_logo_address_and_rights(
    stand: dict[str, AsyncClient],
    portal_hotel: PortalHotel,
    client: AsyncClient,
    fake_file_storage: FileStoragePort,
) -> None:
    """По адресу логотипа — только текущий логотип: чужой файл отеля, чужой отель и вход
    без сессии его не получают; раздел выключен — 404 и у действий."""
    await _hotel(portal_hotel.tenant_id)
    author, manager = stand["author"], stand["boss"]
    await _member(author, portal_hotel, "Айгуль Автор")
    await submit_login(manager, portal_hotel.login)
    with tenant_context(portal_hotel.tenant_id):
        other = await store_upload(FilePurpose.REQUEST_PHOTO, make_png(), "room.png")
    foreign = await author.get(f"{MEMOS}/logo/{other.id}")
    assert foreign.status_code == 404 and foreign.json()["error"]["code"] == "ERR-FILES-004"

    assert (await _upload(manager, make_png())).status_code == 200
    file_id = (await _config(portal_hotel)).document_logo_file_id
    assert (await client.get(f"{MEMOS}/logo/{file_id}")).status_code == 303
    assert (await client.get(f"/g/{HOTEL_SLUG}/logo/{file_id}")).status_code == 404

    bad = await _upload(manager, b"<svg xmlns='http://www.w3.org/2000/svg'/>")
    assert bad.status_code == 415 and bad.json()["error"]["code"] == "ERR-FILES-002"
    no_origin = await manager.post(LOGO_API, files={"logo": ("l.png", make_png(), "image/png")})
    assert no_origin.status_code == 403
    staff_remove = await author.post(f"{LOGO_API}/remove", json={}, headers=SAME_ORIGIN)
    assert staff_remove.status_code == 403
    assert (await _config(portal_hotel)).document_logo_file_id == file_id

    async with platform_session_scope() as session:
        await mutate_tenant_config(
            session,
            portal_hotel.tenant_id,
            lambda config: config.model_copy(update={"memos_enabled": False}),
        )
    assert (await _upload(manager, make_png())).status_code == 404
    assert (await author.get(f"{MEMOS}/logo/{file_id}")).status_code == 404


async def test_guest_chat_sign_is_the_fallback(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, fake_file_storage: FileStoragePort
) -> None:
    await _hotel(portal_hotel.tenant_id)
    author, boss = stand["author"], stand["boss"]
    await _member(author, portal_hotel, "Айгуль Автор")
    boss_id = await _member(boss, portal_hotel, "Ерлан Старший", StaffRole.SENIOR)
    with tenant_context(portal_hotel.tenant_id):
        sign = await store_upload(FilePurpose.HOTEL_LOGO, make_png(), "sign.png")
    async with platform_session_scope() as session:
        await mutate_tenant_config(
            session,
            portal_hotel.tenant_id,
            lambda config: config.model_copy(
                update={"guest_chat_look": GuestChatLook(logo_file_id=sign.id)}
            ),
        )
    memo_id = await _draft(author, boss_id, [])
    assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"
    paper = _paper(await _sheet(author, memo_id))
    assert f'<img class="memo-paper-sign" src="/g/{HOTEL_SLUG}/logo/{sign.id}"' in paper
    assert "memo-paper-hotel" in paper


def _paper(page: str) -> str:
    return page[page.index('<article class="memo-paper">') : page.index("</article>")]


async def _file_gone(hotel: PortalHotel, file_id: uuid.UUID) -> bool:
    with tenant_context(hotel.tenant_id):
        try:
            await read_file(file_id)
        except AppError as error:
            return error.code == "ERR-FILES-004"
    return False


async def test_erased_member_is_former_employee_without_title(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    """Стёртая учётка: не ответивший — «Бывший сотрудник», подписавший — имя на день
    подписи (#1335): лист — документ, а стирание — не обезличивание (spec 0044 §5)."""
    await _hotel(portal_hotel.tenant_id)
    author, signer, boss = stand["author"], stand["signer"], stand["boss"]
    author_id = await _member(author, portal_hotel, "Айгуль Автор")
    signer_id = await _member(signer, portal_hotel, "Дана Подписант")
    boss_id = await _member(boss, portal_hotel, "Ерлан Старший", StaffRole.SENIOR)
    memo_id = await _draft(author, boss_id, [signer_id])
    assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"
    async with platform_session_scope() as session:
        await session.execute(
            update(User).where(User.id.in_([author_id, boss_id])).values(status="erased")
        )
    sheet = await _sheet(signer, memo_id)
    assert "<dt>От</dt><dd>Айгуль Автор</dd>" in sheet
    assert "<dt>Кому</dt><dd>Бывший сотрудник</dd>" in sheet


def test_signature_ink_box_hugs_strokes() -> None:
    """Рамка рисунка — по штрихам, а точка не растягивается на всю строку."""
    wide = memos_api.SignatureStrokes.model_validate(
        {"strokes": [[[100, 50], [700, 350]], [[400, 20], [420, 360]]]}
    )
    assert memos_print.signature_ink(wide) == {
        "points": ["100,50 700,350", "400,20 420,360"],
        "box": "88 8 624 364",
    }
    dot = memos_api.SignatureStrokes.model_validate({"strokes": [[[500, 200], [501, 201]]]})
    assert memos_print.signature_ink(dot)["box"] == "488 188 240 120"


def test_method_parts_keep_caveats_apart_from_time() -> None:
    """На бумаге дата стоит отдельно — оговорки о сбросе и чужом ключе не теряются."""
    reset = datetime(2026, 11, 10, 6, 0, tzinfo=UTC)
    assert memos_card.method_parts(_row(), UTC) == ("подтверждено с личного устройства", "")
    by_password = _row(method="password", proof_status="password_only", password_reset_at=reset)
    assert memos_card.method_parts(by_password, UTC) == (
        "подтверждено паролем кабинета",
        "пароль перед этим сбрасывали 10.11.2026",
    )
    disowned = memos_card.method_parts(_row(proof_status="disowned"), UTC)
    assert "владелец потом назвал чужим" in disowned[0]
    assert memos_card.method_parts(_row(signed_at=None, method=None), UTC) == ("", "")


def test_paper_styles() -> None:
    """#869: именованная страница — у body, а не у листа; у подписи нет рамки и фона, и
    согласующие мельче тела записки. Сам вид бумаги — снимком PDF в PR."""
    css = str(STATIC_ASSETS["memo_print.css"].content)
    assert "body:has(.memo-paper) { page: memo; }" in css
    # Поля страницы `memo` нулевые — строку с адресом кабинета браузеру печатать негде; поля
    # листа повторяются на каждой странице. «Стр. N из M» — страница `memo-paged` с нижним
    # полем, её включает memos.js только в Chromium 131+; номер записи — fixed (#1418).
    assert "@page memo { size: A4; margin: 0; }" in css and "box-decoration-break: clone" in css
    assert ".memo-paged body:has(.memo-paper) { page: memo-paged; }" in css
    paged = re.search(r"@page memo-paged \{(.*?)\n\}", css, re.DOTALL)
    assert paged is not None and "size: A4; margin: 0 0 8mm;" in paged.group(1)
    assert "@bottom-right" in paged.group(1) and "counter(page)" in paged.group(1)
    running = re.search(r"@media print \{.*?\.memo-paper-running \{([^}]*)\}", css, re.DOTALL)
    assert running is not None and "position: fixed" in running.group(1)
    assert not re.search(r"\.memo-paper\s*\{[^}]*\bpage\s*:", css)
    ink = re.search(r"\.memo-paper-ink svg \{([^}]*)\}", css)
    assert ink is not None and "border: 0" in ink.group(1) and "background: none" in ink.group(1)
    body = re.search(r"font: (\d+)pt", css)
    signers = re.search(r"\.memo-paper-signers \{[^}]*font-size: (\d+)pt", css)
    assert body is not None and signers is not None
    assert int(signers.group(1)) < int(body.group(1))
    # Прежние правила печати карточки ушли вместе с прежним листом.
    assert "memo-print" not in str(STATIC_ASSETS["memos.css"].content)
