"""Страница раздела «Передача смены» при включённом флаге отеля (spec 0103 §2, §4, #1561).

Адрес и ключ раздела прежние (`/handover`, `handover`): маршрут — `demo_pages.py`, он отдаёт
сюда, когда `TenantConfig.shift_handover.enabled`; выключен — прежний ручной бланк. Вкладки:
«Касса» — передача идущей смены или смены из `?date=ГГГГ-ММ-ДД&shift=ключ` (открытие создаёт
черновик, как «взять бланк»), «Хвосты» (`?tab=tails`, #1562) — всему ресепшену, «Прошлые
смены» (`?tab=history`) — старшему ресепшена и менеджеру, «Подписи» (`?tab=signatures`) — всем,
когда у отеля подписи смены в программе (`handover_signatures.py`, #1564). Подтверждение
коллеги на общем экране — окно `handover_colleague.py` на «Кассе» и «Хвостах» (#1565).
Расчёт и права — модуль `shift_handover`; вид — `handover_cash.py` и `handover_tails.py`.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import HTTPException, Request, Response

from hospitality.modules.shift_handover import api as handover_api
from hospitality.platform import staff_auth
from hospitality.platform.config import TenantConfig, load_tenant_config
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.staff_portal import (
    handover_cash,
    handover_colleague,
    handover_signatures,
    handover_tails,
    memos_texts,
    pages,
)
from hospitality.staff_portal.timesheet_month import CONFIRM_KEYS


def module_on(config: TenantConfig | None) -> bool:
    """Раздел ведёт модуль: флаг отеля включён (с банками — иначе конфиг не сохранится)."""
    return config is not None and config.shift_handover.enabled


async def module_on_for_slug(tenant_slug: str) -> bool:
    """До входа: ведёт ли раздел модуль у отеля этого адреса. Без модуля и без выключателей
    окружения адрес отвечает 404 и анониму, как раньше, — снаружи раздела не видно."""
    hotel = await staff_auth.find_hotel(tenant_slug)
    if hotel is None:
        return False
    async with platform_session_scope() as session:
        try:
            config = await load_tenant_config(session, hotel.tenant_id)
        except AppError:
            return False
    return module_on(config)


def is_senior(staff: StaffContext) -> bool:
    return staff.role_key in (StaffRole.SENIOR, StaffRole.MANAGER)


def _shift_date(text: str | None) -> date | None:
    try:
        return date.fromisoformat(text) if text else None
    except ValueError:
        raise HTTPException(status_code=404) from None


async def cash_page(request: Request, staff: StaffContext, config: TenantConfig) -> Response:
    base = f"/staff/{staff.tenant_slug}"
    senior = is_senior(staff)
    signatures = config.shift_handover.signatures_enabled
    tab = handover_signatures.tab_of(request, senior=senior, signatures=signatures)
    common: dict[str, Any] = {
        "tenant_name": staff.tenant_name,
        "trial": config.shift_handover.trial,
        "senior": senior,
        "signatures": signatures,
        "tab": tab,
        "base_href": f"{base}/handover",
    }
    if tab == "signatures":
        return await handover_signatures.signatures_page(staff, common)
    if tab == "tails":
        return await pages.hotel_page(
            staff,
            "handover.html",
            **common,
            **await handover_tails.tails_context(staff, config),
            colleague=await handover_colleague.return_dialog(staff, config),
            return_here=handover_colleague.RETURN_HERE,
            tails_api=f"{base}/api/handover/tails",
            # Окно подтверждения закрытия хвоста — тот же канон окна, что у кассы.
            memos_api=f"{base}/api/handover/tails",
            confirm_messages={key: memos_texts.MESSAGES[key] for key in CONFIRM_KEYS},
            signature_href="#",
        )
    if tab == "history":
        rows = await handover_api.list_handovers(staff)
        return await pages.hotel_page(
            staff, "handover.html", history=handover_cash.history_rows(rows), **common
        )
    shift_date = _shift_date(request.query_params.get("date"))
    shift_key = request.query_params.get("shift")
    try:
        if shift_date is not None and shift_key:
            handover = await handover_api.open_handover(staff, shift_date, shift_key)
        else:
            handover = await handover_api.open_current(staff)
    except AppError as error:
        if error.code in (handover_api.ERR_HANDOVER_BAD_VALUE, handover_api.ERR_HANDOVER_NOT_FOUND):
            raise HTTPException(status_code=404) from error
        raise
    api = f"{base}/api/handover"
    now = utc_now().astimezone(config.tzinfo)
    signers = await handover_api.signer_options(staff) if signatures else []
    return await pages.hotel_page(
        staff,
        "handover.html",
        **common,
        **handover_cash.sheet_context(
            handover, config.tzinfo, senior=senior, signatures=signatures
        ),
        signer_options=handover_signatures.option_rows(signers),
        signer_rows=handover_signatures.signer_rows(handover, config.tzinfo),
        sign_marks=handover_signatures.sign_marks(handover, config.tzinfo),
        awaits_me=handover_signatures.awaits_me(handover, staff),
        colleague=handover_colleague.sign_dialog(handover, staff, config),
        previous=handover_cash.previous_link(handover, config.shift_handover, now),
        api_href=f"{api}/{handover.id}",
        paper_api_href=f"{api}/paper",
        print_href=f"{base}/handover/{handover.id}/print?auto=1",
        # Окно подтверждения исправления после закрытия — `_memo_confirm.html` (канон окна).
        memos_api=api,
        confirm_messages={key: memos_texts.MESSAGES[key] for key in CONFIRM_KEYS},
        signature_href="#",
    )
