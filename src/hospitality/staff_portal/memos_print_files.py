"""Печать записки вместе с приложениями (spec 0077 §5.2, #1879): листы за запиской, на каждом —
«Приложение 1 к записке СЗ-2026/14 · лист 2 из 3», чтобы выпавший из стопки лист было к чему
привязать.

Страница печати (`memo_print.html`) просит листы одного файла за другим у маршрута
`memos_pages.memo_attachment_sheets` (`static/memo_print_files.js`) и печатает, когда пришли все.
Фото — листом, PDF — страницами-картинками из песочницы (`file_sandbox.render_pages_isolated`):
сам PDF страница кабинета по-прежнему не открывает (spec 0047 §5). Word, Excel и PDF, который
целиком не показать, — отдельный лист с причиной: молча приложение не пропускается.

Отметка живёт только на печатной копии: файл, его сумма и подписанное содержимое не меняются.
Тексты — запись founder-review PR задачи #1879.
"""

from __future__ import annotations

import base64
from typing import Any, Final

from pydantic import BaseModel

from hospitality.modules.memos import api as memos_api
from hospitality.platform.file_pages import (
    MAX_PRINT_PAGES,
    PAGE_CONTENT_TYPE,
    PagesError,
    PagesProblem,
)
from hospitality.platform.file_sandbox import SandboxFailedError, render_pages_isolated
from hospitality.platform.files import ERR_FILE_STORAGE
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.errors import AppError
from hospitality.shared.humanize import plural
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_file_operation
from hospitality.staff_portal.memos_attachments import file_href, kind_text

logger = get_logger(module=__name__)

WITH_FILES: Final = "Печать с приложениями"
MEMO_ONLY: Final = "Только записка"
HINT: Final = (
    "Приложения печатаются за запиской, на каждом листе — её номер. Word и Excel печатаются "
    "отдельно: вместо них выйдет лист с номером."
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


class AttachmentSheet(BaseModel):
    """Лист приложения: картинка (base64) или `note` — почему файла здесь нет."""

    mark: str
    name: str
    image: str | None = None
    image_type: str | None = None
    note: str | None = None


class AttachmentSheets(BaseModel):
    sheets: list[AttachmentSheet]


def print_block(staff: StaffContext, card: memos_api.MemoCard) -> dict[str, Any] | None:
    """Кнопки и адреса листов по порядку «Приложений»; записка без вложений — None."""
    if not card.attachments:
        return None
    return {
        "with_files": WITH_FILES,
        "memo_only": MEMO_ONLY,
        "hint": HINT,
        "preparing": PREPARING,
        "ready": READY,
        "failed": FAILED,
        "sources": [f"{file_href(staff, card.id, item.id)}/sheets" for item in card.attachments],
    }


async def attachment_sheets(attachment: memos_api.PrintedAttachment) -> AttachmentSheets:
    """Листы одного приложения. Песочница не ответила — ERR-FILES-006: печать не начнётся."""
    meta = attachment.file.meta
    mark = MARK.format(position=attachment.position, number=attachment.memo_number)
    images: tuple[bytes, ...]
    if meta.content_type.startswith("image/"):
        images, image_type = (attachment.file.data,), meta.content_type
    elif meta.content_type == "application/pdf":
        try:
            images, image_type = (
                await render_pages_isolated(attachment.file.data),
                PAGE_CONTENT_TYPE,
            )
        except PagesError as exc:
            record_file_operation("print", "rejected", exc.problem.value)
            return _stub(mark, meta.original_name, _problem_note(exc))
        except SandboxFailedError as exc:
            record_file_operation("print", "error", "sandbox")
            logger.warning(
                "file_sandbox_failed",
                error_code=ERR_FILE_STORAGE,
                purpose=meta.purpose.value,
                detail=str(exc),
            )
            raise AppError(
                code=ERR_FILE_STORAGE, message="Файлы сейчас недоступны.", status_code=503
            ) from exc
    else:
        record_file_operation("print", "rejected", "office")
        note = OFFICE_NOTE.format(kind=kind_text(meta.content_type))
        return _stub(mark, meta.original_name, note)
    record_file_operation("print", "ok")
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


def _stub(mark: str, name: str, note: str) -> AttachmentSheets:
    return AttachmentSheets(sheets=[AttachmentSheet(mark=mark, name=name, note=note)])


def _problem_note(exc: PagesError) -> str:
    pages = exc.pages or 0
    word = plural(pages, "страница", "страницы", "страниц")
    return PROBLEM_NOTES[exc.problem].format(pages=f"{pages} {word}")
