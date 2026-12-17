"""Логотип отеля на печатной записке (spec 0077 §5.1; #1225): карточка экрана «Шаблоны»,
правки и отдача файла.

Файл тенанта назначения `document_logo` (`platform/files.py`), ссылка на него —
`TenantConfig.document_logo_file_id`. Замена — канон `chat_look.py`: новый файл в узел →
ссылка под блокировкой строки тенанта → удаление прежнего после коммита. Отдельно от
знака гостевого чата: на бланк идёт полный логотип с названием, и в открытый чат он не
попадает. Нет логотипа — на лист ставится знак чата, а рядом название отеля.
"""

from __future__ import annotations

import base64
import uuid
from typing import Any, Final

from hospitality.channels.web import look as web_look
from hospitality.platform.config import TenantConfig, mutate_tenant_config
from hospitality.platform.files import (
    ERR_FILE_NOT_FOUND,
    FilePurpose,
    StoredFile,
    delete_file,
    read_file,
    store_upload,
)
from hospitality.platform.models import StaffAction
from hospitality.platform.staff_actions import StaffActionRecord, record_staff_action
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import memos
from hospitality.staff_portal import memos_texts as texts

logger = get_logger(module=__name__)

# Вид картинки на листе: размер задаёт memo_print.css.
LOGO: Final = "logo"
SIGN: Final = "sign"


def print_logo(staff: StaffContext, config: TenantConfig) -> dict[str, str] | None:
    """Что стоит слева вверху листа: логотип, знак гостевого чата или ничего (None)."""
    if config.document_logo_file_id is not None:
        return {"kind": LOGO, "url": _logo_url(staff, config.document_logo_file_id)}
    sign = web_look.logo_url(staff.tenant_slug, config.guest_chat_look)
    return {"kind": SIGN, "url": sign} if sign is not None else None


async def embedded_logo(config: TenantConfig) -> dict[str, str] | None:
    """То же, что `print_logo`, картинкой внутри файла архива (spec 0088 §4): он открывается
    без кабинета. Картинка не читается — лист с названием отеля: архив важнее логотипа."""
    kind, file_id = LOGO, config.document_logo_file_id
    if file_id is None:
        kind, file_id = SIGN, config.guest_chat_look.logo_file_id
    if file_id is None:
        return None
    try:
        stored = await read_file(file_id)
    except AppError as exc:
        logger.warning("memo_archive_logo_unreadable", file_id=str(file_id), error_code=exc.code)
        return None
    data = base64.b64encode(stored.data).decode("ascii")
    return {"kind": kind, "url": f"data:{stored.meta.content_type};base64,{data}"}


def card_context(staff: StaffContext, config: TenantConfig) -> dict[str, Any]:
    """Карточка «Логотип для печати» на экране «Шаблоны» (`_memo_logo.html`)."""
    file_id = config.document_logo_file_id
    return {
        "logo_api": f"/staff/{staff.tenant_slug}/api/memos/logo",
        "logo_url": _logo_url(staff, file_id) if file_id is not None else None,
        "logo_title": texts.LOGO_TITLE,
        "logo_hint": texts.LOGO_HINT,
        "logo_upload": texts.LOGO_REPLACE if file_id is not None else texts.LOGO_UPLOAD,
        "logo_remove": texts.LOGO_REMOVE,
        "logo_failed": texts.LOGO_FAILED,
    }


async def read_logo(config: TenantConfig, file_id: uuid.UUID) -> StoredFile:
    """Отдаётся только файл, что сейчас стоит логотипом: иначе этот адрес выдал бы любому
    сотруднику любой файл отеля по id — документ гостя или фото требования."""
    if config.document_logo_file_id != file_id:
        raise AppError(code=ERR_FILE_NOT_FOUND, message="File not found", status_code=404)
    return await read_file(file_id)


async def set_logo(staff: StaffContext, data: bytes, original_name: str) -> None:
    """«Загрузить» / «Заменить»: негодный файл — ERR-FILES-001…003 текстом узла."""
    meta = await store_upload(
        FilePurpose.DOCUMENT_LOGO, data, original_name, uploaded_by_user_id=staff.user_id
    )
    try:
        previous = await _swap(staff, meta.id)
    except BaseException:
        # Конфига нет или запись упала — файл без ссылки не нужен никому.
        await _delete_quietly(meta.id)
        raise
    if previous is not None:
        await _delete_quietly(previous)
    logger.info(
        "staff.document_logo_set",
        file_id=str(meta.id),
        replaced=previous is not None,
        user_id=str(staff.user_id),
    )


async def remove_logo(staff: StaffContext) -> None:
    """«Убрать»: ссылка снимается, файл удаляется. Логотипа нет — без изменений."""
    previous = await _swap(staff, None)
    if previous is not None:
        await _delete_quietly(previous)
        logger.info("staff.document_logo_removed", user_id=str(staff.user_id))


def _logo_url(staff: StaffContext, file_id: uuid.UUID) -> str:
    return f"{memos.base_path(staff.tenant_slug)}/logo/{file_id}"


async def _swap(staff: StaffContext, new_id: uuid.UUID | None) -> uuid.UUID | None:
    """Поставить ссылку под блокировкой; вернуть прежний id — его файл удаляет вызывающий.
    Смена — строка журнала «Изменён логотип для печати» той же транзакцией (sec#44)."""
    previous: list[uuid.UUID | None] = []

    def mutate(config: TenantConfig) -> TenantConfig:
        previous.append(config.document_logo_file_id)
        return config.model_copy(update={"document_logo_file_id": new_id})

    with tenant_context(staff.tenant_id):
        async with session_scope() as session:
            await mutate_tenant_config(session, staff.tenant_id, mutate)
            if previous[-1] != new_id:
                record_staff_action(
                    session, staff.actor(), StaffActionRecord(action=StaffAction.MEMO_LOGO_CHANGED)
                )
    return previous[-1]


async def _delete_quietly(file_id: uuid.UUID) -> None:
    """Удалить файл узла; не удалился — WARNING (место на томе), а не отказ менеджеру."""
    try:
        await delete_file(file_id)
    except Exception:
        logger.warning("document_logo_cleanup_failed", file_id=str(file_id), exc_info=True)
