"""Печать записки вместе с приложениями (spec 0077 §5.2, #1879): листы за запиской, на каждом —
«Приложение 1 к записке СЗ-2026/14 · лист 2 из 3», чтобы выпавший из стопки лист было к чему
привязать.

Страница печати (`memo_print.html`) просит листы одного файла за другим у маршрута
`memos_pages.memo_attachment_sheets` (`static/memo_print_files.js`) и печатает, когда пришли все.
Фото — листом, PDF — страницами-картинками из песочницы (`file_sandbox.render_pages_isolated`):
сам PDF страница кабинета по-прежнему не открывает (spec 0047 §5). Word, Excel и PDF, который
целиком не показать, — отдельный лист с причиной: молча приложение не пропускается.

Те же листы показывает и печатает по одному файлу окно просмотра на карточке (#1907,
`static/file_viewer.js`): маршрут с `?view=1`, причины — своими словами (`VIEW_NOTES`). Word
и Excel там — упрощённым видом (#1911, `memos_office_view.py`): один лист с той же пометкой.

Прежние редакции записки (spec 0095 §5.2, #1957) — тоже приложения: за файлами — лист каждой с
подписями под ней, следом — её файлы, которых в записке уже нет. Лист собирает сервер тем же
шаблоном, что и саму записку.

Отметка живёт только на экране и печатной копии: файл, его сумма и подписанное содержимое не
меняются. Тексты — записи founder-review PR задач #1879 и #1907.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping
from typing import Any, Final

from markupsafe import Markup
from pydantic import BaseModel

from hospitality.modules.memos import api as memos_api
from hospitality.platform.file_pages import (
    MAX_PRINT_PAGES,
    PAGE_CONTENT_TYPE,
    PagesError,
    PagesProblem,
)
from hospitality.platform.file_sandbox import (
    SandboxFailedError,
    read_office_isolated,
    render_pages_isolated,
)
from hospitality.platform.files import ERR_FILE_STORAGE, FilePurpose
from hospitality.platform.office_view import OfficeError
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.errors import AppError
from hospitality.shared.humanize import plural
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_file_operation
from hospitality.staff_portal import memos_office_view as office_texts
from hospitality.staff_portal.memos_attachments import PDF_TYPE, kind_text, sheets_href
from hospitality.staff_portal.memos_office_view import OfficeView
from hospitality.staff_portal.rendering import render_page

logger = get_logger(module=__name__)

WITH_FILES: Final = "Печать с приложениями"
MEMO_ONLY: Final = "Только записка"
HINT: Final = (
    "Приложения печатаются за запиской, на каждом листе — её номер. Word и Excel печатаются "
    "отдельно: вместо них выйдет лист с номером."
)
EDITIONS_HINT: Final = (
    "За ними — прежние редакции с подписями и файлами, которые из записки убрали."
)
PREPARING: Final = "Готовим приложения к печати: {done} из {total}…"
READY: Final = (
    "Листы готовы. Если окно печати не открылось, нажмите «Печать с приложениями» ещё раз."
)
FAILED: Final = (
    "Не все приложения загрузились, печать не началась. Проверьте связь и нажмите «Печать "
    "с приложениями» ещё раз."
)
MARK: Final = "Приложение {position} к записке {number}"
# Файл, убранный доработкой: место — в своей редакции, у нынешней под этим местом другой.
MARK_EDITION: Final = "Приложение {position} к записке {number}, редакция {edition}"
SHEET_OF: Final = "{mark} · лист {sheet} из {total}"
_BY_HAND: Final = "откройте его с карточки записки и положите за этим листом."
OFFICE_NOTE: Final = f"Файл {{kind}} печатается отдельно: {_BY_HAND}"
PROBLEM_NOTES: Final = {
    PagesProblem.PASSWORD: f"Файл PDF закрыт паролем и печатается отдельно: {_BY_HAND}",
    PagesProblem.BROKEN: (
        "Файл PDF не открылся — возможно, он повреждён. Попробуйте открыть его с карточки "
        "записки; если откроется, распечатайте и положите за этим листом."
    ),
    PagesProblem.TOO_MANY: (
        f"В файле PDF {{pages}}, а вместе с запиской печатается не больше {MAX_PRINT_PAGES}. "
        f"Он печатается отдельно: {_BY_HAND}"
    ),
    PagesProblem.TOO_HEAVY: (
        f"Файл PDF слишком сложный, чтобы напечатать его вместе с запиской. Он печатается "
        f"отдельно: {_BY_HAND}"
    ),
    PagesProblem.INCOMPLETE: (
        "В файл PDF не вложены его шрифты или это особая форма: вместе с запиской он "
        f"напечатался бы с пропусками. Он печатается отдельно: {_BY_HAND}"
    ),
}
# Окно просмотра (#1907): листа, за которым файл «кладут», здесь нет — рядом кнопка «Скачать».
VIEW_NOTES: Final = {
    PagesProblem.PASSWORD: (
        "Файл PDF закрыт паролем, поэтому показать его здесь нельзя. Скачайте его и откройте "
        "в программе для PDF — она спросит пароль."
    ),
    PagesProblem.BROKEN: (
        "Файл PDF не открылся — возможно, он повреждён. Скачайте его и попробуйте открыть "
        "в программе для PDF."
    ),
    PagesProblem.TOO_MANY: (
        f"В файле PDF {{pages}}, а здесь показывается не больше {MAX_PRINT_PAGES}. "
        "Скачайте его, чтобы прочитать целиком."
    ),
    PagesProblem.TOO_HEAVY: (
        "Файл PDF слишком сложный, чтобы показать его здесь. Скачайте его и откройте "
        "в программе для PDF."
    ),
    PagesProblem.INCOMPLETE: (
        "В файл PDF не вложены его шрифты или это особая форма: здесь часть текста пропала бы. "
        "Скачайте его и откройте в программе для PDF."
    ),
}


class AttachmentSheet(BaseModel):
    """Лист приложения: картинка (base64) или `note` — почему файла здесь нет. У Word и Excel
    в окне — `office`, а `note` — что напечатать вместо него, если окно его не печатает."""

    mark: str
    name: str
    image: str | None = None
    image_type: str | None = None
    note: str | None = None
    office: OfficeView | None = None


class AttachmentSheets(BaseModel):
    sheets: list[AttachmentSheet]

    def to_json(self) -> str:
        """Ответ маршрута; у таблицы в десятки тысяч ячеек пустые поля весят больше значений."""
        return self.model_dump_json(exclude_defaults=True)


def print_block(
    staff: StaffContext, card: memos_api.MemoCard, editions: Mapping[int, dict[str, Any]]
) -> dict[str, Any] | None:
    """Кнопки и части стопки по порядку «Приложений»: `href` — листы файла, `sheet` — готовый лист
    прежней редакции (`editions`: номер — контекст листа), за ним её убранные файлы. Приложить
    нечего — None."""
    parts: list[dict[str, Any]] = [
        {"href": sheets_href(staff, card.id, item.id)} for item in card.attachments
    ]
    printed = {item.id for item in card.attachments}
    # Файл печатается один раз: убранный — за последней из редакций, где он был, как в архиве.
    removed: dict[int, list[str]] = {number: [] for number in editions}
    for revision in reversed(card.revisions[:-1]):
        for item in revision.attachments:
            if item.id not in printed:
                printed.add(item.id)
                removed[revision.number].append(sheets_href(staff, card.id, item.id))
    for number, sheet in editions.items():
        # Тот же шаблон с автоэкранированием, что у самой записки, — готовая разметка.
        parts.append({"sheet": Markup(render_page("_memo_paper.html", **sheet))})  # noqa: S704
        parts += [{"href": href} for href in removed[number]]
    if not parts:
        return None
    return {
        "with_files": WITH_FILES,
        "memo_only": MEMO_ONLY,
        "hint": f"{HINT} {EDITIONS_HINT}" if editions else HINT,
        "preparing": PREPARING,
        "ready": READY,
        "failed": FAILED,
        "parts": parts,
    }


async def attachment_sheets(
    attachment: memos_api.PrintedAttachment, *, view: bool = False
) -> AttachmentSheets:
    """Листы одного приложения; `view` — для окна просмотра: те же листы, причины своими словами.
    Песочница не ответила — ERR-FILES-006: печать не начнётся."""
    operation = "view" if view else "print"
    meta = attachment.file.meta
    mark = MARK.format(position=attachment.position, number=attachment.memo_number)
    if attachment.replaced_in is not None:
        mark = MARK_EDITION.format(
            position=attachment.position,
            number=attachment.memo_number,
            edition=attachment.replaced_in - 1,
        )
    images: tuple[bytes, ...]
    if meta.content_type.startswith("image/"):
        images, image_type = (attachment.file.data,), meta.content_type
    elif meta.content_type == PDF_TYPE:
        try:
            images, image_type = (
                await render_pages_isolated(attachment.file.data),
                PAGE_CONTENT_TYPE,
            )
        except PagesError as exc:
            record_file_operation(operation, "rejected", exc.problem.value)
            notes = VIEW_NOTES if view else PROBLEM_NOTES
            return _stub(mark, meta.original_name, _problem_note(notes, exc))
        except SandboxFailedError as exc:
            raise _sandbox_failed(operation, exc) from exc
    elif view:
        return await _office_sheet(attachment, mark)
    else:
        record_file_operation(operation, "rejected", "office")
        note = OFFICE_NOTE.format(kind=kind_text(meta.content_type))
        return _stub(mark, meta.original_name, note)
    record_file_operation(operation, "ok")
    return AttachmentSheets(
        sheets=[
            AttachmentSheet(
                mark=SHEET_OF.format(mark=mark, sheet=number, total=len(images)),
                name=meta.original_name,
                image=base64.b64encode(image).decode(),
                image_type=image_type,
            )
            for number, image in enumerate(images, start=1)
        ]
    )


async def _office_sheet(attachment: memos_api.PrintedAttachment, mark: str) -> AttachmentSheets:
    """Word или Excel упрощённым видом; не показать — причина, как у PDF."""
    meta = attachment.file.meta
    kind = kind_text(meta.content_type)
    try:
        shown = await read_office_isolated(attachment.file.data)
    except OfficeError as exc:
        record_file_operation("view", "rejected", exc.problem.value)
        note = office_texts.PROBLEM_NOTES[exc.problem].format(kind=kind)
        return _stub(mark, meta.original_name, note)
    except SandboxFailedError as exc:
        raise _sandbox_failed("view", exc) from exc
    record_file_operation("view", "ok")
    document = shown.document
    view = OfficeView(
        hint=office_texts.HINT,
        paper_mark=office_texts.PAPER_MARK.format(mark=mark),
        gaps=office_texts.gap_lines(document),
        sheets_label=office_texts.SHEETS_LABEL,
        empty=office_texts.EMPTY[document.kind],
        picture_place=office_texts.PICTURE_PLACE,
        document=document,
        images=[base64.b64encode(image).decode() for image in shown.images],
    )
    return AttachmentSheets(
        sheets=[
            AttachmentSheet(
                mark=mark,
                name=meta.original_name,
                note=office_texts.PAPER_NOTE.format(kind=kind),
                office=view,
            )
        ]
    )


def _sandbox_failed(operation: str, exc: SandboxFailedError) -> AppError:
    record_file_operation(operation, "error", "sandbox")
    logger.warning(
        "file_sandbox_failed",
        error_code=ERR_FILE_STORAGE,
        purpose=FilePurpose.MEMO_ATTACHMENT.value,
        detail=str(exc),
    )
    return AppError(code=ERR_FILE_STORAGE, message="Файлы сейчас недоступны.", status_code=503)


def _stub(mark: str, name: str, note: str) -> AttachmentSheets:
    return AttachmentSheets(sheets=[AttachmentSheet(mark=mark, name=name, note=note)])


def _problem_note(notes: dict[PagesProblem, str], exc: PagesError) -> str:
    pages = exc.pages or 0
    word = plural(pages, "страница", "страницы", "страниц")
    return notes[exc.problem].format(pages=f"{pages} {word}")
