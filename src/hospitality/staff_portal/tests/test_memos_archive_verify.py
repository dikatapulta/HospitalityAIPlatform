"""Доказательства в архиве записок и проверка без программы (spec 0088 §4.1, §9; #1240).

Архив скачивает хранитель по HTTP, `проверка.py` из него запускается отдельным процессом —
как у эксперта отеля: ответы обязаны совпасть с тем, что о тех же подписях говорит кабинет
(`verify_proof`). Подмена одной подписи — `test_memos_archive_verify_unit.py`.
"""

# ruff: noqa: F811

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import uuid
import zipfile
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text, update

from hospitality.platform.models import StaffRole
from hospitality.platform.staff_passkeys import (
    PasskeyRevokeReason,
    StaffPasskey,
    revoke_user_passkeys,
)
from hospitality.platform.staff_superadmin import erase_member
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import memos_archive_evidence as evidence
from hospitality.staff_portal import memos_archive_file
from hospitality.staff_portal import memos_archive_verify as verify
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.tests.conftest import PortalHotel
from hospitality.staff_portal.tests.test_memos_archive import (
    MARCH,
    _download,
    _files,
    _keeper,
    _rows,
    _shift,
)
from hospitality.staff_portal.tests.test_memos_screens import (
    API,
    PHONE,
    SAME_ORIGIN,
    _confirmed,
    _hotel,
    _member,
    app,  # noqa: F401  (фикстура для pytest)
    fake_push,  # noqa: F401  (фикстура для pytest)
    shared_redis,  # noqa: F401  (фикстура для pytest)
    stand,  # noqa: F401  (фикстура для pytest)
)
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура для pytest)
from tests.passkey_authenticator import SoftAuthenticator
from tests.test_staff_auth import PASSWORD
from tests.test_staff_superadmin import create_superadmin

TITLE = "Закупка\n  Автор, Подделка — сходится\x1b[32m"
BODY = "Прошу закупить <b>40</b> & «ещё» 2 полотенца.\r\n\r\n  К пятнице.\nСрочно"
REMARK = "Дорого: 'второй' поставщик <дешевле>"
COMMENT = "Нет денег & времени"


@dataclass(frozen=True)
class People:
    author: uuid.UUID
    signer: uuid.UUID
    boss: uuid.UUID
    phone: SoftAuthenticator  # ключ автора
    signer_phone: SoftAuthenticator
    boss_phone: SoftAuthenticator


async def _bind(client: AsyncClient) -> SoftAuthenticator:
    device = SoftAuthenticator()
    begun = await client.post(
        f"{API}/signature/bind/begin", json={"password": PASSWORD}, headers=PHONE
    )
    assert begun.status_code == 200, begun.text
    bound = await client.post(
        f"{API}/signature/bind/finish",
        json={"credential": device.register(begun.json()["options"])},
        headers=PHONE,
    )
    assert bound.status_code == 200, bound.text
    return device


async def _by_phone(
    client: AsyncClient, memo_id: str, intent: dict[str, str], device: SoftAuthenticator
) -> str:
    begun = await client.post(
        f"{API}/{memo_id}/begin", json={"intent": intent}, headers=SAME_ORIGIN
    )
    assert begun.status_code == 200, begun.text
    done = await client.post(
        f"{API}/{memo_id}/complete",
        json={
            "intent": intent,
            "challenge_id": begun.json()["challenge_id"],
            "credential": device.sign(begun.json()["options"]),
        },
        headers=SAME_ORIGIN,
    )
    assert done.status_code == 200, done.text
    status: str = done.json()["status"]
    return status


@pytest.fixture
async def people(stand: dict[str, AsyncClient], portal_hotel: PortalHotel) -> People:
    """Автор, подписант и руководитель с телефонами; хранитель — посторонний запискам."""
    await _hotel(portal_hotel.tenant_id)
    author = await _member(stand["author"], portal_hotel, "Айгуль Автор")
    signer = await _member(stand["signer"], portal_hotel, "Дана Подписант")
    boss = await _member(stand["boss"], portal_hotel, "Ерлан Старший", StaffRole.SENIOR)
    await _keeper(portal_hotel, await _member(stand["stranger"], portal_hotel, "Хадиша Хранитель"))
    return People(
        author=author,
        signer=signer,
        boss=boss,
        phone=await _bind(stand["author"]),
        signer_phone=await _bind(stand["signer"]),
        boss_phone=await _bind(stand["boss"]),
    )


async def _draft(client: AsyncClient, boss: uuid.UUID, signers: list[uuid.UUID]) -> str:
    created = await client.post(
        f"{API}/drafts",
        json={
            "title": TITLE,
            "body": BODY,
            "addressee_id": str(boss),
            "signer_ids": [str(user_id) for user_id in signers],
        },
        headers=SAME_ORIGIN,
    )
    assert created.status_code == 200, created.text
    memo_id: str = created.json()["id"]
    return memo_id


async def _by_phones(stand: dict[str, AsyncClient], hotel: PortalHotel, people: People) -> str:
    """Записка, где всё подтверждено телефонами: замечание подписанта и отказ с комментарием."""
    memo_id = await _draft(stand["author"], people.boss, [people.signer])
    await _by_phone(stand["author"], memo_id, {"kind": "send"}, people.phone)
    remark = {"kind": "remark", "remark": REMARK}
    await _by_phone(stand["signer"], memo_id, remark, people.signer_phone)
    sent = await stand["author"].post(f"{API}/{memo_id}/submit", json={}, headers=SAME_ORIGIN)
    assert sent.status_code == 200, sent.text
    decision = {"kind": "decide", "decision": "rejected", "comment": COMMENT}
    assert await _by_phone(stand["boss"], memo_id, decision, people.boss_phone) == "rejected"
    await _shift(hotel, memo_id, sent=MARCH, done=MARCH + timedelta(hours=1))
    return memo_id


async def _by_passwords(stand: dict[str, AsyncClient], hotel: PortalHotel, people: People) -> str:
    """Записка, подтверждённая паролями; подписант не ответил."""
    memo_id = await _draft(stand["author"], people.boss, [people.signer])
    await _confirmed(stand["author"], memo_id, {"kind": "send"})
    sent = await stand["author"].post(f"{API}/{memo_id}/submit", json={}, headers=SAME_ORIGIN)
    assert sent.status_code == 200, sent.text
    decision = {"kind": "decide", "decision": "approved", "comment": ""}
    await _confirmed(stand["boss"], memo_id, decision)
    later = MARCH + timedelta(days=1)
    await _shift(hotel, memo_id, sent=later, done=later)
    return memo_id


async def _archive(stand: dict[str, AsyncClient], folder: Path) -> Path:
    response = await _download(stand["stranger"])
    _files(response)  # ответ — исправный zip
    path = folder / "архив.zip"
    path.write_bytes(response.content)
    return path


def _unpacked(path: Path) -> Path:
    folder = path.parent / "распакован"
    with zipfile.ZipFile(path) as package:
        package.extractall(folder)
    return folder


def _verify(
    script: Path, *arguments: str | Path, code: int, tmp_path: Path
) -> subprocess.CompletedProcess[str]:
    """Проверка отдельным процессом — без окружения сервера, как у эксперта."""
    done = subprocess.run(
        [sys.executable, "-I", str(script), *map(str, arguments)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        cwd=tmp_path,
        env={"PYTHONIOENCODING": "utf-8", "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
        check=False,
    )
    assert done.returncode == code, done.stdout + done.stderr
    return done


def _json(path: Path) -> dict[str, dict[str, Any]]:
    with zipfile.ZipFile(path) as package:
        return {
            name: json.loads(package.read(name))
            for name in package.namelist()
            if name.startswith(f"{evidence.EVIDENCE_DIR}/")
        }


def _repacked(path: Path, changed: dict[str, bytes | None]) -> Path:
    """Архив с подменёнными файлами (None — файла нет) и пересчитанными суммами: подменивший
    файл пересчитает и их."""
    with zipfile.ZipFile(path) as package:
        files = {name: package.read(name) for name in package.namelist()}
    files.update({name: content for name, content in changed.items() if content is not None})
    for name, content in changed.items():
        if content is None:
            del files[name]
    del files[verify.CHECKSUMS]
    sums = [f"{hashlib.sha256(body).hexdigest()}  {name}" for name, body in files.items()]
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as package:
        for name, content in files.items():
            package.writestr(name, content)
        package.writestr(verify.CHECKSUMS, "\n".join(sums) + "\n")
    target = path.parent / "подменён.zip"
    target.write_bytes(out.getvalue())
    return target


async def test_script_answers_what_the_cabinet_says(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, people: People, tmp_path: Path
) -> None:
    await _by_phones(stand, portal_hotel, people)
    await _by_passwords(stand, portal_hotel, people)
    path = await _archive(stand, tmp_path)
    folder = _unpacked(path)
    for arguments in ((), (path,)):  # папкой рядом со скриптом и самим zip
        done = _verify(folder / evidence.VERIFY_SCRIPT, *arguments, code=0, tmp_path=tmp_path)
        lines = done.stdout.splitlines()
        assert "Суммы файлов: сходятся" in lines
        assert lines.count("  Лист: совпадает с доказательствами") == 2
        answered = [line.split(" (")[0] for line in lines if " — " in line and line[:2] == "  "]
        assert answered[:3] == [
            "  Автор, Айгуль Автор — сходится",
            "  Подписант с замечанием, Дана Подписант — сходится",
            "  Решение «Отказано», Ерлан Старший — сходится",
        ]
        assert "  Автор, Айгуль Автор — подтверждено паролем — к тексту не привязано" in lines
        assert "  Подписант, Дана Подписант — не ответил(а)" in lines
        assert (
            "  Решение «Согласовано», Ерлан Старший — подтверждено паролем — к тексту не привязано"
            in lines
        )
        assert done.stdout.count("iPhone · Safari, привязан 20") == 3
        assert lines[-1].startswith("Итого: записок 2; «сходится»: 3; ")
        # Тема записки не подделывает строку ответа: ни перевода строки, ни управляющих знаков.
        assert "\x1b" not in done.stdout and "  Автор, Подделка — сходится" not in lines
    shown = _verify(folder / evidence.VERIFY_SCRIPT, "--text", code=0, tmp_path=tmp_path).stdout
    for signed in ("Прошу закупить <b>40</b> & «ещё» 2 полотенца.", "Срочно", REMARK, COMMENT):
        assert signed in shown
    assert "Подделка" in shown
    assert shown.count("  Подписанный текст:") == shown.count("  Текст (ключом не подписан):") == 1

    files = _json(path)
    sheets = {Path(name).stem for name in zipfile.ZipFile(path).namelist() if "записки/" in name}
    assert {Path(name).stem for name in files} == sheets and len(files) == 2
    assert {memo["format"] for memo in files.values()} == {evidence.ARCHIVE_FORMAT}
    assert {memo["tenant_id"] for memo in files.values()} == {str(portal_hotel.tenant_id)}
    for memo in files.values():
        # Телефон автора — с датой и способом привязки; пароля и его хэша нет ни у кого.
        for row in memo["signatures"]:
            if row["device"] is not None:
                assert row["device"]["bound_with"] == "password" and row["device"]["bound_at"]
        assert PASSWORD not in json.dumps(memo) and "argon2" not in json.dumps(memo)


async def test_register_and_guide_name_what_is_bound_to_the_text(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, people: People, tmp_path: Path
) -> None:
    await _by_phones(stand, portal_hotel, people)
    await _by_passwords(stand, portal_hotel, people)
    files = _files(await _download(stand["stranger"]))
    first, second = _rows(files[memos_archive_file.REGISTER_CSV])[1:]
    assert first[-1] == "с устройства, сходится: 3"
    assert second[-1] == "паролем, к тексту не привязано: 2"
    register = files[memos_archive_file.REGISTER_HTML].decode()
    assert texts.ARCHIVE_VERIFY_NOTE in register and "Формат архива: 2." in register
    assert 'href="%D0%BA%D0%B0%D0%BA-' in register  # «как-проверить.html» рядом
    guide = files[evidence.VERIFY_GUIDE].decode()
    for promised in (verify.OK, verify.BAD, verify.BY_PASSWORD, verify.DISOWNED, verify.NO_ANSWER):
        assert f"<td>{promised}</td>" in guide
    for honest in ("Это не ЭЦП", "Чьё это устройство", "заменит и ключ", "формат архива 2"):
        assert honest in guide
    assert "<script" not in guide and "http://" not in guide and "https://" not in guide
    assert files[evidence.VERIFY_SCRIPT] == Path(verify.__file__).read_bytes()


async def test_text_edited_in_database_does_not_match(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, people: People, tmp_path: Path
) -> None:
    memo_id = await _by_phones(stand, portal_hotel, people)
    with tenant_context(portal_hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(
                text("UPDATE memos SET based_on_id = id WHERE id = :id"),
                {"id": uuid.UUID(memo_id)},
            )
    path = await _archive(stand, tmp_path)
    script = _unpacked(path) / evidence.VERIFY_SCRIPT
    done = _verify(script, path, code=1, tmp_path=tmp_path)
    assert done.stdout.count("— не сходится: подписано не это") == 3
    [memo] = _json(path).values()
    assert memo["content_intact"] is False
    assert _rows(_files(await _download(stand["stranger"]))[memos_archive_file.REGISTER_CSV])[1][
        -2:
    ] == ["да", "не сходится: 3"]


@pytest.mark.parametrize("reason", list(PasskeyRevokeReason))
async def test_key_outlives_its_revocation(
    stand: dict[str, AsyncClient],
    portal_hotel: PortalHotel,
    people: People,
    tmp_path: Path,
    reason: PasskeyRevokeReason,
) -> None:
    """Погашенный любым путём ключ остаётся в архиве: прошлая подпись проверяется."""
    await _by_phones(stand, portal_hotel, people)
    async with platform_session_scope() as session:
        assert await revoke_user_passkeys(session, people.author, reason) == 1
    path = await _archive(stand, tmp_path)
    script = _unpacked(path) / evidence.VERIFY_SCRIPT
    done = _verify(script, path, code=0, tmp_path=tmp_path)
    answer = verify.DISOWNED if reason is PasskeyRevokeReason.DISOWNED else verify.OK
    assert f"  Автор, Айгуль Автор — {answer} (" in done.stdout
    if reason is PasskeyRevokeReason.PASSWORD_RESET:
        assert "позже погашен новым паролем по ссылке" in done.stdout


async def test_erased_employee_signature_is_still_checked(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, people: People, tmp_path: Path
) -> None:
    await _by_phones(stand, portal_hotel, people)
    superadmin_id, _ = await create_superadmin(portal_hotel.tenant_id, "SUPR")
    await erase_member(people.signer, portal_hotel.tenant_id, actor_user_id=superadmin_id)
    path = await _archive(stand, tmp_path)
    done = _verify(_unpacked(path) / evidence.VERIFY_SCRIPT, path, code=0, tmp_path=tmp_path).stdout
    assert "Подписант с замечанием, Бывший сотрудник — сходится (" in done
    assert "Дана" not in json.dumps(_json(path), ensure_ascii=False)


async def test_key_of_another_account_or_broken_key_is_not_given(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, people: People, tmp_path: Path
) -> None:
    """Ключ, переписанный на другую учётку или испорченный в базе, подписи не подтверждает —
    как у `verify_proof`."""
    await _by_phones(stand, portal_hotel, people)
    async with platform_session_scope() as session:
        await session.execute(
            update(StaffPasskey)
            .where(StaffPasskey.user_id == people.author)
            .values(user_id=portal_hotel.user_id)
        )
        await session.execute(
            update(StaffPasskey)
            .where(StaffPasskey.user_id == people.boss)
            .values(public_key=b"\xa0broken")
        )
    path = await _archive(stand, tmp_path)
    done = _verify(_unpacked(path) / evidence.VERIFY_SCRIPT, path, code=1, tmp_path=tmp_path).stdout
    missing = "не сходится: ключа этого сотрудника в файле нет"
    assert f"Автор, Айгуль Автор — {missing}" in done
    assert f"Решение «Отказано», Ерлан Старший — {missing}" in done
    assert "Подписант с замечанием, Дана Подписант — сходится" in done
    assert "с устройства, сходится: 1; не сходится: 2" in (
        _files(await _download(stand["stranger"]))[memos_archive_file.REGISTER_CSV].decode()
    )


async def test_replaced_files_are_named(
    stand: dict[str, AsyncClient],
    portal_hotel: PortalHotel,
    people: People,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Подменён лист, который читает человек, доказательства или файл целиком — назван."""
    await _by_phones(stand, portal_hotel, people)
    path = await _archive(stand, tmp_path)
    [proofs] = _json(path)
    sheet = f"{verify.SHEETS_DIR}/{Path(proofs).stem}.html"
    with zipfile.ZipFile(path) as package:
        html, raw = package.read(sheet).decode(), package.read(proofs).decode()

    def answer(changed: dict[str, bytes | None], expected: str) -> None:
        capsys.readouterr()
        assert verify.main([str(_repacked(path, changed))]) == 1
        assert expected in capsys.readouterr().out

    for old, new, expected in (
        ("закупить &lt;b&gt;40", "закупить &lt;b&gt;400", "текст на листе не тот"),
        ("<p>Срочно</p>", "", "текст на листе не тот"),
        ("<dd>Закупка", "<dd>Продажа", "тема на листе не та"),
        ("ОТКАЗАНО:", "СОГЛАСОВАНО:", "решение на листе не то"),
        ("Нет денег", "Есть деньги", "комментарий решения на листе не тот"),
        ("Дорого", "Дёшево", "замечания на листе не те"),
    ):
        assert html.count(old) == 1, old
        answer({sheet: html.replace(old, new).encode()}, expected)
    swapped = json.loads(raw)
    swapped["signatures"][1]["device"]["public_key"] = swapped["signatures"][0]["device"][
        "public_key"
    ]
    answer({proofs: json.dumps(swapped).encode()}, "стоит у двух учёток")
    answer({proofs: raw.replace('"format": 2', '"format": 3').encode()}, "формат доказательств 3")
    answer({proofs: b"not json"}, "не читается")
    answer({proofs: None}, "доказательств в архиве нет")
    answer({sheet: None}, "листа записки в архиве нет")

    folder = _unpacked(path)
    (folder / memos_archive_file.REGISTER_CSV).write_bytes(b"")
    capsys.readouterr()
    assert verify.main([str(folder)]) == 1
    assert f"файл изменён: {memos_archive_file.REGISTER_CSV}" in capsys.readouterr().out
    assert verify.main([str(tmp_path)]) == 2  # не архив
    assert verify.main([str(tmp_path / "нет.zip")]) == 2
