"""Отказ в приёме файла: код каталога и текст, который видят гость и персонал (spec 0047 §4).

Тексты — по назначению: у вложения служебной записки свой потолок 10 МБ на любой файл
и ещё Excel (spec 0077 §5.2, §9). Экраны загрузки показывают текст как есть.
"""

from __future__ import annotations

from typing import Final

from hospitality.platform.file_content import FilePurpose, RejectReason
from hospitality.shared.errors import AppError

ERR_FILE_TOO_LARGE: Final = "ERR-FILES-001"
ERR_FILE_TYPE: Final = "ERR-FILES-002"
ERR_FILE_MACROS: Final = "ERR-FILES-003"

_PHOTO_ONLY_TEXT = "Такой файл не подходит. Нужна фотография: JPG, PNG или WebP."
_DOCUMENT_TEXT = "Такой файл не подходит. Подойдёт фото, PDF или документ Word (.docx)."
_TOO_LARGE_TEXT = "Файл слишком большой. Фото — до 5 МБ, документ — до 10 МБ."
_MACROS_TEXT = (
    "В документе есть макросы — такой файл принять нельзя. "
    "Сохраните его как обычный документ Word (.docx) или PDF."
)
_MEMO_TYPE_TEXT = (
    "Такой файл не подходит. Подойдёт PDF, фото (JPG, PNG), документ Word (.docx) "
    "или таблица Excel (.xlsx)."
)
_MEMO_TOO_LARGE_TEXT = "Файл больше 10 МБ. Сожмите фото или разделите документ на части."
_MEMO_MACROS_TEXT = (
    "В файле есть макросы — такой принять нельзя. "
    "Сохраните его как обычный .docx или .xlsx либо как PDF."
)
# Встроенный объект или внешняя связь (sec#62): пересохранение в .docx их сохранило бы, PDF — нет.
_EXTERNAL_TEXT = (
    "В документе есть внешние ссылки или встроенные объекты — такой файл принять нельзя. "
    "Сохраните его как PDF и отправьте снова."
)
_MEMO_EXTERNAL_TEXT = (
    "В файле есть внешние ссылки или встроенные объекты — такой принять нельзя. "
    "Сохраните его как PDF и прикрепите снова."
)


def rejection_error(purpose: FilePurpose, reason: RejectReason) -> AppError:
    # Вложение письма продаж — те же типы и тот же потолок, что у вложения записки.
    memo = purpose in (FilePurpose.MEMO_ATTACHMENT, FilePurpose.SALES_ATTACHMENT)
    if reason is RejectReason.TOO_LARGE:
        message = _MEMO_TOO_LARGE_TEXT if memo else _TOO_LARGE_TEXT
        return AppError(code=ERR_FILE_TOO_LARGE, message=message, status_code=413)
    if reason is RejectReason.MACROS:
        message = _MEMO_MACROS_TEXT if memo else _MACROS_TEXT
        return AppError(code=ERR_FILE_MACROS, message=message, status_code=415)
    if reason is RejectReason.EXTERNAL_CONTENT:
        message = _MEMO_EXTERNAL_TEXT if memo else _EXTERNAL_TEXT
        return AppError(code=ERR_FILE_MACROS, message=message, status_code=415)
    if memo:
        message = _MEMO_TYPE_TEXT
    elif purpose is FilePurpose.GUEST_DOCUMENT:
        message = _DOCUMENT_TEXT
    else:
        message = _PHOTO_ONLY_TEXT
    return AppError(code=ERR_FILE_TYPE, message=message, status_code=415)
