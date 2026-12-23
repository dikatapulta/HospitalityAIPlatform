"""`проверка.py` на редкой записке и испорченном архиве (#1700): ответ проверяющему, а не
трассировка или ложное «не читается». Подмена подписи — `test_memos_archive_verify_unit.py`."""

# ruff: noqa: F811

from __future__ import annotations

import hashlib
import json
import uuid
import zipfile
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from hospitality.shared.db import session_scope
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import memos_archive_verify as verify
from hospitality.staff_portal.tests.conftest import PortalHotel
from hospitality.staff_portal.tests.test_memos_archive_verify import (
    People,
    _archive,
    _by_passwords,
    people,  # noqa: F401  (фикстура для pytest)
)
from hospitality.staff_portal.tests.test_memos_screens import (
    app,  # noqa: F401  (фикстура для pytest)
    fake_push,  # noqa: F401  (фикстура для pytest)
    shared_redis,  # noqa: F401  (фикстура для pytest)
    stand,  # noqa: F401  (фикстура для pytest)
)
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура для pytest)


def test_title_or_text_starting_with_deposit_is_not_refund_fields() -> None:
    """Части «deposit:» — только хвост после маршрута: тема и текст с теми же буквами в начале
    поля возврата не дают (до #1700 — KeyError `rule`, «не читается» у исправной записки)."""
    memo = {"content": ["memo", "", "deposit: банкет 12.03", "deposit:rule:7:50", "", "", "1:x"]}
    assert verify.deposit_cells(memo) == []


def _zip(path: Path, files: dict[str, bytes]) -> Path:
    sums = [f"{hashlib.sha256(body).hexdigest()}  {name}" for name, body in files.items()]
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as package:
        for name, body in files.items():
            package.writestr(name, body)
        package.writestr(verify.CHECKSUMS, "\n".join(sums) + "\n")
    return path


def test_damaged_zip_is_named_not_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Байт, испорченный на флешке, — «файл повреждён» и код 1, а не трассировка `zlib.error`
    или `BadZipFile` с кодом 1, который проверяющий не отличит от несходящейся подписи."""
    name = f"{verify.EVIDENCE_DIR}/0001.json"
    path = _zip(tmp_path / "архив.zip", {name: json.dumps({"format": verify.FORMAT}).encode() * 50})
    with zipfile.ZipFile(path) as package:
        entry = package.getinfo(name)
    raw = bytearray(path.read_bytes())
    start = entry.header_offset + 30 + len(entry.filename.encode()) + len(entry.extra)
    raw[start + entry.compress_size // 2] ^= 0xFF
    path.write_bytes(bytes(raw))
    assert verify.run(path, show_text=False) == 1
    out = capsys.readouterr().out
    assert f"файл повреждён: {name}" in out
    assert f"{name}: не читается (файл повреждён)" in out


def test_macos_service_files_are_not_memos(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """«._0001.json» рядом с запиской — служебный файл macOS на exFAT: не «не читается»."""
    for folder in (verify.EVIDENCE_DIR, verify.SHEETS_DIR):
        (tmp_path / folder).mkdir()
    (tmp_path / verify.EVIDENCE_DIR / "._0001.json").write_bytes(b"\x00\x05\x16\x07")
    (tmp_path / verify.SHEETS_DIR / "._0001.html").write_bytes(b"\x00\x05\x16\x07")
    (tmp_path / verify.CHECKSUMS).write_text("")
    assert verify.run(tmp_path, show_text=False) == 0
    assert "не читается" not in capsys.readouterr().out


def test_key_without_binding_date_is_named(capsys: pytest.CaptureFixture[str]) -> None:
    """Дата привязки у ключа обязательна (`DeviceEvidence.bound_at`): нет её — файл правлен,
    и это расхождение, а не трассировка из списка ключей."""
    device = {"public_key": "AAAA", "label": "iPhone · Safari", "bound_at": None}
    memo = {
        "signatures": [{"user_id": "u", "name": "Айгуль", "device": device}],
        "acknowledgements": [],
    }
    problems = verify._devices([memo])
    assert problems == [f"у ключа {verify.fingerprint('AAAA')} нет даты привязки"]
    assert f"Внимание: {problems[0]}" in capsys.readouterr().out


async def test_password_memo_edited_in_database_is_named(
    stand: dict[str, AsyncClient],
    portal_hotel: PortalHotel,
    people: People,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Всё подтверждено паролями, содержимое правлено в базе: ключу сверять нечего, лист собран
    из той же правленой строки — правку называет отметка программы `content_intact`, и код 1
    (до #1700 — «Лист: совпадает», «других расхождений: 0», код 0)."""
    memo_id = await _by_passwords(stand, portal_hotel, people)
    with tenant_context(portal_hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(
                text("UPDATE memos SET based_on_id = id WHERE id = :id"),
                {"id": uuid.UUID(memo_id)},
            )
    path = await _archive(stand, tmp_path)
    assert verify.main([str(path)]) == 1
    out = capsys.readouterr().out
    assert f"  Лист: {verify.EDITED_IN_DATABASE}" in out
    assert "— не сходится" not in out and "других расхождений: 1." in out
