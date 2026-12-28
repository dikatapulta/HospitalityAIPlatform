"""Вложения записки на листе печати и в архиве месяца (spec 0077 §5.2, spec 0088 §4–§4.1;
#1369, PR 9б).

Прикрепляет файлы модуль (`memos_api.attach_file`): экраны прикрепления — PR 9в. Лист —
«Приложения» с размером и полной суммой SHA-256; архив — файлы в «вложения/», формат 5;
`проверка.py` отдельным процессом сверяет каждый файл с подписанной суммой и называет
подмену файла, списка и «Приложений» на листе.
"""

# ruff: noqa: F811

from __future__ import annotations

import hashlib
import json
import uuid
import zipfile
from datetime import timedelta
from pathlib import Path

from httpx import AsyncClient
from sqlalchemy import text

from hospitality.modules.memos import api as memos_api
from hospitality.platform.config import mutate_tenant_config
from hospitality.platform.file_content import encrypt_object
from hospitality.platform.files import UploadedFile
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.config import file_encryption_key_bytes, get_settings
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.ports.file_storage import FileStoragePort, get_file_storage
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import memos_archive_evidence as evidence
from hospitality.staff_portal import memos_archive_file, memos_attachments
from hospitality.staff_portal import memos_archive_verify as verify
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.tests.conftest import HOTEL_NAME, HOTEL_SLUG, PortalHotel
from hospitality.staff_portal.tests.test_memos_archive import (
    MARCH,
    _download,
    _files,
    _rows,
    _shift,
)
from hospitality.staff_portal.tests.test_memos_archive_verify import (
    People,
    _archive,
    _by_phone,
    _draft,
    _json,
    _repacked,
    _unpacked,
    _verify,
    people,  # noqa: F401  (фикстура для pytest)
)
from hospitality.staff_portal.tests.test_memos_screens import (
    MEMOS,
    app,  # noqa: F401  (фикстура для pytest)
    fake_push,  # noqa: F401  (фикстура для pytest)
    shared_redis,  # noqa: F401  (фикстура для pytest)
    stand,  # noqa: F401  (фикстура для pytest)
)
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура для pytest)
from tests.test_file_content import make_png

PDF = b"%PDF-1.4\n% commercial offer: 40 towels\n"
# Двоеточие и «?» имя хранит как есть, а папка Windows такого имени файла не примет.
OFFER = "Счёт №5: мебель?.pdf"
OFFER_FILE = "1 Счёт №5_ мебель_.pdf"


async def _attach(
    hotel: PortalHotel, author: uuid.UUID, memo_id: str, data: bytes, name: str
) -> None:
    async with platform_session_scope() as session:
        await mutate_tenant_config(
            session,
            hotel.tenant_id,
            lambda config: config.model_copy(update={"memo_attachments_enabled": True}),
        )
    staff = StaffContext(
        session_id=uuid.uuid4(),
        user_id=author,
        display_name="Айгуль Автор",
        is_platform_admin=False,
        tenant_id=hotel.tenant_id,
        tenant_slug=HOTEL_SLUG,
        tenant_name=HOTEL_NAME,
        role_key=StaffRole.STAFF,
    )
    with tenant_context(hotel.tenant_id):
        await memos_api.attach_file(staff, uuid.UUID(memo_id), data, name)


async def _approved_with_files(
    stand: dict[str, AsyncClient], hotel: PortalHotel, people: People
) -> str:
    """Записка с КП и фото, подписанная телефонами всех трёх, — в закончившемся месяце."""
    memo_id = await _draft(stand["author"], people.boss, [people.signer])
    await _attach(hotel, people.author, memo_id, PDF, OFFER)
    await _attach(hotel, people.author, memo_id, make_png(), "фото поломки.jpg")
    await _by_phone(stand["author"], memo_id, {"kind": "send"}, people.phone)
    await _by_phone(stand["signer"], memo_id, {"kind": "sign"}, people.signer_phone)
    status = await _by_phone(stand["boss"], memo_id, {"kind": "sign"}, people.boss_phone)
    assert status == "approved"
    await _shift(hotel, memo_id, sent=MARCH, done=MARCH + timedelta(hours=1))
    return memo_id


async def _swap_stored_file(hotel: PortalHotel, memo_id: str, data: bytes) -> None:
    """Подмена файла на томе тем, у кого есть ключ шифрования (§5.2, «Отвергнуто»)."""
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            file_id = (
                await session.execute(
                    text(
                        "SELECT file_id FROM memo_attachments WHERE memo_id = :id AND position = 1"
                    ),
                    {"id": uuid.UUID(memo_id)},
                )
            ).scalar_one()
            row = await session.get(UploadedFile, file_id)
            assert row is not None
            key = file_encryption_key_bytes(get_settings())
            assert key is not None
            blob = encrypt_object(data, key, row.storage_key)
            await get_file_storage().put(row.storage_key, blob, row.content_type)


async def test_archive_carries_the_files_and_the_script_checks_them(
    stand: dict[str, AsyncClient],
    portal_hotel: PortalHotel,
    people: People,
    fake_file_storage: FileStoragePort,
    tmp_path: Path,
) -> None:
    memo_id = await _approved_with_files(stand, portal_hotel, people)
    path = await _archive(stand, tmp_path)
    [(proofs_name, proofs)] = _json(path).items()
    stem = Path(proofs_name).stem
    offer_sum = hashlib.sha256(PDF).hexdigest()
    [offer, photo] = proofs["attachments"]
    assert proofs["format"] == 10 == evidence.ARCHIVE_FORMAT
    assert offer == {
        "position": 1,
        "name": OFFER,
        "path": f"вложения/{stem}/{OFFER_FILE}",
        "size_bytes": len(PDF),
        "sha256": offer_sum,
    }
    assert photo["path"] == f"вложения/{stem}/2 фото поломки.webp"
    assert proofs["content"][-2:] == [
        f"attachment:{offer_sum}:{OFFER}",
        f"attachment:{photo['sha256']}:фото поломки.webp",
    ]
    files = _files(await _download(stand["stranger"]))
    assert files[offer["path"]] == PDF
    assert hashlib.sha256(files[photo["path"]]).hexdigest() == photo["sha256"]
    sums = files[verify.CHECKSUMS].decode()
    assert f"{offer_sum}  {offer['path']}" in sums
    register = _rows(files[memos_archive_file.REGISTER_CSV])
    assert register[1][texts.ARCHIVE_COLUMNS.index("Вложения")] == "2"
    sheet = files[f"{verify.SHEETS_DIR}/{stem}.html"].decode()
    assert "<h2>Приложения:</h2>" in sheet
    assert (
        '<li>1. <span class="memo-paper-file">Счёт №5: мебель?.pdf</span> — 1 КБ, SHA-256: '
        f'<span class="memo-paper-sum">{offer_sum}</span></li>'
    ) in sheet
    # Печать из кабинета — тот же лист.
    printed = (await stand["author"].get(f"{MEMOS}/{memo_id}/print")).text
    assert f'<span class="memo-paper-sum">{offer_sum}</span>' in printed

    folder = _unpacked(path)
    for arguments in ((), (path,)):
        done = _verify(folder / evidence.VERIFY_SCRIPT, *arguments, code=0, tmp_path=tmp_path)
        lines = done.stdout.splitlines()
        assert "  Лист: совпадает с доказательствами" in lines
        assert "  Вложения: 2, файлы те, что подписаны" in lines
        assert lines[-1].startswith("Итого: записок 1; «сходится»: 3; ")
    shown = _verify(folder / evidence.VERIFY_SCRIPT, "--text", code=0, tmp_path=tmp_path).stdout
    assert f"    Приложение 1: {OFFER}, SHA-256: {offer_sum}" in shown.splitlines()
    guide = files[evidence.VERIFY_GUIDE].decode()
    assert "формат архива 10" in guide and "«вложения»" in guide


async def test_replaced_file_list_or_sheet_is_named(
    stand: dict[str, AsyncClient],
    portal_hotel: PortalHotel,
    people: People,
    fake_file_storage: FileStoragePort,
    tmp_path: Path,
) -> None:
    await _approved_with_files(stand, portal_hotel, people)
    path = await _archive(stand, tmp_path)
    [(proofs_name, proofs)] = _json(path).items()
    raw = json.dumps(proofs).encode()
    sheet_name = f"{verify.SHEETS_DIR}/{Path(proofs_name).stem}.html"
    offer = proofs["attachments"][0]["path"]
    with zipfile.ZipFile(path) as package:
        sheet = package.read(sheet_name).decode()

    def answer(changed: dict[str, bytes | None], expected: str) -> None:
        done = _verify(
            _unpacked(path) / evidence.VERIFY_SCRIPT,
            _repacked(path, changed),
            code=1,
            tmp_path=tmp_path,
        )
        assert expected in done.stdout, done.stdout

    answer({offer: PDF + b"%"}, f"файл вложения 1 «{OFFER}» не тот, что подписан")
    answer({offer: None}, f"файла вложения 1 «{OFFER}» в архиве нет")
    assert sheet.count("№5: мебель?") == 1
    renamed = sheet.replace("№5: мебель?", "№6: мебель?")
    answer({sheet_name: renamed.encode()}, "«Приложения» на листе не те")
    answer({sheet_name: _drop_first_file(sheet).encode()}, "«Приложения» на листе не те")
    swapped = json.loads(raw)
    swapped["attachments"].reverse()
    answer({proofs_name: json.dumps(swapped).encode()}, "список вложений в доказательствах")
    outside = json.loads(raw)
    outside["attachments"][0]["path"] = sheet_name
    answer({proofs_name: json.dumps(outside).encode()}, f"файла вложения 1 «{OFFER}» в архиве нет")


def _drop_first_file(sheet: str) -> str:
    start = sheet.index("<li>1. ")
    return sheet[:start] + sheet[sheet.index("</li>", start) + len("</li>") :]


async def test_file_swapped_in_storage_does_not_match_on_paper_or_in_archive(
    stand: dict[str, AsyncClient],
    portal_hotel: PortalHotel,
    people: People,
    fake_file_storage: FileStoragePort,
    tmp_path: Path,
) -> None:
    """Подменённый на томе файл: лист говорит «текст или вложения изменены», подписи
    в архиве не сходятся, реестр отмечает правку."""
    memo_id = await _approved_with_files(stand, portal_hotel, people)
    printed = (await stand["author"].get(f"{MEMOS}/{memo_id}/print")).text
    assert texts.CONTENT_CHANGED_WITH_FILES not in printed
    await _swap_stored_file(portal_hotel, memo_id, b"%PDF-1.4\n% another offer\n")

    printed = (await stand["author"].get(f"{MEMOS}/{memo_id}/print")).text
    assert f'<p class="memo-paper-alert">{texts.CONTENT_CHANGED_WITH_FILES}</p>' in printed
    path = await _archive(stand, tmp_path)
    done = _verify(_unpacked(path) / evidence.VERIFY_SCRIPT, path, code=1, tmp_path=tmp_path)
    assert done.stdout.count("— не сходится: подписано не это") == 3
    [memo] = _json(path).values()
    assert memo["content_intact"] is False
    register = _rows(_files(await _download(stand["stranger"]))[memos_archive_file.REGISTER_CSV])
    assert register[1][texts.ARCHIVE_COLUMNS.index("Текст изменён после отправки")] == "да"


def test_size_on_paper() -> None:
    assert memos_attachments.size_text(38) == "1 КБ"
    assert memos_attachments.size_text(340 * 1024) == "340 КБ"
    assert memos_attachments.size_text(int(2.3 * 1024 * 1024)) == "2,3 МБ"
    assert memos_attachments.size_text(10 * 1024 * 1024) == "10 МБ"
