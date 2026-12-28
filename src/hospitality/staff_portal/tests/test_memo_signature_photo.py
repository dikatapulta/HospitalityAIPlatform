"""«Загрузить фото подписи» в кабинете (spec 0077 §4.1, #1881).

Снимок задаёт только сам вошедший и только себе; замена — с паролем кабинета, как у штрихов.
Карточка, печатный лист и архив месяца показывают оба вида рядом, а записка, подписанная
штрихами, после загрузки снимка выглядит прежней. Рисунок лежит в самой странице: адреса, по
которому его можно скачать, нет.
"""

# ruff: noqa: F811

from __future__ import annotations

import base64
import io
import json
import re
import subprocess
import sys
import uuid
import zipfile
from datetime import timedelta
from pathlib import Path

import pytest
from httpx import AsyncClient, Response
from PIL import Image
from structlog.testing import capture_logs

from hospitality.modules.memos import api as memos_api
from hospitality.platform.models import StaffRole
from hospitality.staff_portal import browser, memos
from hospitality.staff_portal import memos_archive_evidence as evidence
from hospitality.staff_portal.tests.conftest import PortalHotel
from hospitality.staff_portal.tests.test_memos_archive import (
    MARCH,
    _download,
    _files,
    _keeper,
    _shift,
)
from hospitality.staff_portal.tests.test_memos_attachments_paper import _attach
from hospitality.staff_portal.tests.test_memos_screens import (
    API,
    HOME,
    MEMOS,
    SAME_ORIGIN,
    STROKES,
    _confirmed,
    _draft,
    _hotel,
    _member,
    app,  # noqa: F401  (фикстура для pytest)
    shared_redis,  # noqa: F401  (фикстура для pytest)
    stand,  # noqa: F401  (фикстура для pytest)
)
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура для pytest)
from tests.test_file_content import make_png
from tests.test_file_signature import make_signature, png_bytes
from tests.test_staff_auth import PASSWORD

PAGE = f"{MEMOS}/signature"
SAMPLE = f"{API}/signature/sample"
PICTURE = re.compile(r'<img src="data:image/png;base64,([^"]+)" width="(\d+)" height="(\d+)"')
PAGE_CSP = "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'"


def _body(data: bytes, **extra: object) -> dict[str, object]:
    return {"image": base64.b64encode(data).decode(), **extra}


async def _send(client: AsyncClient, data: bytes, **extra: object) -> Response:
    return await client.post(f"{SAMPLE}/photo", json=_body(data, **extra), headers=SAME_ORIGIN)


def _reason(response: Response) -> tuple[int, str, str | None]:
    error = response.json()["error"]
    details = error.get("details") or [{}]
    return response.status_code, error["code"], details[0].get("reason")


async def test_replacing_with_a_photo_needs_the_password(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    author = stand["author"]
    await _member(author, portal_hotel, "Айгуль Автор")  # образец штрихами уже есть
    photo = png_bytes(make_signature())

    assert _reason(await _send(author, photo)) == (403, "ERR-AUTH-017", "password")
    wrong = await _send(author, photo, password="wrong-pass")
    assert _reason(wrong) == (403, "ERR-AUTH-017", "password")
    assert "<polyline" in (await author.get(PAGE)).text

    with capture_logs() as logs:
        saved = await _send(author, photo, password=PASSWORD)
    assert saved.json() == {"ok": True}
    assert base64.b64encode(photo).decode()[:40] not in str(logs)
    page = await author.get(PAGE)
    assert "<polyline" not in page.text
    [(encoded, width, height)] = PICTURE.findall(page.text)
    with Image.open(io.BytesIO(base64.b64decode(encoded))) as image:
        assert (image.format, image.size) == ("PNG", (int(width), int(height)))
    assert page.headers["cache-control"] == "no-store"

    # Обратно на штрихи — то же правило.
    bare = await author.post(SAMPLE, json={"strokes": STROKES}, headers=SAME_ORIGIN)
    assert _reason(bare) == (403, "ERR-AUTH-017", "password")
    drawn = {"strokes": STROKES, "password": PASSWORD}
    assert (await author.post(SAMPLE, json=drawn, headers=SAME_ORIGIN)).json() == {"ok": True}
    assert "<polyline" in (await author.get(PAGE)).text


async def test_only_the_signed_in_person_sets_only_their_own(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    """Чужого сотрудника назвать нечем: ни в теле, ни в адресе, ни у менеджера."""
    await _hotel(portal_hotel.tenant_id)
    victim_id = await _member(stand["author"], portal_hotel, "Айгуль Автор")
    manager = stand["boss"]
    await _member(manager, portal_hotel, "Менеджер", StaffRole.MANAGER)
    photo = png_bytes(make_signature())

    named = await _send(manager, photo, password=PASSWORD, user_id=str(victim_id))
    assert named.status_code == 422  # лишнее поле
    for path in (
        f"{SAMPLE}/{victim_id}/photo",
        f"{HOME}/api/team/members/{victim_id}/signature-sample",
        f"{HOME}/api/team/members/{victim_id}/sample/photo",
    ):
        tried = await manager.post(path, json=_body(photo), headers=SAME_ORIGIN)
        assert tried.status_code == 404, path
    assert (await _send(manager, photo, password=PASSWORD)).status_code == 200
    assert "<polyline" in (await stand["author"].get(PAGE)).text

    # Без входа и с чужого сайта — тоже нельзя.
    assert (await _send(stand["stranger"], photo)).status_code in (401, 403)
    foreign = await manager.post(
        f"{SAMPLE}/photo", json=_body(photo), headers={"origin": "https://evil.example"}
    )
    assert _reason(foreign)[1] == "ERR-AUTH-009"
    await _hotel(portal_hotel.tenant_id, enabled=False)
    assert (await _send(manager, photo, password=PASSWORD)).status_code == 404


async def test_bad_photos_are_named_and_change_nothing(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    author = stand["author"]
    await _member(author, portal_hotel, "Айгуль Автор")
    blank = png_bytes(Image.new("RGBA", (900, 360), (0, 0, 0, 0)))
    white = png_bytes(Image.new("RGB", (900, 360), "white"))
    huge = png_bytes(Image.new("1", (2500, 100)))
    for data, reason in (
        (b"%PDF-1.7", "not_image"), (blank, "blank"), (white, "solid"), (huge, "too_large"),
    ):  # fmt: skip
        refused = await _send(author, data, password=PASSWORD)
        assert _reason(refused) == (422, "ERR-PLATFORM-002", reason)
        assert f"photo_{reason}" in memos.MESSAGES  # у каждой причины есть текст
    assert (await _send(author, b"x" * 600_000, password=PASSWORD)).status_code == 422
    not_base64 = {"image": "Ж" * 40, "password": PASSWORD}
    odd = await author.post(f"{SAMPLE}/photo", json=not_base64, headers=SAME_ORIGIN)
    assert odd.status_code == 422
    assert "<polyline" in (await author.get(PAGE)).text


async def _signed_by_both_kinds(
    stand: dict[str, AsyncClient], hotel: PortalHotel
) -> tuple[str, uuid.UUID]:
    """Автор отправил штрихами, согласующий подписал снимком; потом снимок загрузил и автор."""
    await _hotel(hotel.tenant_id)
    author, boss = stand["author"], stand["boss"]
    await _member(author, hotel, "Айгуль Автор")
    boss_id = await _member(boss, hotel, "Ерлан Старший", StaffRole.SENIOR)
    photo = png_bytes(make_signature())
    assert (await _send(boss, photo, password=PASSWORD)).status_code == 200
    memo_id = await _draft(author, boss_id, [])
    assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"
    assert await _confirmed(boss, memo_id, {"kind": "sign"}) == "approved"
    assert (await _send(author, photo, password=PASSWORD)).status_code == 200
    return memo_id, boss_id


async def test_card_and_print_show_both_kinds(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    memo_id, _ = await _signed_by_both_kinds(stand, portal_hotel)
    card = await stand["author"].get(f"{MEMOS}/{memo_id}")
    sheet = await stand["author"].get(f"{MEMOS}/{memo_id}/print")
    for page in (card, sheet):
        # Штрихи автора на месте, хотя его нынешний образец — уже снимок.
        assert page.text.count("<polyline") == len(STROKES)
        assert len(PICTURE.findall(page.text)) == 1
        assert page.headers["content-security-policy"] == PAGE_CSP == browser.SIGNATURE_PAGE_CSP
        assert page.headers["cache-control"] == "no-store"
    assert 'alt="Подпись: Ерлан Старший"' in card.text and "memo-sample-photo" in card.text
    assert re.search(
        r'<span class="memo-paper-ink">\s*<img src="data:image/png;base64,', sheet.text
    )
    # Прочим страницам кабинета `data:` не нужен — их политика прежняя.
    waiting = await stand["author"].get(f"{MEMOS}/waiting")
    assert (
        waiting.headers["content-security-policy"] == "default-src 'self'; frame-ancestors 'none'"
    )
    # Посторонний подписи не видит.
    await _member(stand["stranger"], portal_hotel, "Посторонний")
    assert (await stand["stranger"].get(f"{MEMOS}/{memo_id}")).status_code == 404


async def test_print_with_attachments_still_shows_the_photo(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, fake_file_storage: object
) -> None:
    """Печатный лист записки с вложениями — той же страницей: послабление CSP под листы
    приложений (#1879) не вправе вытеснить `data:`, иначе подпись с фото молча пропадёт."""
    await _hotel(portal_hotel.tenant_id)
    author, boss = stand["author"], stand["boss"]
    author_id = await _member(author, portal_hotel, "Айгуль Автор")
    boss_id = await _member(boss, portal_hotel, "Ерлан Старший", StaffRole.SENIOR)
    photo = png_bytes(make_signature())
    assert (await _send(author, photo, password=PASSWORD)).status_code == 200
    memo_id = await _draft(author, boss_id, [])
    await _attach(portal_hotel, author_id, memo_id, make_png(), "фото поломки.jpg")
    assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"
    sheet = await author.get(f"{MEMOS}/{memo_id}/print")
    assert "фото поломки" in sheet.text and len(PICTURE.findall(sheet.text)) == 1
    images = re.search(r"img-src ([^;]+)", sheet.headers["content-security-policy"])
    assert images is not None and "data:" in images.group(1).split()


async def test_archive_carries_both_kinds_and_verifies(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, tmp_path: Path
) -> None:
    """Лист архива несёт снимок внутри файла, проверка без программы сходится."""
    memo_id, _ = await _signed_by_both_kinds(stand, portal_hotel)
    await _keeper(portal_hotel, await _member(stand["stranger"], portal_hotel, "Хранитель"))
    await _shift(portal_hotel, memo_id, sent=MARCH, done=MARCH + timedelta(hours=1))
    response = await _download(stand["stranger"])
    files = _files(response)
    [name] = [name for name in files if name.startswith("записки/")]
    page = files[name].decode()
    assert page.count("<polyline") == len(STROKES) and len(PICTURE.findall(page)) == 1
    assert not re.search(r'(?:href|src)="(?!data:)', page)  # наружу лист не ходит
    # В доказательствах картинок нет: подпись подтверждает пароль или ключ, а не рисунок.
    [proofs] = [files[name] for name in files if name.startswith("доказательства/")]
    assert "png" not in json.dumps(json.loads(proofs)).lower()

    with zipfile.ZipFile(io.BytesIO(response.content)) as package:
        package.extractall(tmp_path)
    checked = subprocess.run(  # noqa: S603 — свой python и скрипт из своего архива
        [sys.executable, evidence.VERIFY_SCRIPT], cwd=tmp_path, capture_output=True, text=True
    )
    assert checked.returncode == 0, checked.stdout + checked.stderr


async def test_manager_resets_a_photo_too(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    author, manager = stand["author"], stand["boss"]
    author_id = await _member(author, portal_hotel, "Айгуль Автор")
    await _member(manager, portal_hotel, "Менеджер", StaffRole.MANAGER)
    photo = png_bytes(make_signature())
    assert (await _send(author, photo, password=PASSWORD)).status_code == 200
    reset = await manager.post(
        f"{HOME}/api/team/members/{author_id}/signature-reset",
        json={"password": PASSWORD},
        headers=SAME_ORIGIN,
    )
    assert reset.status_code == 200, reset.text
    assert not PICTURE.search((await author.get(PAGE)).text)
    # Образца больше нет — снова первый, без пароля.
    assert (await _send(author, photo)).json() == {"ok": True}


def test_screen_texts_offer_both_ways() -> None:
    assert list(memos.SAMPLE_WAYS) == ["draw", "photo"]
    drawing = memos_api.SignatureImage(png=b"\x89PNG", width=3, height=2)
    assert memos.sample_view(drawing) == {
        "picture": "data:image/png;base64,iVBORw==",
        "width": 3,
        "height": 2,
    }


@pytest.mark.parametrize("key", ["photo_pdf", "photo_missing", "photo_not_found"])
def test_browser_refusals_have_texts(key: str) -> None:
    assert memos.MESSAGES[key].endswith(".")
