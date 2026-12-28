"""Zip-архив курса в песочнице (`platform/file_archive.py`, spec 0118 §3)."""

from __future__ import annotations

import io
import unicodedata
import zipfile

import pytest

from hospitality.platform import file_archive, file_sandbox
from hospitality.platform.file_archive import (
    ArchiveError,
    ArchiveProblem,
    split_files,
    unpack_archive,
)
from hospitality.platform.file_sandbox import SandboxFailedError, unpack_archive_isolated


def _zip(files: dict[str, bytes], compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return out.getvalue()


def _renamed(raw_name: bytes) -> bytes:
    """Архив с именем в байтах `raw_name` и без флага UTF-8 — так пишут Windows и macOS."""
    placeholder = b"A" * (len(raw_name) - 4) + b".jpg"
    return _zip({placeholder.decode(): b"photo"}).replace(placeholder, raw_name)


def _problem(data: bytes) -> ArchiveProblem:
    with pytest.raises(ArchiveError) as raised:
        unpack_archive(data)
    return raised.value.problem


def test_system_files_and_folders_are_skipped() -> None:
    data = _zip(
        {
            "курс/": b"",
            "курс/course.md": "Название".encode(),
            "курс/фото/lobby.jpg": b"1",
            "__MACOSX/курс/._course.md": b"x",
            "курс/.DS_Store": b"x",
            "курс/Thumbs.db": b"x",
            "desktop.ini": b"x",
        }
    )
    assert unpack_archive(data) == [
        ("курс/course.md", "Название".encode()),
        ("курс/фото/lobby.jpg", b"1"),
    ]


@pytest.mark.parametrize(
    "raw",
    [
        "Стойка.jpg".encode("cp866"),
        unicodedata.normalize("NFD", "Стойка.jpg").encode(),
        "Стойка.jpg".encode(),
    ],
)
def test_russian_names_from_windows_and_macos(raw: bytes) -> None:
    assert unpack_archive(_renamed(raw)) == [("Стойка.jpg", b"photo")]


def test_not_an_archive_broken_and_encrypted_are_refused() -> None:
    good = _zip({"course.md": b"text " * 50})
    encrypted = bytearray(good)
    encrypted[6] |= 1  # флаг шифрования в локальном заголовке и в оглавлении
    encrypted[good.index(b"PK\x01\x02") + 8] |= 1
    for data in (b"", b"not a zip", good[:-30], bytes(encrypted)):
        assert _problem(data) is ArchiveProblem.FORMAT


def test_ceilings_are_checked_before_unpacking(monkeypatch: pytest.MonkeyPatch) -> None:
    data = _zip({"a.md": b"0" * 5000, "b.md": b"0" * 5000})
    monkeypatch.setattr(file_archive, "UNPACKED_MAX_BYTES", 9_999)
    assert _problem(data) is ArchiveProblem.SIZE
    monkeypatch.setattr(file_archive, "UNPACKED_MAX_BYTES", 10_000)
    assert len(unpack_archive(data)) == 2
    monkeypatch.setattr(file_archive, "ARCHIVE_MAX_FILES", 1)
    assert _problem(data) is ArchiveProblem.SIZE
    monkeypatch.setattr(file_archive, "ARCHIVE_MAX_BYTES", len(data) - 1)
    assert _problem(data) is ArchiveProblem.SIZE


async def test_sandbox_returns_files_or_a_verdict() -> None:
    files = {"курс.md": "Название: Курс".encode(), "a.png": bytes(range(256)) * 20, "пусто.md": b""}
    assert await unpack_archive_isolated(_zip(files)) == list(files.items())
    with pytest.raises(ArchiveError) as raised:
        await unpack_archive_isolated(b"not a zip")
    assert raised.value.problem is ArchiveProblem.FORMAT


async def test_timeout_is_a_verdict_and_a_bad_answer_is_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers: list[tuple[dict[str, object], bytes] | None] = [None, ({"files": [["a", 5]]}, b"1")]

    async def child(operation: str, data: bytes) -> tuple[dict[str, object], bytes] | None:
        return answers.pop(0)

    monkeypatch.setattr(file_sandbox, "_run_child", child)
    with pytest.raises(ArchiveError) as raised:
        await unpack_archive_isolated(b"zip")
    assert raised.value.problem is ArchiveProblem.SIZE
    with pytest.raises(SandboxFailedError):
        await unpack_archive_isolated(b"zip")


@pytest.mark.parametrize(
    ("files", "body"),
    [
        (None, b""),
        ([["a"]], b""),
        ([["", 0]], b""),
        ([["a" * 256, 0]], b""),
        ([["a", -1]], b""),
        ([["a", 2]], b"1"),
        ([["a", 1]], b"12"),
        ([[1, 1]], b"1"),
    ],
)
def test_child_answer_is_not_taken_on_trust(files: object, body: bytes) -> None:
    with pytest.raises(ValueError):
        split_files(files, body)
