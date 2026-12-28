"""Zip-архив из загруженного файла: имена и содержимое (spec 0118 §3, FOUNDATION §11).

Чистые функции без БД и хранилища. `unpack_archive` исполняется в дочернем процессе
(`file_sandbox.unpack_archive_isolated`): архив прислал человек. `split_files` зовёт
родитель: ответ ребёнка на веру не берётся. Что внутри и что с этим делать, решает
потребитель: здесь только байты.

- Папки, скрытые файлы и мусор систем (`__MACOSX`, `.DS_Store`, `Thumbs.db`, `desktop.ini`)
  пропускаются.
- Имя без флага UTF-8 Python читает как cp437, а macOS пишет там UTF-8 и русский Windows —
  cp866: такое имя перечитывается. macOS хранит «й» двумя знаками — имя приводится к NFC,
  иначе «Стойка.jpg» в архиве и в тексте курса были бы разными.
- Сумма размеров проверяется по оглавлению до распаковки: `zipfile` не отдаёт из части больше
  байт, чем оглавление обещает. Архив под паролем, битый и не zip — отказ `format`.
"""

from __future__ import annotations

import enum
import io
import unicodedata
import zipfile
import zlib
from typing import Final

ARCHIVE_MAX_BYTES: Final = 30 * 1024 * 1024
ARCHIVE_MAX_FILES: Final = 200
# Фото уже сжаты, поэтому честный архив распаковывается почти в свой размер.
UNPACKED_MAX_BYTES: Final = 40 * 1024 * 1024
MAX_NAME_CHARS: Final = 255

_UTF8_FLAG: Final = 0x800
_SYSTEM_FOLDERS: Final = frozenset({"__MACOSX"})
_SYSTEM_FILES: Final = frozenset({"thumbs.db", "desktop.ini"})


class ArchiveProblem(enum.StrEnum):
    """Почему архив не прочитан."""

    FORMAT = "format"  # не zip, битый, под паролем
    SIZE = "size"  # больше потолков этого файла


class ArchiveError(ValueError):
    def __init__(self, problem: ArchiveProblem) -> None:
        super().__init__(problem.value)
        self.problem = problem


def unpack_archive(data: bytes) -> list[tuple[str, bytes]]:
    """Файлы архива по порядку оглавления: путь внутри архива и содержимое."""
    if len(data) > ARCHIVE_MAX_BYTES:
        raise ArchiveError(ArchiveProblem.SIZE)
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = [
                (name, info)
                for info in archive.infolist()
                if not info.is_dir() and _is_content(name := _entry_name(info))
            ]
            total = sum(info.file_size for _, info in entries)
            if len(entries) > ARCHIVE_MAX_FILES or total > UNPACKED_MAX_BYTES:
                raise ArchiveError(ArchiveProblem.SIZE)
            return [(name, archive.read(info)) for name, info in entries]
    except ArchiveError:
        raise
    except (
        zipfile.BadZipFile,
        zlib.error,
        KeyError,
        ValueError,
        EOFError,
        NotImplementedError,
        OSError,
        RuntimeError,  # zip под паролем
    ) as exc:
        raise ArchiveError(ArchiveProblem.FORMAT) from exc


def _entry_name(info: zipfile.ZipInfo) -> str:
    name = info.filename
    if not info.flag_bits & _UTF8_FLAG and not name.isascii():
        raw = name.encode("cp437", errors="replace")
        try:
            name = raw.decode("utf-8")
        except UnicodeError:
            name = raw.decode("cp866")
    return unicodedata.normalize("NFC", name.replace("\\", "/"))[:MAX_NAME_CHARS]


def _is_content(path: str) -> bool:
    *folders, name = path.split("/")
    if any(folder in _SYSTEM_FOLDERS for folder in folders):
        return False
    return bool(name) and not name.startswith(".") and name.lower() not in _SYSTEM_FILES


def split_files(files: object, body: bytes) -> list[tuple[str, bytes]]:
    """Ответ ребёнка (имена с длинами и склеенные байты) → файлы; не то — `ValueError`."""
    if not isinstance(files, list) or len(files) > ARCHIVE_MAX_FILES:
        raise ValueError("wrong list of files")
    if len(body) > UNPACKED_MAX_BYTES:
        raise ValueError("archive answer over the ceiling")
    result: list[tuple[str, bytes]] = []
    offset = 0
    for item in files:
        if not (isinstance(item, list) and len(item) == 2):
            raise ValueError("malformed file entry")
        name, size = item
        if not isinstance(name, str) or not 0 < len(name) <= MAX_NAME_CHARS:
            raise ValueError("bad file name")
        if not isinstance(size, int) or not 0 <= size <= len(body) - offset:
            raise ValueError("bad file size")
        result.append((name, body[offset : offset + size]))
        offset += size
    if offset != len(body):
        raise ValueError("extra bytes after files")
    return result
