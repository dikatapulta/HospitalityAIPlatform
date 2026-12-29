"""Изоляция обработки загруженного файла (FOUNDATION §11, spec 0047 §4, ADR-022).

Проверка и перекодирование (`file_content.prepare_upload`) идут не в веб-процессе,
а в дочернем: `python -I -m hospitality.platform.file_sandbox <назначение>`, файл —
в stdin. Ребёнок получает пустое окружение (ни ключей, ни пароля БД), лимит
памяти и процессорного времени (Linux, `resource`), а родитель ждёт его не
дольше таймаута и держит не больше двух одновременно. Ошибка декодера Pillow
или «бомба» роняет ребёнка, а не процесс, обслуживающий гостей.

Ответ ребёнка родитель не принимает на веру: строка-заголовок JSON — только
вид файла или причина отказа; тип и расширение родитель берёт из своей
таблицы, PDF и DOCX сохраняет из своих байтов, у картинки проверяет подпись
WebP и сам считает sha256.

Вторая операция — `extract_text` (spec 0049 Р-4): текст PDF или DOCX для
разбора реквизитов (`file_text.extract_text`). Те же лимиты и та же очередь;
ребёнок отвечает состоянием и текстом, родитель обрезает текст своим потолком.
Ребёнок умер без ответа — `SandboxFailedError`; виноват файл или среда, решает
проба `check_sandbox()` на пустом входе (issue #511).

Третья операция — `read_table` (spec 0096 §3): строки CSV или XLSX, загруженного в кабинет
(`file_table.read_table`). Ребёнок отвечает таблицей JSON, родитель проверяет её форму
и потолки `file_table` — строк, ячеек, знаков и длины самого ответа до разбора JSON; сверх
них ответ не принимается (sec#53).

Четвёртая операция — `render_icons` (spec 0115 §3): иконки приложения из знака отеля
(`file_icons.render_icons`); родитель сверяет число, подпись PNG и сторону каждой.

Пятая операция — `render_pages` (spec 0077 §5.2, #1879): страницы PDF картинками для печати
записки (`file_pages.render_pages`). Она самая долгая, поэтому идёт по одной: второе из двух
мест песочницы остаётся приёму файлов.

Шестая операция — `rebuild_signature` (spec 0077 §4.1): снимок подписи сотрудника собирается
заново (`file_signature.rebuild_signature`); родитель сверяет подпись PNG, размеры и вес.

Седьмая операция — `unpack_archive` (spec 0118 §3): файлы zip-архива курса
(`file_archive.unpack_archive`); родитель сверяет имена, длины и потолок распакованного.

Восьмая операция — `read_office` (spec 0077 §5.2, #1911): содержимое Word или Excel для окна
просмотра (`office_view.read_office`); родитель сверяет форму ответа, его потолок и подписи
картинок. Делит место с `render_pages`: просмотр приёму файлов не мешает.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sys
import warnings
import weakref
from typing import TYPE_CHECKING, Any

from hospitality.platform.file_archive import (
    ARCHIVE_MAX_BYTES,
    ArchiveError,
    ArchiveProblem,
    split_files,
    unpack_archive,
)
from hospitality.platform.file_content import (
    DOCUMENT_MAX_BYTES,
    KIND_FORMATS,
    FileKind,
    FilePurpose,
    FileRejectedError,
    PreparedFile,
    RejectReason,
    prepare_upload,
)
from hospitality.platform.file_icons import IconsError, render_icons, split_icons
from hospitality.platform.file_pages import PagesError, PagesProblem, render_pages, split_pages
from hospitality.platform.file_signature import (
    SIGNATURE_MAX_BYTES,
    RebuiltSignature,
    SignatureProblem,
    SignatureRejectedError,
    read_rebuilt,
    rebuild_signature,
)
from hospitality.platform.file_table import (
    MAX_CELL_CHARS,
    MAX_TABLE_CELLS,
    MAX_TABLE_CHARS,
    MAX_TABLE_COLUMNS,
    MAX_TABLE_ROWS,
    TableError,
    TableProblem,
    TableRow,
    read_table,
)
from hospitality.platform.file_text import MAX_CHARS, ExtractedText, TextState, extract_text

if TYPE_CHECKING:
    from hospitality.platform.office_view import OfficeFile

SANDBOX_CONCURRENCY = 2
_PAGES_CONCURRENCY = 1
SANDBOX_TIMEOUT_SECONDS = 30.0
_MEMORY_LIMIT_BYTES = 1024 * 1024 * 1024
_CPU_LIMIT_SECONDS = 15
_STDERR_TAIL = 500
# Операция ребёнка в argv рядом с назначениями файла: значения не пересекаются.
_EXTRACT_TEXT = "extract_text"
_READ_TABLE = "read_table"
_RENDER_ICONS = "render_icons"
_RENDER_PAGES = "render_pages"
_REBUILD_SIGNATURE = "rebuild_signature"
_UNPACK_ARCHIVE = "unpack_archive"
_READ_OFFICE = "read_office"
# Самый длинный ответ таблицей в потолках `file_table`: знак в JSON — до 6 байт (`\u0001`),
# ячейка — кавычки и запятая, строка — номер и скобки. Длиннее — ребёнок вышел из потолков.
TABLE_ANSWER_MAX_BYTES = 6 * MAX_TABLE_CHARS + 4 * MAX_TABLE_CELLS + 16 * MAX_TABLE_ROWS

type _Slots = weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]
_semaphores: _Slots = weakref.WeakKeyDictionary()
_pages_semaphores: _Slots = weakref.WeakKeyDictionary()


class SandboxFailedError(Exception):
    """Ребёнок умер, не ответив (лимит, сигнал, сломанный образ) — не вердикт о файле."""


def _semaphore(slots: _Slots, size: int) -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    semaphore = slots.get(loop)
    if semaphore is None:
        semaphore = slots[loop] = asyncio.Semaphore(size)
    return semaphore


async def prepare_upload_isolated(purpose: FilePurpose, data: bytes) -> PreparedFile:
    """`prepare_upload` в дочернем процессе.

    Отказ по содержимому — `FileRejectedError`; ребёнок умер без ответа — `SandboxFailedError`.
    """
    answer = await _run_child(purpose.value, data)
    if answer is None:
        raise FileRejectedError(RejectReason.TOO_LARGE, "sandbox timeout")
    header, body = answer
    if "rejected" in header:
        raise FileRejectedError(RejectReason(header["rejected"]), "sandbox verdict")
    kind = FileKind(header["kind"])
    if kind is FileKind.IMAGE:
        if not (body.startswith(b"RIFF") and body[8:12] == b"WEBP"):
            raise SandboxFailedError("sandbox returned an image that is not WebP")
        stored = body
    else:
        stored = data
    content_type, extension = KIND_FORMATS[kind]
    return PreparedFile(
        kind=kind,
        data=stored,
        content_type=content_type,
        extension=extension,
        sha256=hashlib.sha256(stored).hexdigest(),
    )


async def extract_text_isolated(data: bytes) -> ExtractedText:
    """`file_text.extract_text` в дочернем процессе (spec 0049 Р-4).

    Таймаут — вердикт о файле (`failed`); ребёнок умер без ответа — `SandboxFailedError`.
    """
    answer = await _run_child(_EXTRACT_TEXT, data)
    if answer is None:
        return ExtractedText(TextState.FAILED)
    header, body = answer
    state = TextState(header["text_state"])
    if state is not TextState.TEXT:
        return ExtractedText(state)
    return ExtractedText(state, body.decode(errors="replace")[:MAX_CHARS])


async def read_table_isolated(data: bytes) -> tuple[TableRow, ...]:
    """`file_table.read_table` в дочернем процессе (spec 0096 §3).

    Таблица не читается — `TableError`; файл больше 10 МБ, таймаут и ребёнок, убитый лимитом
    на этом файле, — тоже вердикт о файле (`size`). Песочница не отвечает и на пустом входе
    или ребёнок ответил не таблицей — `SandboxFailedError`: сбой среды, а не файла (issue #511).
    """
    if len(data) > DOCUMENT_MAX_BYTES:
        raise TableError(TableProblem.SIZE)
    try:
        answer = await _run_child(_READ_TABLE, data)
    except SandboxFailedError:
        await check_sandbox()  # мертва и на пустом входе — исключение летит дальше
        raise TableError(TableProblem.SIZE) from None
    if answer is None:
        raise TableError(TableProblem.SIZE)
    header, body = answer
    if "table_error" in header:
        line = header.get("line")
        raise TableError(
            TableProblem(header["table_error"]), line=line if isinstance(line, int) else None
        )
    return _table_from_child(body)


async def render_icons_isolated(sign: bytes, background: str) -> dict[str, bytes]:
    """`file_icons.render_icons` в дочернем процессе (spec 0115 §3): имя иконки → PNG.

    Знак уже прошёл приём файла, поэтому любой другой исход — сбой среды, `SandboxFailedError`.
    """
    answer = await _run_child(_RENDER_ICONS, background.encode() + b"\n" + sign)
    if answer is None:
        raise SandboxFailedError("sandbox timed out on icons")
    header, body = answer
    try:
        return split_icons(header.get("icons"), body)
    except IconsError as exc:
        raise SandboxFailedError(f"sandbox returned bad icons: {exc}") from None


async def render_pages_isolated(data: bytes) -> tuple[bytes, ...]:
    """`file_pages.render_pages` в дочернем процессе (spec 0077 §5.2): страницы PDF — WebP.

    Не показать целиком — `PagesError`; таймаут и ребёнок, убитый лимитом на этом файле, — тоже
    вердикт о файле (`too_heavy`). Песочница мертва или ответила не страницами —
    `SandboxFailedError`.
    """
    async with _semaphore(_pages_semaphores, _PAGES_CONCURRENCY):
        try:
            answer = await _run_child(_RENDER_PAGES, data)
        except SandboxFailedError:
            await check_sandbox()  # мертва и на пустом входе — исключение летит дальше
            raise PagesError(PagesProblem.TOO_HEAVY) from None
    if answer is None:
        raise PagesError(PagesProblem.TOO_HEAVY)
    header, body = answer
    if "pages_error" in header:
        pages = header.get("pages")
        raise PagesError(
            PagesProblem(header["pages_error"]), pages if isinstance(pages, int) else None
        )
    try:
        return split_pages(header.get("page_sizes"), body)
    except ValueError as exc:
        raise SandboxFailedError(f"sandbox returned bad pages: {exc}") from None


async def rebuild_signature_isolated(data: bytes) -> RebuiltSignature:
    """`file_signature.rebuild_signature` в дочернем процессе (spec 0077 §4.1).

    Не подпись — `SignatureRejectedError`; таймаут и ребёнок, убитый лимитом на этой картинке, —
    тоже вердикт о ней. Песочница не отвечает и на пустом входе — `SandboxFailedError`.
    """
    if len(data) > SIGNATURE_MAX_BYTES:
        raise SignatureRejectedError(SignatureProblem.TOO_LARGE)
    try:
        answer = await _run_child(_REBUILD_SIGNATURE, data)
    except SandboxFailedError:
        await check_sandbox()  # мертва и на пустом входе — исключение летит дальше
        raise SignatureRejectedError(SignatureProblem.TOO_LARGE) from None
    if answer is None:
        raise SignatureRejectedError(SignatureProblem.TOO_LARGE)
    header, body = answer
    if "signature_problem" in header:
        raise SignatureRejectedError(SignatureProblem(header["signature_problem"]))
    try:
        return read_rebuilt(body)
    except ValueError as exc:
        raise SandboxFailedError(str(exc)) from None


async def unpack_archive_isolated(data: bytes) -> list[tuple[str, bytes]]:
    """`file_archive.unpack_archive` в дочернем процессе (spec 0118 §3).

    Архив не читается — `ArchiveError`; таймаут и ребёнок, убитый лимитом на этом архиве, —
    тоже вердикт о нём (`size`). Песочница не отвечает и на пустом входе или ответила не
    файлами — `SandboxFailedError` (как `read_table_isolated`).
    """
    if len(data) > ARCHIVE_MAX_BYTES:
        raise ArchiveError(ArchiveProblem.SIZE)
    try:
        answer = await _run_child(_UNPACK_ARCHIVE, data)
    except SandboxFailedError:
        await check_sandbox()  # мертва и на пустом входе — исключение летит дальше
        raise ArchiveError(ArchiveProblem.SIZE) from None
    if answer is None:
        raise ArchiveError(ArchiveProblem.SIZE)
    header, body = answer
    if "archive_error" in header:
        raise ArchiveError(ArchiveProblem(header["archive_error"]))
    try:
        return split_files(header.get("files"), body)
    except ValueError as exc:
        raise SandboxFailedError(f"sandbox returned bad files: {exc}") from None


async def read_office_isolated(data: bytes) -> OfficeFile:
    """`office_view.read_office` в дочернем процессе (spec 0077 §5.2): содержимое Word или Excel.

    Не показать — `OfficeError`; таймаут и ребёнок, убитый лимитом на этом файле, — тоже вердикт
    о файле (`too_big`). Песочница мертва или ответила не документом — `SandboxFailedError`.
    """
    from hospitality.platform.office_view import OfficeError, OfficeProblem, read_answer

    async with _semaphore(_pages_semaphores, _PAGES_CONCURRENCY):
        try:
            answer = await _run_child(_READ_OFFICE, data)
        except SandboxFailedError:
            await check_sandbox()  # мертва и на пустом входе — исключение летит дальше
            raise OfficeError(OfficeProblem.TOO_BIG) from None
    if answer is None:
        raise OfficeError(OfficeProblem.TOO_BIG)
    header, body = answer
    if "office_error" in header:
        raise OfficeError(OfficeProblem(header["office_error"]))
    try:
        return read_answer(header.get("document"), header.get("images"), body)
    except ValueError as exc:
        raise SandboxFailedError(f"sandbox returned a bad document: {type(exc).__name__}") from None


def _table_from_child(body: bytes) -> tuple[TableRow, ...]:
    """Таблица из ответа ребёнка — только в форме и потолках `file_table`."""
    if len(body) > TABLE_ANSWER_MAX_BYTES:
        raise SandboxFailedError("sandbox returned a table over the ceilings")
    try:
        raw = json.loads(body)
    except ValueError:
        raise SandboxFailedError("sandbox returned a table that is not JSON") from None
    if not isinstance(raw, list) or len(raw) > MAX_TABLE_ROWS:
        raise SandboxFailedError("sandbox returned a malformed table")
    rows: list[TableRow] = []
    cells = chars = 0
    for item in raw:
        if not (
            isinstance(item, list)
            and len(item) == 2
            and isinstance(item[0], int)
            and isinstance(item[1], list)
            and len(item[1]) <= MAX_TABLE_COLUMNS
            and all(isinstance(cell, str) and len(cell) <= MAX_CELL_CHARS for cell in item[1])
        ):
            raise SandboxFailedError("sandbox returned a malformed table")
        cells += len(item[1])
        chars += sum(map(len, item[1]))
        if cells > MAX_TABLE_CELLS or chars > MAX_TABLE_CHARS:
            raise SandboxFailedError("sandbox returned a table over the ceilings")
        rows.append(TableRow(item[0], tuple(item[1])))
    return tuple(rows)


async def check_sandbox() -> None:
    """Проба: ребёнок отвечает на пустой файл. Не ответил — `SandboxFailedError`.

    Отличает сломанную среду (образ, интерпретатор, лимиты) от файла, который
    убил ребёнка лимитом: на пустом входе ответ есть всегда, если песочница жива
    (issue #511).
    """
    if await _run_child(_EXTRACT_TEXT, b"") is None:
        raise SandboxFailedError("sandbox probe timed out")


async def _run_child(operation: str, data: bytes) -> tuple[dict[str, Any], bytes] | None:
    """Ребёнок с файлом в stdin: заголовок и тело ответа; таймаут — None.

    stderr читается потоком, и родитель держит только его хвост: предупреждения
    декодера на враждебном файле — это десятки мегабайт (issue #511), а нужны
    они только для диагноза, когда ребёнок умер без ответа.
    """
    async with _semaphore(_semaphores, SANDBOX_CONCURRENCY):
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-I",
                "-m",
                "hospitality.platform.file_sandbox",
                operation,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={},
            )
        except OSError as exc:
            # Не запустился (нет интерпретатора, исчерпаны процессы) — сбой
            # среды, а не 500 гостю (ревью PR #495, Н-1).
            raise SandboxFailedError(f"child did not start: {exc}") from exc
        try:
            stdout, stderr = await asyncio.wait_for(
                _exchange(process, data), timeout=SANDBOX_TIMEOUT_SECONDS
            )
        except TimeoutError:
            process.kill()
            await process.wait()
            return None
    header_line, _, body = stdout.partition(b"\n")
    try:
        header: dict[str, Any] = json.loads(header_line)
    except ValueError:
        raise SandboxFailedError(
            f"exit {process.returncode}: {stderr[-_STDERR_TAIL:].decode(errors='replace')}"
        ) from None
    return header, body


async def _exchange(process: asyncio.subprocess.Process, data: bytes) -> tuple[bytes, bytes]:
    """Как `communicate`, но от stderr — только последние `_STDERR_TAIL` байт."""
    if process.stdin is None or process.stdout is None or process.stderr is None:
        raise SandboxFailedError("child started without pipes")
    stdout, stderr, _ = await asyncio.gather(
        process.stdout.read(), _read_tail(process.stderr), _feed(process.stdin, data)
    )
    await process.wait()
    return stdout, stderr


async def _read_tail(stream: asyncio.StreamReader) -> bytes:
    tail = b""
    while chunk := await stream.read(64 * 1024):
        tail = (tail + chunk)[-_STDERR_TAIL:]
    return tail


async def _feed(stdin: asyncio.StreamWriter, data: bytes) -> None:
    try:
        stdin.write(data)
        await stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass  # ребёнок умер, не дочитав файл: исход скажут stdout и код выхода
    stdin.close()


def _apply_limits() -> None:
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (_MEMORY_LIMIT_BYTES, _MEMORY_LIMIT_BYTES))
        resource.setrlimit(resource.RLIMIT_CPU, (_CPU_LIMIT_SECONDS, _CPU_LIMIT_SECONDS))
    except (ImportError, ValueError, OSError):
        # macOS не даёт ставить RLIMIT_AS — локальная разработка идёт без лимита;
        # в контейнере (Linux) лимиты стоят.
        pass


def _answer(header: dict[str, Any], body: bytes = b"") -> None:
    sys.stdout.buffer.write(json.dumps(header).encode() + b"\n" + body)
    sys.stdout.buffer.flush()


def _child_main() -> None:  # pragma: no cover — исполняется в дочернем процессе
    _apply_limits()
    data = sys.stdin.buffer.read()
    if sys.argv[1] == _READ_TABLE:
        _answer_table(data)
        return
    if sys.argv[1] == _RENDER_PAGES:
        _answer_pages(data)
        return
    if sys.argv[1] == _READ_OFFICE:
        _answer_office(data)
        return
    if sys.argv[1] == _UNPACK_ARCHIVE:
        _answer_archive(data)
        return
    if sys.argv[1] == _RENDER_ICONS:
        background, _, sign = data.partition(b"\n")
        icons = render_icons(sign, background.decode())
        _answer({"icons": [len(icon) for icon in icons]}, b"".join(icons))
        return
    if sys.argv[1] == _REBUILD_SIGNATURE:
        _answer_signature(data)
        return
    if sys.argv[1] == _EXTRACT_TEXT:
        # pypdf пишет предупреждение на каждый кривой объект: PDF в 15 КБ давал
        # 94 МБ stderr и жёг лимит процессора (issue #511). Вердикту они не нужны.
        logging.disable(logging.CRITICAL)
        warnings.simplefilter("ignore")
        try:
            extracted = extract_text(data)
        except MemoryError:
            extracted = ExtractedText(TextState.FAILED)
        _answer({"text_state": extracted.state.value}, extracted.text.encode())
        return
    purpose = FilePurpose(sys.argv[1])
    try:
        prepared = prepare_upload(purpose, data)
    except FileRejectedError as exc:
        _answer({"rejected": exc.reason.value})
        return
    except MemoryError:
        _answer({"rejected": RejectReason.TOO_LARGE.value})
        return
    except Exception:
        # Декодер упал тем, чего проверка не ждала, — вердикт о файле: повтор
        # того же файла упадёт так же, «попробуйте позже» было бы неправдой
        # (ревью PR #495, Н-1).
        _answer({"rejected": RejectReason.UNSUPPORTED_TYPE.value})
        return
    body = prepared.data if prepared.kind is FileKind.IMAGE else b""
    _answer({"kind": prepared.kind.value}, body)


def _answer_signature(data: bytes) -> None:  # pragma: no cover — исполняется в дочернем процессе
    try:
        rebuilt = rebuild_signature(data)
    except SignatureRejectedError as exc:
        _answer({"signature_problem": exc.problem.value})
        return
    except MemoryError:
        _answer({"signature_problem": SignatureProblem.TOO_LARGE.value})
        return
    except Exception:
        # Декодер упал тем, чего проверка не ждала, — вердикт о картинке: повтор упадёт так же.
        _answer({"signature_problem": SignatureProblem.NOT_IMAGE.value})
        return
    _answer({"signature": True}, rebuilt)


def _answer_archive(data: bytes) -> None:  # pragma: no cover — исполняется в дочернем процессе
    try:
        files = unpack_archive(data)
    except ArchiveError as exc:
        _answer({"archive_error": exc.problem.value})
        return
    except MemoryError:
        _answer({"archive_error": ArchiveProblem.SIZE.value})
        return
    except Exception:
        # Разбор упал тем, чего `file_archive` не ждал, — вердикт об архиве: повтор упадёт так же.
        _answer({"archive_error": ArchiveProblem.FORMAT.value})
        return
    _answer(
        {"files": [[name, len(content)] for name, content in files]},
        b"".join(content for _, content in files),
    )


def _answer_table(data: bytes) -> None:  # pragma: no cover — исполняется в дочернем процессе
    try:
        rows = read_table(data)
    except TableError as exc:
        _answer({"table_error": exc.problem.value, "line": exc.line})
        return
    except MemoryError:
        _answer({"table_error": TableProblem.SIZE.value, "line": None})
        return
    except Exception:
        # Разбор упал тем, чего `file_table` не ждал, — вердикт о файле: повтор упадёт так же.
        _answer({"table_error": TableProblem.FORMAT.value, "line": None})
        return
    table = [[row.line, list(row.cells)] for row in rows]
    _answer({"rows": len(table)}, json.dumps(table, ensure_ascii=False).encode())


def _answer_pages(data: bytes) -> None:  # pragma: no cover — исполняется в дочернем процессе
    try:
        pages = render_pages(data)
    except PagesError as exc:
        _answer({"pages_error": exc.problem.value, "pages": exc.pages})
        return
    except MemoryError:
        _answer({"pages_error": PagesProblem.TOO_HEAVY.value})
        return
    except Exception:
        # PDFium упал тем, чего `file_pages` не ждал, — вердикт о файле: повтор упадёт так же.
        _answer({"pages_error": PagesProblem.BROKEN.value})
        return
    _answer({"page_sizes": [len(page) for page in pages]}, b"".join(pages))


def _answer_office(data: bytes) -> None:  # pragma: no cover — исполняется в дочернем процессе
    from hospitality.platform.office_view import OfficeError, OfficeProblem, read_office

    try:
        shown = read_office(data)
        document = shown.document.model_dump_json(exclude_defaults=True).encode()
    except OfficeError as exc:
        _answer({"office_error": exc.problem.value})
        return
    except MemoryError:
        _answer({"office_error": OfficeProblem.TOO_BIG.value})
        return
    except Exception:
        # Разбор упал тем, чего `office_view` не ждал, — вердикт о файле: повтор упадёт так же.
        _answer({"office_error": OfficeProblem.BROKEN.value})
        return
    _answer(
        {"document": len(document), "images": [len(image) for image in shown.images]},
        document + b"".join(shown.images),
    )


if __name__ == "__main__":  # pragma: no cover
    _child_main()
