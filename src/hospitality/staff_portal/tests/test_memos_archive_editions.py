"""Архив записки с доработкой (spec 0095 §5.2, #1957; формат 11): файл кабинета целиком и
`проверка.py` по нему. Лист записки — последняя редакция, прежняя — приложением: свой лист с
подписями под ней и её файлы; подмена листа, файла и доказательств прежней редакции названа.
Архивы прежних форматов читает та же проверка.

F811 отключён на файл: фикстуры модуля реимпортированы, и параметр теста обязан называться
как они — так pytest связывает их.
"""

# ruff: noqa: F811

from __future__ import annotations

import io
import json
import uuid
import zipfile
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.tests.banquet import config_of
from hospitality.modules.memos.tests.conftest import (  # noqa: F401  (фикстуры модуля)
    IP,
    Hotel,
    act,
    fake_redis,
    hotel,
    sent_memo,
)
from hospitality.modules.memos.tests.revisions import (
    EDITED,
    NEW_PDF,
    PDF,
    approve,
    assign,
    edit,
    revise,
    sent_with_file,
    set_up,
    sign,
    stage_file,
)
from hospitality.modules.memos.tests.test_acknowledgements import _device
from hospitality.modules.memos.tests.test_archive import (  # noqa: F401  (фикстура хранителя)
    MARCH,
    MARCH_START,
    _shift,
    keeper,
)
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import memos_archive_file, memos_archive_verify
from hospitality.staff_portal.tests.test_memos_archive_verify_faults import _zip
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура хранилища)
from tests.test_staff_auth import PASSWORD

Files = dict[str, bytes]
FOLDER = "вложения/{stem}/редакция 1/"


async def _archive(hotel: Hotel, keeper: StaffContext) -> Files:
    """Файл месяца тем же сборщиком, что у кабинета, — распакованным."""
    config = await config_of(hotel)
    with tenant_context(hotel.tenant_id):
        request = await memos_api.begin_archive(keeper, MARCH)
        answer = memos_api.PasswordAnswer(
            challenge_id=request.challenge_id, password=PASSWORD, client_ip=IP
        )
        file = await memos_api.complete_archive(
            keeper,
            MARCH,
            answer,
            lambda month, read: memos_archive_file.build(keeper, config, month, read),
        )
    with zipfile.ZipFile(io.BytesIO(file.content)) as package:
        return {name: package.read(name) for name in package.namelist()}


async def _finish(hotel: Hotel, memo_id: uuid.UUID) -> None:
    moment = MARCH_START + timedelta(days=3)
    await _shift(hotel, memo_id, sent_at=moment - timedelta(hours=1), decided_at=moment)


async def _edited_memo(hotel: Hotel) -> None:
    """Этап 1 (он же утверждающий) подписал, этап 2 поручил автору, тот заменил счёт; этап 1
    подтвердил правку; всё — ключами."""
    a, b, boss = hotel.signer_a, hotel.signer_b, hotel.boss
    await set_up(hotel, a)
    keys = {staff.user_id: await _device(staff) for staff in (a, b, boss)}
    memo_id = await sent_with_file(hotel)
    await act(hotel, a, memo_id, memos_api.SignIntent(), device=keys[a.user_id])
    await assign(hotel, b, memo_id, hotel.author)
    new_file = await stage_file(hotel, hotel.author, memo_id, NEW_PDF, "Счёт 2.pdf")
    changed = edit(title="Закупка 42 полотенец", attachment_ids=[new_file])
    await revise(hotel, hotel.author, memo_id, changed, device=hotel.author_device)
    await approve(hotel, a, memo_id, 2, device=keys[a.user_id])
    await sign(hotel, b, memo_id, 2, device=keys[b.user_id])
    await sign(hotel, boss, memo_id, 2, device=keys[boss.user_id])
    await _finish(hotel, memo_id)


def _check(files: Files, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    """Ответ `проверка.py`; суммы файлов пересчитаны: подмену ищет не `контрольные-суммы.txt`."""
    body = {name: data for name, data in files.items() if name != memos_archive_verify.CHECKSUMS}
    path = _zip(tmp_path / "архив.zip", body)
    capsys.readouterr()
    code = memos_archive_verify.main(["--text", str(path)])
    return code, capsys.readouterr().out


def _only(files: Files, prefix: str) -> str:
    [name] = [name for name in files if name.startswith(prefix)]
    return name


async def test_previous_revision_is_an_attachment_and_everything_matches(
    hotel: Hotel, keeper: StaffContext, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    await _edited_memo(hotel)
    files = await _archive(hotel, keeper)
    sheet_name = _only(files, "записки/")
    stem = Path(sheet_name).stem
    folder = FOLDER.format(stem=stem)
    edition_name = f"{folder}{stem} редакция 1.html"
    # Убранный счёт — в папке прежней редакции, новый — у записки; каждый файл один раз.
    assert {name: body for name, body in files.items() if name.startswith("вложения/")} == {
        f"вложения/{stem}/1 Счёт 2.pdf": NEW_PDF,
        f"{folder}1 Счёт.pdf": PDF,
        edition_name: files[edition_name],
    }
    sheet, edition = files[sheet_name].decode(), files[edition_name].decode()
    assert "Закупка 42 полотенец" in sheet and "2. " in sheet
    assert "Первая редакция от " in sheet and ", с подписями" in sheet
    assert "ПРЕЖНИЕ РЕДАКЦИИ" not in sheet and "ред. 2 подтверждена" in sheet
    assert "РЕДАКЦИЯ 1" in edition and "заменена редакцией 2" in edition
    assert "40 банных полотенец" in edition and "42" not in edition and "Счёт.pdf" in edition
    assert edition.count('class="memo-paper-ink"><svg') == 2  # автор и этап 1 — под ней

    code, said = _check(files, tmp_path, capsys)
    assert code == 0, said
    assert "Прежние редакции: приложено 1, совпадают с доказательствами" in said
    assert "Подтвердил(а) правку после своей подписи, ред. 2" in said
    assert "не сходится»: 0" in said and EDITED in said


async def test_every_forgery_of_the_previous_revision_is_named(
    hotel: Hotel, keeper: StaffContext, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    await _edited_memo(hotel)
    files = await _archive(hotel, keeper)
    stem = Path(_only(files, "записки/")).stem
    folder = FOLDER.format(stem=stem)
    sheet, evidence = f"{folder}{stem} редакция 1.html", f"доказательства/{stem}.json"
    proofs: dict[str, Any] = json.loads(files[evidence])

    def forged(change: Callable[[dict[str, Any]], object]) -> Files:
        copy = json.loads(json.dumps(proofs))
        change(copy)
        return {**files, evidence: json.dumps(copy, ensure_ascii=False).encode()}

    def without(name: str) -> Files:
        return {key: body for key, body in files.items() if key != name}

    text = files[sheet].decode().replace("40 банных", "90 банных").encode()
    main_sheet = files[f"записки/{stem}.html"].decode()
    line = main_sheet.replace('class="memo-paper-edition"', 'class="x"').encode()
    cases: list[tuple[Files, str]] = [
        ({**files, sheet: text}, "редакция 1: текст на листе не тот"),
        ({**files, f"{folder}1 Счёт.pdf": PDF + b"x"}, "«Счёт.pdf» не тот, что подписан"),
        (without(f"{folder}1 Счёт.pdf"), "«Счёт.pdf» в архиве нет"),
        (without(sheet), "редакция 1: листа в архиве нет"),
        ({**files, f"записки/{stem}.html": line}, "прежние редакции в «Приложениях» на листе"),
        (forged(lambda m: m["editions"].clear()), "названы не все"),
        (forged(lambda m: m["content"].__setitem__(3, "Другое")), "не продолжает предыдущую"),
        (
            forged(lambda m: m["revisions"][0]["content"].__setitem__(1, "malfunction")),
            "изменила не только заголовок, текст, поля и вложения",
        ),
        (
            forged(lambda m: m["approvals"][0].update(action=None, proof=None, device=None)),
            "утверждающий редакцию 2 не подтвердил",
        ),
        (
            forged(lambda m: m["approvals"][0].update(user_id=str(hotel.boss.user_id))),
            "подтвердил тот, кто раньше не подписывал",
        ),
    ]
    for changed, expected in cases:
        code, said = _check(changed, tmp_path, capsys)
        assert (code, expected in said) == (1, True), (expected, said)


async def test_archives_of_previous_formats_are_still_read(
    hotel: Hotel, keeper: StaffContext, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Записка без доработок устроена как в форматах 7–10: новая проверка их читает; формат,
    которого она не знает, назван."""
    await set_up(hotel)
    memo_id = await sent_memo(hotel, signers=(hotel.boss,))
    await act(hotel, hotel.boss, memo_id, memos_api.SignIntent())
    await _finish(hotel, memo_id)
    files = await _archive(hotel, keeper)
    name = _only(files, "доказательства/")
    proofs: dict[str, Any] = json.loads(files[name])
    for new in ("editions", "approvals"):
        del proofs[new]
    for number, expected in ((7, 0), (10, 0), (6, 1), (12, 1)):
        old = json.dumps({**proofs, "format": number}, ensure_ascii=False).encode()
        code, said = _check({**files, name: old}, tmp_path, capsys)
        assert (code, "неизвестен" in said) == (expected, bool(expected)), said
