"""Кому открыт раздел «Жалобы» и его адреса (spec 0119 §3, #1938).

Читают и ведут дела служба жалоб и менеджер отеля, ресепшен — нет: жалуются и на стойку. Право
держит домен (`feedback_api.reads_complaints` и `by` каждого чтения), а не меню: чужому — тот
же 404, что у несуществующего дела. Записать жалобу со слов гостя вправе любой сотрудник, пока
жалобы включены; прочитать её потом — только читатель дел.

Раздел есть, пока у отеля назначена служба жалоб: выключили — новых дел нет, а открытые
доводят в нём, другой двери у них нет. Отдельный файл — чтобы очередь и меню не тянули за собой
страницы раздела (`complaints.py` сам читает конфиг через `queue`).
"""

from __future__ import annotations

import uuid
from typing import Final

from hospitality.modules.feedback import api as feedback_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext

NAV_TITLE: Final = "Жалобы"


def section_on(config: TenantConfig | None) -> bool:
    """Раздел у отеля есть: служба жалоб назначена (и после выключения — ради открытых дел)."""
    return config is not None and config.complaints.service_key is not None


def recording_on(config: TenantConfig | None) -> bool:
    """«Записать жалобу» — только пока жалобы включены: новых дел выключенные не заводят."""
    return config is not None and config.complaints.enabled


def reader(staff: StaffContext) -> feedback_api.ComplaintStaff:
    """Личность для домена: он сам решает, вправе ли она читать дела."""
    return feedback_api.ComplaintStaff(
        actor=staff.actor(), is_manager=staff.role_key is StaffRole.MANAGER
    )


def can_read(staff: StaffContext, config: TenantConfig | None) -> bool:
    """Меню, главная и сводка дня — кому показать раздел и его числа."""
    return (
        config is not None
        and section_on(config)
        and feedback_api.reads_complaints(config.complaints, reader(staff))
    )


def list_path(tenant_slug: str) -> str:
    return f"/staff/{tenant_slug}/complaints"


def new_path(tenant_slug: str) -> str:
    return f"{list_path(tenant_slug)}/new"


def report_path(tenant_slug: str) -> str:
    return f"{list_path(tenant_slug)}/report"


def sheets_path(tenant_slug: str) -> str:
    return f"{list_path(tenant_slug)}/qr"


def case_path(tenant_slug: str, complaint_id: uuid.UUID) -> str:
    return f"{list_path(tenant_slug)}/{complaint_id}"
