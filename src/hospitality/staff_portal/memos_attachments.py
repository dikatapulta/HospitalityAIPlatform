"""Вложения записки на экранах (spec 0077 §5.2, #1369, PR 9в): блок «Вложения» черновика
и карточки. Тексты — запись founder-review PR #1377 («тексты вложений», вариант 1); отказ
в приёме файла пишет узел файлов (`platform/file_rejections.py`), шестой файл — модуль.

Загрузка (#1743, слово основателя 23.12): выбранный файл сразу встаёт строкой со значком
«Загружается…» (у большого — проценты), выбранный до заголовка и текста — ждёт сохранения
черновика, не загрузившийся — причина у самого файла, «Повторить» и «Убрать»; пока хоть один
файл не загружен, «Отправить…» не уходит. Тексты — запись founder-review PR #1749.

Вложение-основание (#1593): при флаге приёма — отметка «Денежная записка» у обычной записки
и подсказка у «Возврата депозита»; без файла отправку держат страница и модуль (`basis_required`).
Тексты — запись founder-review PR #1628.

Данные — `MemoCard.attachments` модуля (сумма от байтов хранилища) и `AttachedFile` —
строка, только что прикреплённая (`memos_attachments_api`). Файл открывает маршрут
`memos_pages.memo_attachment` (`files.file_response`): фото — просмотром, PDF, Word
и Excel — скачиванием; на странице — окном просмотра `_file_viewer.html` (#1782), у отправленной
записки — с пометкой, «Печать» и «Скачать»: фото и PDF листами (#1907), Word и Excel упрощённым
видом (#1911). Тексты — записи founder-review PR этих задач. Кто видит файл — модуль, как карточку.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from typing import Any, Final

from hospitality.modules.memos import api as memos_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.file_content import DOCX_CONTENT_TYPE, XLSX_CONTENT_TYPE
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.memos import base_path

ATTACH_BUTTON: Final = "Прикрепить файл"
ATTACH_HINT: Final = (
    "До {count} файлов, каждый до 10 МБ: PDF, фото, Word или Excel. Подпись ставится и под "
    "файлами. Паспорта и удостоверения гостей не прикрепляйте."
)
FILE_UPLOADING: Final = "Загружается…"
FILE_PERCENT: Final = "Загружается… {percent} %"
FILE_WAITING: Final = "Загрузится, когда заполните заголовок и текст"
FILE_FAILED: Final = "Не загрузилось."
RETRY: Final = "Повторить"
SEND_WAIT: Final = "Дождитесь загрузки файлов"
SEND_FAILED: Final = "Файл не загрузился: повторите или уберите его"
ATTACH_FULL: Final = "Прикреплено {count} файлов — больше нельзя."
REMOVE: Final = "Убрать"
DRAFT_TITLE: Final = "Вложения"
CARD_TITLE: Final = "Вложения ({count})"
SIGN_HINT: Final = "Перед подписью откройте вложения — подпись ставится и под ними."
SHEETS_PRINT: Final = "Печать"
SHEETS_DOWNLOAD: Final = "Скачать"
SHEETS_PREPARING: Final = "Готовим страницы…"
MONEY_LABEL: Final = "Денежная записка — возврат, оплата, комиссионные"
MONEY_HINT: Final = (
    "Приложите основание — например, акт сверки, письмо заказчика или акт о проведённом "
    "и оплаченном банкете. Без файла записку не отправить."
)
DEPOSIT_BASIS_HINT: Final = (
    "Приложите основание возврата: письмо заказчика и акт сверки. Без файла записку не отправить."
)
_MB: Final = 1024 * 1024

# Выбор файла — без HEIC: iPhone тогда сам отдаёт JPEG из галереи и с камеры (канон
# гостевых загрузок, `channels/web/page.py`). Тип по байтам проверяет узел файлов.
ACCEPT: Final = ",".join(
    (
        ".pdf",
        "application/pdf",
        "image/jpeg",
        "image/png",
        "image/webp",
        ".docx",
        DOCX_CONTENT_TYPE,
        ".xlsx",
        XLSX_CONTENT_TYPE,
    )
)
PDF_TYPE: Final = "application/pdf"
_KINDS: Final = {
    PDF_TYPE: "PDF",
    DOCX_CONTENT_TYPE: "Word",
    XLSX_CONTENT_TYPE: "Excel",
}


def size_text(size_bytes: int) -> str:
    """«2,3 МБ», «340 КБ» — размер вложения на экране и на листе (тексты PR #1377)."""
    if size_bytes >= _MB:
        return f"{size_bytes / _MB:.1f}".replace(".", ",").removesuffix(",0") + " МБ"
    return f"{max(1, round(size_bytes / 1024))} КБ"


def kind_text(content_type: str) -> str:
    """Вид файла в строке «КП_мебель.pdf · PDF, 2,3 МБ»: фото хранится WebP — «Фото»."""
    return "Фото" if content_type.startswith("image/") else _KINDS.get(content_type, "Файл")


def file_href(staff: StaffContext, memo_id: uuid.UUID, attachment_id: uuid.UUID) -> str:
    return f"{base_path(staff.tenant_slug)}/{memo_id}/attachments/{attachment_id}"


def sheets_href(staff: StaffContext, memo_id: uuid.UUID, attachment_id: uuid.UUID) -> str:
    """Листы вложения картинками с пометкой — у печати и окна просмотра маршрут один."""
    return f"{file_href(staff, memo_id, attachment_id)}/sheets"


def file_row(
    staff: StaffContext,
    memo_id: uuid.UUID,
    attachment: memos_api.MemoAttachmentRead | memos_api.AttachedFile,
) -> dict[str, str]:
    """Строка файла — одна у черновика, карточки и ответа прикрепления; `view` — чем её
    открывает `static/file_viewer.js`."""
    return {
        "id": str(attachment.id),
        "name": attachment.name,
        "meta": f"{kind_text(attachment.content_type)}, {size_text(attachment.size_bytes)}",
        "href": file_href(staff, memo_id, attachment.id),
        "view": "photo" if attachment.content_type.startswith("image/") else "file",
    }


def draft_block(
    staff: StaffContext, config: TenantConfig, card: memos_api.MemoCard | None
) -> dict[str, Any] | None:
    """Блок черновика: строки с «Убрать» и «Прикрепить файл» при флаге приёма, с ним же —
    отметка «Денежная записка» и подсказка основания «Возврата депозита» (#1593). Флаг снят —
    приложенное раньше («на основе») видно и убирается, нового не прикрепить, основание не
    требуется; файлов нет — блока нет."""
    rows = [file_row(staff, card.id, item) for item in card.attachments] if card else []
    accepting = config.memo_attachments_enabled
    if not accepting and not rows:
        return None
    limit = memos_api.MAX_ATTACHMENTS
    return {
        "title": DRAFT_TITLE,
        "rows": rows,
        "accepting": accepting,
        "max": limit,
        "accept": ACCEPT,
        "button": ATTACH_BUTTON,
        "uploading": FILE_UPLOADING,
        "percent": FILE_PERCENT,
        "waiting": FILE_WAITING,
        "failed": FILE_FAILED,
        "retry": RETRY,
        "send_wait": SEND_WAIT,
        "send_failed": SEND_FAILED,
        "hint": ATTACH_HINT.format(count=limit),
        "full": ATTACH_FULL.format(count=limit),
        "remove": REMOVE,
        "money_label": MONEY_LABEL,
        "money_hint": MONEY_HINT,
        "money_checked": bool(card and card.monetary),
        "deposit_hint": DEPOSIT_BASIS_HINT,
    }


def card_block(
    staff: StaffContext,
    card: memos_api.MemoCard,
    *,
    tags: Mapping[uuid.UUID, str] | None = None,
    gone: Sequence[dict[str, Any]] = (),
    editions: Sequence[dict[str, Any]] = (),
) -> dict[str, Any] | None:
    """«Вложения (n)» на карточке — каждому, кто её видит (ознакомляемому тоже); у записки
    без вложений блока нет. У записки с редакциями (`memos_revision_history.card_files`, spec 0095
    §5.2) — ещё пометки добавленных файлов (`tags`), убранные (`gone`) и прежние редакции
    (`editions`). `sheets` — тексты окна с листами (#1907): у черновика нет номера
    для пометки, и окно у него прежнее."""
    if not (card.attachments or gone or editions):
        return None
    marks = tags or {}
    return {
        "title": CARD_TITLE.format(count=len(card.attachments) + len(editions)),
        "rows": [
            {**card_row(staff, card, item), "tag": marks.get(item.id)} for item in card.attachments
        ],
        "gone": gone,
        "editions": editions,
        "sign_hint": SIGN_HINT if card.attachments else None,
        "sheets": (
            {
                "print": SHEETS_PRINT,
                "download": SHEETS_DOWNLOAD,
                "preparing": SHEETS_PREPARING,
                "running": texts.PRINT_HEADING.format(
                    kind=texts.KIND[card.kind], number=card.number
                ),
            }
            if card.number
            else None
        ),
    }


def card_row(
    staff: StaffContext, card: memos_api.MemoCard, attachment: memos_api.MemoAttachmentRead
) -> dict[str, str]:
    """Строка карточки: у файла отправленной записки — ещё адрес листов (`sheets`)."""
    row = file_row(staff, card.id, attachment)
    if card.number:
        row["sheets"] = f"{sheets_href(staff, card.id, attachment.id)}?view=1"
    return row


def content_changed_text(card: memos_api.MemoCard) -> str:
    """Строка о правке после отправки: у записки с вложениями хэш покрывает и файлы."""
    return texts.CONTENT_CHANGED_WITH_FILES if card.attachments else texts.CONTENT_CHANGED
