"""«Архив» хранителя в кабинете (spec 0088 §3–§5, §9; #1214, PR 3).

Вкладку и файл видит только действующий хранитель и суперадмин отеля — хранитель по
умолчанию (#1358, его скачивание — пуш менеджерам); файл — листы записок без кабинета,
реестр без формул, номера незавершённых и суммы; участник видит выгрузку на карточке со
способом подтверждения и сбросом пароля. Хранителя назначает суперадмин, менеджер его не
назначает и пароль ему не сбрасывает (ревью PR #1229).

Времена записок сдвигаются в базе в закончившийся месяц, как в тестах модуля.
"""

# ruff: noqa: F811

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import uuid
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import text, update

from hospitality.platform.config import mutate_tenant_config
from hospitality.platform.files import FilePurpose, store_upload
from hospitality.platform.models import StaffRole, TenantMembership, User
from hospitality.platform.staff_password_reset import accept_password_reset
from hospitality.platform.staff_superadmin import issue_password_reset
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.ports.file_storage import FileStoragePort
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import memos_archive_evidence, memos_archive_file
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.tests.conftest import PortalHotel, submit_login
from hospitality.staff_portal.tests.test_memos_screens import (
    API,
    HOME,
    MEMOS,
    NEW_PASSWORD,
    SAME_ORIGIN,
    RecordingPush,
    _confirmed,
    _draft,
    _hotel,
    _login,
    _member,
    _phone,
    _pushes,
    app,  # noqa: F401  (фикстура для pytest)
    fake_push,  # noqa: F401  (фикстура для pytest)
    shared_redis,  # noqa: F401  (фикстура для pytest)
    stand,  # noqa: F401  (фикстура для pytest)
)
from hospitality.staff_portal.tests.test_superadmin_pages import _superadmin_session
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура для pytest)
from tests.test_file_content import make_png
from tests.test_staff_auth import PASSWORD
from tests.test_staff_superadmin import create_superadmin

ARCHIVE = f"{MEMOS}/archive"
TEAM = f"{HOME}/team"
MONTH = "2026-03"
MARCH = datetime(2026, 3, 10, 6, 0, tzinfo=UTC)
INTENT = {"kind": "archive"}


async def _shift(
    hotel: PortalHotel, memo_id: str, *, sent: datetime, done: datetime | None
) -> None:
    """Записка отправлена и завершена в прошлом месяце: содержимое подписи времён не несёт."""
    done_at = "CAST(:done AS timestamptz)"
    columns = {
        "submitted_at": "CAST(:sent AS timestamptz)",
        "decided_at": done_at,
        "withdrawn_at": done_at,
    }
    # Сдвигается только то, что у записки уже есть: решения и отзыва сдвиг не добавляет.
    shifts = ", ".join(
        f"{name} = CASE WHEN {name} IS NULL THEN NULL ELSE {value} END"
        for name, value in columns.items()
    )
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(
                text(f"UPDATE memos SET sent_at = :sent, {shifts} WHERE id = :id"),  # noqa: S608
                {"sent": sent, "done": done, "id": uuid.UUID(memo_id)},
            )


async def _retitle(hotel: PortalHotel, client: AsyncClient, memo_id: str, title: str) -> None:
    page = await client.post(
        f"{API}/{memo_id}/draft",
        json={
            "title": title,
            "body": "Прошу <b>закупить</b> 40 полотенец.",
            "recipient_ids": [str(await _boss_id(hotel, memo_id))],
        },
        headers=SAME_ORIGIN,
    )
    assert page.status_code == 200, page.text


async def _boss_id(hotel: PortalHotel, memo_id: str) -> uuid.UUID:
    """Получатель последнего этапа черновика."""
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            found: uuid.UUID = (
                await session.execute(
                    text(
                        "SELECT user_id FROM memo_signatures WHERE memo_id = :id "
                        "AND role = 'signer' ORDER BY stage DESC LIMIT 1"
                    ),
                    {"id": uuid.UUID(memo_id)},
                )
            ).scalar_one()
            return found


async def _keeper(hotel: PortalHotel, user_id: uuid.UUID) -> None:
    async with platform_session_scope() as session:
        await session.execute(
            update(TenantMembership)
            .where(
                TenantMembership.user_id == user_id,
                TenantMembership.tenant_id == hotel.tenant_id,
            )
            .values(memo_archive_keeper=True)
        )


async def _begin(client: AsyncClient, month: str = MONTH) -> Response:
    return await client.post(
        f"{API}/archive/{month}/begin", json={"intent": INTENT}, headers=SAME_ORIGIN
    )


async def _download(
    client: AsyncClient, month: str = MONTH, *, password: str = PASSWORD
) -> Response:
    begun = await _begin(client, month)
    assert begun.status_code == 200, begun.text
    return await client.post(
        f"{API}/archive/{month}/complete",
        json={
            "intent": INTENT,
            "challenge_id": begun.json()["challenge_id"],
            "password": password,
        },
        headers=SAME_ORIGIN,
    )


def _files(response: Response) -> dict[str, bytes]:
    assert response.status_code == 200, response.text
    with zipfile.ZipFile(io.BytesIO(response.content)) as package:
        assert package.testzip() is None
        return {name: package.read(name) for name in package.namelist()}


def _rows(content: bytes) -> list[list[str]]:
    assert content.startswith(b"\xef\xbb\xbf")  # Excel узнаёт UTF-8 по BOM
    return list(csv.reader(io.StringIO(content.decode("utf-8-sig")), delimiter=";"))


async def _people(
    stand: dict[str, AsyncClient], hotel: PortalHotel
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Автор, руководитель и хранитель — посторонний запискам сотрудник."""
    await _hotel(hotel.tenant_id)
    await _member(stand["author"], hotel, "Айгуль Автор")
    signer_id = await _member(stand["signer"], hotel, "Дана Подписант")
    boss_id = await _member(stand["boss"], hotel, "Ерлан Старший", StaffRole.SENIOR)
    keeper_id = await _member(stand["stranger"], hotel, "Хадиша Хранитель")
    await _keeper(hotel, keeper_id)
    return signer_id, boss_id, keeper_id


async def _decided(
    stand: dict[str, AsyncClient], hotel: PortalHotel, boss_id: uuid.UUID, title: str | None = None
) -> str:
    memo_id = await _draft(stand["author"], boss_id, [])
    if title is not None:
        await _retitle(hotel, stand["author"], memo_id, title)
    assert await _confirmed(stand["author"], memo_id, {"kind": "send"}) == "signing"
    assert await _confirmed(stand["boss"], memo_id, {"kind": "sign"}) == "approved"
    await _shift(hotel, memo_id, sent=MARCH, done=MARCH + timedelta(hours=1))
    return memo_id


async def test_keeper_downloads_the_month(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    """Файл открывается без кабинета: листы, реестр без формул, незавершённые, суммы."""
    signer_id, boss_id, _ = await _people(stand, portal_hotel)
    keeper = stand["stranger"]
    await _decided(stand, portal_hotel, boss_id, '=HYPERLINK("http://evil";"<script>x</script>")')
    withdrawn = await _draft(stand["author"], boss_id, [signer_id])
    assert await _confirmed(stand["author"], withdrawn, {"kind": "send"}) == "signing"
    gone = await stand["author"].post(f"{API}/{withdrawn}/withdraw", json={}, headers=SAME_ORIGIN)
    assert gone.status_code == 200
    later = MARCH + timedelta(days=1)
    await _shift(portal_hotel, withdrawn, sent=later, done=later)
    stuck = await _draft(stand["author"], boss_id, [signer_id])
    assert await _confirmed(stand["author"], stuck, {"kind": "send"}) == "signing"
    await _shift(portal_hotel, stuck, sent=later, done=None)
    untouched = await _draft(stand["author"], boss_id, [])  # черновик в архив не входит

    response = await _download(keeper)
    files = _files(response)
    assert response.headers["content-type"] == "application/zip"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "attachment" in response.headers["content-disposition"]
    digest = hashlib.sha256(response.content).hexdigest()
    assert response.headers["x-archive-sha256"] == digest

    sheets = sorted(name for name in files if name.startswith("записки/"))
    assert len(sheets) == 2 and set(files) == {
        *sheets,
        # Доказательства и проверка без программы (§4.1) — test_memos_archive_verify.py.
        *(f"доказательства/{Path(name).stem}.json" for name in sheets),
        memos_archive_evidence.VERIFY_SCRIPT,
        memos_archive_evidence.VERIFY_GUIDE,
        memos_archive_file.REGISTER_CSV,
        memos_archive_file.REGISTER_HTML,
        memos_archive_file.UNFINISHED_CSV,
        memos_archive_file.CHECKSUMS,
    }
    assert all(re.fullmatch(r"записки/СЗ-\d{4}-\d+\.html", name) for name in sheets)
    approved, retracted = (files[name].decode() for name in sheets)
    for expected in (
        "СЛУЖЕБНАЯ ЗАПИСКА № СЗ-",
        "&lt;b&gt;закупить&lt;/b&gt;",
        "Статус: Согласовано",
        "<h3>Этап 2</h3>",
        "подтверждено паролем кабинета",
        "<polyline",
        ".memo-paper-title {",
        "Из архива отеля за март 2026.",
    ):
        assert expected in approved, expected
    assert "Статус: Отозвана" in retracted
    register_html = files[memos_archive_file.REGISTER_HTML].decode()
    for page in (approved, retracted, register_html):
        assert "<script" not in page and "src=" not in page
        assert not re.search(r'(?:href|src)="(?:https?:)?//', page)
        assert 'http-equiv="Content-Security-Policy" content="default-src \'none\'' in page
        assert "necturn" not in page.lower()
    assert "Хадиша Хранитель" in register_html and "Отозвана" in register_html
    assert register_html.count('href="%D0%B7%D0%B0%D0%BF') == 2  # ссылки на листы рядом

    header, first, second = _rows(files[memos_archive_file.REGISTER_CSV])
    assert tuple(header) == texts.ARCHIVE_COLUMNS
    assert first[4] == '\'=HYPERLINK("http://evil";"<script>x</script>")'
    assert first[1:4] == ["10.03.2026 11:00", "10.03.2026 12:00", texts.FREE_FORM]
    signed = f"Этап 2 — Ерлан Старший — {texts.SIGNED}"
    # «Ознакомлены» пусто — списка нет (spec 0077 §13.6); вложений 0; «Текст изменён» — пусто.
    assert first[5:13] == ["Айгуль Автор", "Ерлан Старший", signed, "Согласовано", "", "", "0", ""]
    assert first[13:] == ["паролем, к тексту не привязано: 2"]
    # Отозвана до ответа получателей — маршрут целиком, с «закрыта раньше».
    route = (
        f"Этап 1 — Дана Подписант — {texts.CLOSED_BEFORE}; "
        f"Этап 2 — Ерлан Старший — {texts.CLOSED_BEFORE}"
    )
    assert second[7:9] == [route, "Отозвана"]
    unfinished = _rows(files[memos_archive_file.UNFINISHED_CSV])
    assert [row[2] for row in unfinished[1:]] == ["На подписи"]
    for name, content in files.items():
        if name != memos_archive_file.CHECKSUMS:
            line = f"{hashlib.sha256(content).hexdigest()}  {name}"
            assert line in files[memos_archive_file.CHECKSUMS].decode().splitlines()
    assert untouched not in register_html

    page = (await keeper.get(ARCHIVE)).text
    assert "Март 2026" in page and digest in page
    assert "Скачал(а) Хадиша Хранитель — подтверждено паролем кабинета" in page


async def test_names_in_the_archive_are_of_the_signing_day(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    """Учётки переименовали после подписи — реестр, лист и доказательства с именами на день
    подписи (#1335): переименование историю не переписывает."""
    _, boss_id, _ = await _people(stand, portal_hotel)
    await _decided(stand, portal_hotel, boss_id)
    async with platform_session_scope() as session:
        await session.execute(
            update(User).where(User.id == boss_id).values(display_name="Ерлан Новый")
        )
        await session.execute(
            update(User)
            .where(User.display_name == "Айгуль Автор")
            .values(display_name="Айгуль Новая")
        )

    files = _files(await _download(stand["stranger"]))
    _, row = _rows(files[memos_archive_file.REGISTER_CSV])
    signed = f"Этап 2 — Ерлан Старший — {texts.SIGNED}"
    assert row[5:8] == ["Айгуль Автор", "Ерлан Старший", signed]
    (sheet,) = (files[name].decode() for name in files if name.startswith("записки/"))
    (proofs,) = (files[name] for name in files if name.startswith("доказательства/"))
    assert "Новая" not in sheet and "Новый" not in sheet and "Ерлан Старший" in sheet
    names = [row["name"] for row in json.loads(proofs)["signatures"]]
    assert names == ["Айгуль Автор", "Ерлан Старший"]


async def test_memo_edited_in_database_is_marked(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    """Правленая мимо приложения записка не пропадает: предупреждение в листе и отметка."""
    _, boss_id, _ = await _people(stand, portal_hotel)
    memo_id = await _decided(stand, portal_hotel, boss_id)
    # Адресат — часть неизменного содержимого: его правка в базе ломает хэш, как правка текста.
    with tenant_context(portal_hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(
                text("UPDATE memos SET addressee_id = author_id WHERE id = :id"),
                {"id": uuid.UUID(memo_id)},
            )
    files = _files(await _download(stand["stranger"]))
    [sheet] = [files[name].decode() for name in files if name.startswith("записки/")]
    assert texts.CONTENT_CHANGED in sheet
    assert _rows(files[memos_archive_file.REGISTER_CSV])[1][12] == texts.ARCHIVE_CHANGED


async def test_only_the_keeper_sees_the_tab_and_the_file(
    stand: dict[str, AsyncClient], client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    _, boss_id, keeper_id = await _people(stand, portal_hotel)
    await _decided(stand, portal_hotel, boss_id)
    keeper = stand["stranger"]
    assert f'href="{ARCHIVE}"' in (await keeper.get(MEMOS)).text

    await submit_login(client, portal_hotel.login)  # менеджер отеля
    for other in (stand["author"], stand["boss"], client):
        assert (await other.get(ARCHIVE)).status_code == 404
        assert f'href="{ARCHIVE}"' not in (await other.get(MEMOS)).text
        refused = await _begin(other)
        assert refused.status_code == 403
        assert refused.json()["error"]["code"] == "ERR-AUTH-003"

    # Право хранителя — только на файл: чужая карточка ему не открывается.
    begun = await _begin(keeper)
    no_csrf = await keeper.post(f"{API}/archive/{MONTH}/begin", json={"intent": INTENT})
    assert no_csrf.status_code == 403
    for month in ("2026-13", "1999-01", "march", "2026-3", "20２６-03"):
        assert (await _begin(keeper, month)).status_code == 422
    assert (await _begin(keeper, "2026-01")).status_code == 422  # записок тогда ещё не было
    wrong = await keeper.post(
        f"{API}/archive/{MONTH}/complete",
        json={
            "intent": INTENT,
            "challenge_id": begun.json()["challenge_id"],
            "password": "wrong-password-123",
        },
        headers=SAME_ORIGIN,
    )
    assert wrong.status_code == 403 and wrong.json()["error"]["code"] == "ERR-AUTH-017"

    # Снятый между окном и ответом — отказ: право читается по базе.
    async with platform_session_scope() as session:
        await session.execute(
            update(TenantMembership)
            .where(TenantMembership.user_id == keeper_id)
            .values(memo_archive_keeper=False)
        )
    late = await keeper.post(
        f"{API}/archive/{MONTH}/complete",
        json={
            "intent": INTENT,
            "challenge_id": begun.json()["challenge_id"],
            "password": PASSWORD,
        },
        headers=SAME_ORIGIN,
    )
    assert late.status_code == 403
    assert (await keeper.get(ARCHIVE)).status_code == 404

    await _keeper(portal_hotel, keeper_id)
    await _hotel(portal_hotel.tenant_id, enabled=False)
    assert (await keeper.get(ARCHIVE)).status_code == 404
    assert (await _begin(keeper)).status_code == 404


async def test_superadmin_downloads_and_managers_are_told(
    stand: dict[str, AsyncClient],
    client: AsyncClient,
    portal_hotel: PortalHotel,
    fake_push: RecordingPush,
) -> None:
    """Суперадмин — хранитель по умолчанию (#1358): вкладка и файл без отметки, своё
    вступление; файл, вкладка и карточка участника называют его «Суперадмин»; менеджерам —
    пуш с месяцем. Скачивание хранителем пуша менеджерам не даёт."""
    _, boss_id, _ = await _people(stand, portal_hotel)
    memo_id = await _decided(stand, portal_hotel, boss_id)
    phone = await _phone(portal_hotel.tenant_id, portal_hotel.user_id)
    _files(await _download(stand["stranger"]))
    assert _pushes(fake_push, phone) == []

    await _superadmin_session(client, portal_hotel)
    assert f'href="{ARCHIVE}"' in (await client.get(MEMOS)).text
    page = (await client.get(ARCHIVE)).text
    assert texts.ARCHIVE_INTRO_SUPERADMIN in page and texts.ARCHIVE_INTRO not in page
    files = _files(await _download(client))
    assert "скачал(а) Суперадмин" in files[memos_archive_file.REGISTER_HTML].decode()
    [push] = _pushes(fake_push, phone)
    assert push["body"] == "Суперадмин скачал архив записок за март 2026"
    assert push["url"] == MEMOS

    page = (await client.get(ARCHIVE)).text
    assert "Скачал(а) Суперадмин — подтверждено паролем кабинета" in page
    assert "Скачал(а) Хадиша Хранитель" in page
    card = (await stand["author"].get(f"{MEMOS}/{memo_id}")).text
    assert "В архиве отеля за март 2026, скачал(а) Суперадмин" in card
    assert texts.ARCHIVE_INTRO not in card and "Бывший сотрудник" not in card
    # Право — только на файл: карточка чужой записки суперадмину не открывается.
    assert (await client.get(f"{MEMOS}/{memo_id}")).status_code == 404


async def test_participant_sees_the_export_and_the_password_reset(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    """Пароль хранителя задан по ссылке — карточка и вкладка называют это, как лист (§4)."""
    _, boss_id, keeper_id = await _people(stand, portal_hotel)
    memo_id = await _decided(stand, portal_hotel, boss_id)
    author, keeper = stand["author"], stand["stranger"]
    assert "В архиве отеля" not in (await author.get(f"{MEMOS}/{memo_id}")).text
    _files(await _download(keeper))
    line = "В архиве отеля за март 2026, скачал(а) Хадиша Хранитель — подтверждено паролем кабинета"
    card = (await author.get(f"{MEMOS}/{memo_id}")).text
    assert line in card and "сбрасывали" not in card
    assert (await keeper.get(f"{MEMOS}/{memo_id}")).status_code == 404

    superadmin_id, _ = await create_superadmin(portal_hotel.tenant_id, "SUPR")
    grant = await issue_password_reset(
        keeper_id, portal_hotel.tenant_id, actor_user_id=superadmin_id
    )
    await accept_password_reset(grant.reset_token, password=NEW_PASSWORD)
    await _login(keeper, grant.login, NEW_PASSWORD)
    _files(await _download(keeper, password=NEW_PASSWORD))
    card = (await author.get(f"{MEMOS}/{memo_id}")).text
    assert card.count("В архиве отеля за март 2026") == 2
    assert card.count("пароль перед этим сбрасывали") == 1
    assert "пароль перед этим сбрасывали" in (await keeper.get(ARCHIVE)).text


async def test_empty_month_and_no_months(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    """Записок не было — пустая вкладка; пустой месяц между записками скачивается пустым."""
    _, boss_id, _ = await _people(stand, portal_hotel)
    keeper = stand["stranger"]
    assert texts.ARCHIVE_EMPTY in (await keeper.get(ARCHIVE)).text
    await _decided(stand, portal_hotel, boss_id)
    page = (await keeper.get(ARCHIVE)).text
    assert page.index("Апрель 2026") < page.index("Март 2026")
    files = _files(await _download(keeper, "2026-04"))
    assert not [name for name in files if name.startswith("записки/")]
    assert len(_rows(files[memos_archive_file.REGISTER_CSV])) == 1
    assert texts.ARCHIVE_UNFINISHED_EMPTY in files[memos_archive_file.REGISTER_HTML].decode()


async def test_logo_goes_inside_the_sheet(
    stand: dict[str, AsyncClient],
    portal_hotel: PortalHotel,
    fake_file_storage: FileStoragePort,
) -> None:
    _, boss_id, _ = await _people(stand, portal_hotel)
    with tenant_context(portal_hotel.tenant_id):
        stored = await store_upload(FilePurpose.DOCUMENT_LOGO, make_png(), "logo.png")
    async with platform_session_scope() as session:
        await mutate_tenant_config(
            session,
            portal_hotel.tenant_id,
            lambda config: config.model_copy(update={"document_logo_file_id": stored.id}),
        )
    await _decided(stand, portal_hotel, boss_id)
    files = _files(await _download(stand["stranger"]))
    [sheet] = [files[name].decode() for name in files if name.startswith("записки/")]
    assert 'class="memo-paper-logo" src="data:image/webp;base64,' in sheet

    # Файл логотипа пропал — архив всё равно отдаётся, на листе название отеля.
    with tenant_context(portal_hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(text("DELETE FROM uploaded_files"))
    files = _files(await _download(stand["stranger"]))
    [sheet] = [files[name].decode() for name in files if name.startswith("записки/")]
    assert "<img" not in sheet and "memo-paper-hotel" in sheet


@pytest.mark.parametrize("start", ["=", "+", "-", "@", "\t", "\r"])
def test_formula_cells_become_text(start: str) -> None:
    content = memos_archive_file.csv_bytes(("А",), [(f"{start}1+1",), ("обычная; с точкой",)])
    assert _rows(content)[1:] == [[f"'{start}1+1"], ["обычная; с точкой"]]


@pytest.mark.parametrize(
    ("number", "expected"),
    [("СЗ-2026/14", "СЗ-2026-14.html"), ("../../etc", "-etc.html"), ("a\\b:c", "a-b-c.html")],
)
def test_file_name_stays_in_its_folder(number: str, expected: str) -> None:
    assert memos_archive_file.file_name(number) == expected
