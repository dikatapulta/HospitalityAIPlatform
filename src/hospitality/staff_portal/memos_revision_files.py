"""Файлы в форме новой редакции (spec 0095 §5.2, #1957): «Приложения» отправленной записки
правит тот, чья сейчас правка, — убрать, вернуть, прикрепить новый. Новый файл сервер принимает
сразу (`memos_revision_api`), но частью записки он станет сдачей редакции: до неё его видит только
приложивший (`MemoCard.staged_files`). Убранный остаётся у прежней редакции.

Строки и слова загрузки — те же, что у черновика (`memos_attachments.py`); страницу ведёт
`static/memo_revision_files.js`.
"""

from __future__ import annotations

import uuid
from pathlib import PurePosixPath
from typing import Any, Final

from hospitality.modules.memos import api as memos_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.file_content import DOCX_CONTENT_TYPE, XLSX_CONTENT_TYPE
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal import memos_attachments as files
from hospitality.staff_portal import memos_revision_texts as rtexts

# Имя приложенного файла узел приводит к расширению сохранённого типа (`clean_original_name`); фото
# хранится WebP — всё, чего здесь нет, фото.
_TYPES: Final = {
    ".pdf": files.PDF_TYPE,
    ".docx": DOCX_CONTENT_TYPE,
    ".xlsx": XLSX_CONTENT_TYPE,
}


def staged_row(
    staff: StaffContext, memo_id: uuid.UUID, file: memos_api.StagedFile
) -> dict[str, Any]:
    """Строка файла, приложенного к ещё не сданной редакции."""
    suffix = PurePosixPath(file.name).suffix.lower()
    attached = memos_api.AttachedFile(
        id=file.id,
        position=0,  # место в «Приложениях» даст сдача редакции
        name=file.name,
        content_type=_TYPES.get(suffix, "image/webp"),
        size_bytes=file.size_bytes,
    )
    return {**files.file_row(staff, memo_id, attached), "staged": True}


def edit_block(
    staff: StaffContext, config: TenantConfig, card: memos_api.MemoCard
) -> dict[str, Any] | None:
    """Блок «Вложения» формы: файлы записки и приложенные к этой правке. Приём у отеля выключен —
    прежние видно и можно убрать, нового не прикрепить; нет ни файлов, ни приёма — None."""
    accepting = config.memo_attachments_enabled
    if not (accepting or card.attachments):
        return None
    limit = memos_api.MAX_ATTACHMENTS
    return {
        "title": rtexts.FILES,
        "rows": [
            *(files.file_row(staff, card.id, item) for item in card.attachments),
            *(staged_row(staff, card.id, item) for item in card.staged_files),
        ],
        "accepting": accepting,
        "max": limit,
        "accept": files.ACCEPT,
        "button": files.ATTACH_BUTTON,
        "uploading": files.FILE_UPLOADING,
        "percent": files.FILE_PERCENT,
        "failed": files.FILE_FAILED,
        "retry": files.RETRY,
        "remove": files.REMOVE,
        "restore": rtexts.FILES_RESTORE,
        "replace_hint": rtexts.FILES_HINT,
        "hint": files.ATTACH_HINT.format(count=limit),
        "full": files.ATTACH_FULL.format(count=limit),
    }
