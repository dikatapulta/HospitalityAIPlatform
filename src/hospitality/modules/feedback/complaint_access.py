"""Кто читает и ведёт дела о жалобах (spec 0119 §3) — одно правило на все входы.

Сотрудник службы жалоб и менеджер отеля. Ресепшен — нет, хотя заявки всех служб он видит
(`staff_services.sees_all_services`): жалуются и на стойку. Отказ — тот же 404, что у
несуществующего дела: по ответу не узнать, что жалоба есть.

Право не зависит от `enabled`: жалобы выключили, а открытые дела надо довести — карточку
дела очередь закрыть не может.
"""

from __future__ import annotations

import uuid
from typing import Final

from hospitality.modules.feedback.complaint_schemas import ComplaintStaff
from hospitality.platform.complaints_config import ComplaintsConfig
from hospitality.platform.config import TENANT_NOT_CONFIGURED_ERROR_CODE, load_tenant_config
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

# Коды каталога (docs/runbooks/errors.md, R-8). 004, 005 и 007 поднимает форма без кода
# (`channels/web/complaint`): отказ до домена, но коды одной области живут рядом.
ERR_COMPLAINT_DISABLED: Final = "ERR-COMPLAINT-001"
ERR_COMPLAINT_NOT_FOUND: Final = "ERR-COMPLAINT-002"
ERR_COMPLAINT_NOT_APPLICABLE: Final = "ERR-COMPLAINT-003"
ERR_COMPLAINT_FORM_INVALID: Final = "ERR-COMPLAINT-004"
ERR_COMPLAINT_RATE_LIMITED: Final = "ERR-COMPLAINT-005"
ERR_COMPLAINT_CARD_FAILED: Final = "ERR-COMPLAINT-006"
ERR_COMPLAINT_FORM_BUSY: Final = "ERR-COMPLAINT-007"


async def load_complaints_config() -> ComplaintsConfig:
    """Настройка жалоб отеля; конфига нет (онбординг не завершён) — выключено."""
    try:
        async with session_scope() as session:
            return (await load_tenant_config(session, current_tenant_id())).complaints
    except AppError as error:
        if error.code != TENANT_NOT_CONFIGURED_ERROR_CODE:
            raise
        return ComplaintsConfig()


def reads_complaints(config: ComplaintsConfig, by: ComplaintStaff) -> bool:
    return by.is_manager or (
        config.service_key is not None and config.service_key in by.actor.service_keys
    )


async def ensure_reads_complaints(by: ComplaintStaff) -> None:
    if not reads_complaints(await load_complaints_config(), by):
        logger.info("complaint_access_rejected", user_id=str(by.actor.user_id))
        raise not_found()


def not_found() -> AppError:
    return AppError(code=ERR_COMPLAINT_NOT_FOUND, message="Complaint not found", status_code=404)


def not_applicable(complaint_id: uuid.UUID, reason: str) -> AppError:
    return AppError(
        code=ERR_COMPLAINT_NOT_APPLICABLE,
        message=f"Action does not apply to complaint {complaint_id}: {reason}",
        status_code=409,
    )
