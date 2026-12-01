"""«Архив» хранителя в кабинете (spec 0088 §3–§5, §9; #1214, PR 3).

Вкладку и файл видит только действующий хранитель; файл — листы записок без кабинета,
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
import re
import uuid
import zipfile
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import text, update

from hospitality.platform.config import mutate_tenant_config
from hospitality.platform.files import FilePurpose, store_upload
from hospitality.platform.models import StaffRole, TenantMembership
from hospitality.platform.staff_actions import StaffActor
from hospitality.platform.staff_memo_archive import set_memo_archive_keeper
from hospitality.platform.staff_password_reset import accept_password_reset
from hospitality.platform.staff_superadmin import issue_password_reset
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.ports.file_storage import FileStoragePort
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import memos_archive_file, team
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
from tests.test_staff_auth import PASSWORD, create_staff_user, unique_login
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
            "addressee_id": str(await _boss_id(hotel, memo_id)),
            "signer_ids": [],
        },
        headers=SAME_ORIGIN,
    )
    assert page.status_code == 200, page.text


async def _boss_id(hotel: PortalHotel, memo_id: str) -> uuid.UUID:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            found: uuid.UUID = (
                await session.execute(
                    text("SELECT addressee_id FROM memos WHERE id = :id"),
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
    assert await _confirmed(stand["author"], memo_id, {"kind": "send"}) == "submitted"
    decision = {"kind": "decide", "decision": "approved", "comment": "Закупить до пятницы"}
    assert await _confirmed(stand["boss"], memo_id, decision) == "approved"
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
        "<b>СОГЛАСОВАНО:</b> Ерлан Старший",
        "Закупить до пятницы",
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
    assert first[5:] == ["Айгуль Автор", "Ерлан Старший", "", "Согласовано", ""]
    # Отозвана до ответа подписанта — в реестре только его имя.
    assert second[7:9] == ["Дана Подписант", "Отозвана"]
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
    assert _rows(files[memos_archive_file.REGISTER_CSV])[1][9] == texts.ARCHIVE_CHANGED


async def test_only_the_keeper_sees_the_tab_and_the_file(
    stand: dict[str, AsyncClient],
    client: AsyncClient,
    second_client: AsyncClient,
    portal_hotel: PortalHotel,
) -> None:
    _, boss_id, keeper_id = await _people(stand, portal_hotel)
    await _decided(stand, portal_hotel, boss_id)
    keeper = stand["stranger"]
    assert f'href="{ARCHIVE}"' in (await keeper.get(MEMOS)).text

    await submit_login(client, portal_hotel.login)  # менеджер отеля
    await _superadmin_session(second_client, portal_hotel)
    for other in (stand["author"], stand["boss"], client, second_client):
        assert (await other.get(ARCHIVE)).status_code == 404
        assert f'href="{ARCHIVE}"' not in (await other.get(MEMOS)).text
        refused = await _begin(other)
        assert refused.status_code == 403
        assert refused.json()["error"]["code"] == "ERR-AUTH-003"

    # Право хранителя — только на файл: чужая карточка ему не открывается.
    begun = await _begin(keeper)
    no_csrf = await keeper.post(f"{API}/archive/{MONTH}/begin", json={"intent": INTENT})
    assert no_csrf.status_code == 403
    for month in ("2026-13", "1999-01", "march", "2026-3"):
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


async def test_superadmin_appoints_and_the_manager_sees(
    stand: dict[str, AsyncClient],
    client: AsyncClient,
    portal_hotel: PortalHotel,
    fake_push: RecordingPush,
) -> None:
    """Назначает и снимает только суперадмин; менеджер видит пометку, получает пуш, а
    «Сбросить пароль» у хранителя ему закрыт — и кнопкой, и запросом."""
    await _hotel(portal_hotel.tenant_id)
    phone = await _phone(portal_hotel.tenant_id, portal_hotel.user_id)
    ids = [
        await create_staff_user(
            unique_login(), tenant_id=portal_hotel.tenant_id, role=StaffRole.STAFF, display_name=n
        )
        for n in ("Первый Хранитель", "Второй Хранитель", "Третий Лишний")
    ]
    manager, superadmin = stand["boss"], client
    await submit_login(manager, portal_hotel.login)
    superadmin_id = await _superadmin_session(superadmin, portal_hotel)

    async def put(who: AsyncClient, user_id: uuid.UUID, keeper: bool) -> Response:
        return await who.post(
            f"{HOME}/api/team/members/{user_id}/archive-keeper",
            json={"keeper": keeper},
            headers=SAME_ORIGIN,
        )

    refused = await put(manager, ids[0], True)
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "ERR-AUTH-003"
    assert team.KEEPER_SET not in (await manager.get(TEAM)).text
    page = (await superadmin.get(TEAM)).text
    assert page.count('data-action="keeper-set"') == 4  # трое и менеджер, себя суперадмин — нет
    assert team.KEEPER_SET_CONFIRM.format(name="Первый Хранитель") in page
    resettable = (await manager.get(TEAM)).text.count('data-action="reset-password"')
    assert resettable == 3

    assert (await put(superadmin, ids[0], True)).status_code == 200
    [push] = _pushes(fake_push, phone)
    assert push["body"] == texts.PUSH_KEEPER and "Первый" not in str(push)
    assert push["url"] == TEAM
    assert (await put(superadmin, ids[0], True)).status_code == 200
    assert len(_pushes(fake_push, phone)) == 1  # повтор — не смена
    assert (await put(superadmin, ids[1], True)).status_code == 200
    third = await put(superadmin, ids[2], True)
    assert third.status_code == 409 and third.json()["error"]["code"] == "ERR-AUTH-021"

    seen = (await manager.get(TEAM)).text
    assert seen.count(team.KEEPER_NOTE) == 2
    assert seen.count('data-action="reset-password"') == 1
    reset = f"{HOME}/api/team/members/{ids[0]}/password-reset"
    denied = await manager.post(reset, json={}, headers=SAME_ORIGIN)
    assert denied.status_code == 403 and denied.json()["error"]["code"] == "ERR-AUTH-003"
    assert (await superadmin.post(reset, json={}, headers=SAME_ORIGIN)).status_code == 200
    assert "Назначен хранитель архива записок" in (await manager.get(f"{HOME}/changes")).text

    # Раздел выключен — назначить нельзя, снять можно; сам суперадмин хранителем не станет.
    assert (await put(superadmin, superadmin_id, True)).status_code == 409
    await _hotel(portal_hotel.tenant_id, enabled=False)
    assert (await put(superadmin, ids[2], True)).status_code == 404
    assert (await put(superadmin, ids[0], False)).status_code == 200
    actor = StaffActor(user_id=superadmin_id, display_name="Основатель", login="SUPR")
    assert not await set_memo_archive_keeper(
        ids[0], portal_hotel.tenant_id, keeper=False, actor=actor
    )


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
