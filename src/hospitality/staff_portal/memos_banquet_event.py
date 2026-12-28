"""«Изменить» и «Отменить мероприятие» на экранах (spec 0117 §6, #1902): кнопки у автора, страница с
формой изменения и причиной отмены, слова на закрытой записке и уведомления о ней.

Поля формы — те же, что у «Нового банкета» (`memos_banquets.form_fields`), заполнены нынешними
данными. Право и деньги проверяет модуль (`banquet_change_plan.py`); действия —
`memos_banquet_api.py`, страница — `memos_banquet_pages.py`.
"""

from __future__ import annotations

import uuid
from datetime import tzinfo
from typing import Any

from hospitality.modules.memos import api as memos_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal import memos_banquet_texts as btexts
from hospitality.staff_portal import memos_banquets
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.checkin import format_local
from hospitality.staff_portal.memos import card_href, confirm_context, confirmation_parts

Status = memos_api.MemoStatus
Kind = memos_api.BanquetChangeKind


def closed_line(card: memos_api.MemoCard, zone: tzinfo) -> str | None:
    """«Мероприятие отменил(а) …» с причиной — карточке и печати; действует — None."""
    closed = card.banquet_closed
    if closed is None:
        return None
    who = ", ".join(part for part in (closed.signer_name, closed.signer_job_title) if part)
    line = btexts.CLOSED[closed.kind].format(who=who, when=format_local(closed.changed_at, zone))
    if closed.reason is None:
        return line
    return f"{line} {btexts.CLOSED_REASON.format(reason=closed.reason)}"


def _replacement(staff: StaffContext, card: memos_api.MemoCard) -> dict[str, str] | None:
    """Что теперь вместо этой записки: автору — ссылкой, и черновик тоже; остальным — номером,
    когда она отправлена."""
    closed = card.banquet_closed
    place = None if closed is None else closed.replacement
    if place is not None:
        draft = place.status is Status.DRAFT
        return {
            "text": btexts.REPLACED_BY_DRAFT if place.number is None else btexts.REPLACED_BY,
            "href": card_href(staff, place.memo_id) + ("/edit" if draft else ""),
            "number": place.number or btexts.REPLACEMENT_DRAFT,
        }
    if card.replaced_by_number is None:
        return None
    return {"text": btexts.REPLACED_BY, "href": "", "number": card.replaced_by_number}


def closed_block(
    staff: StaffContext, card: memos_api.MemoCard, zone: tzinfo
) -> dict[str, Any] | None:
    """Вверху карточки: мероприятие изменили или отменили и какая записка вместо этой. Второе — и у
    обычной записки, которую автор написал заново."""
    closed, replacement = card.banquet_closed, _replacement(staff, card)
    if closed is None and replacement is None:
        return None
    method = ""
    if closed is not None:
        parts = confirmation_parts(
            closed.method,
            closed.proof_status,
            password_reset_at=closed.password_reset_at,
            key_reset_revoked_at=closed.key_reset_revoked_at,
            key_bound_after_reset_at=closed.key_bound_after_reset_at,
            mismatch=btexts.CLOSED_MISMATCH,
            zone=zone,
        )
        method = "; ".join(part for part in parts if part)  # когда — уже сказано строкой выше
    return {"line": closed_line(card, zone), "method": method, "replacement": replacement}


def manage_block(staff: StaffContext, card: memos_api.MemoCard) -> dict[str, Any] | None:
    """Кнопки мероприятия — автору действующей версии; деньги выданы — вместо них, почему."""
    banquet = card.banquet
    if banquet is None or not banquet.memos or card.banquet_closed is not None:
        return None
    if banquet.paid:
        return {"paid": btexts.PAID, "href": None}
    return {
        "paid": None,
        "href": f"{card_href(staff, card.id)}/banquet",
        "change": btexts.CHANGE,
        "cancel": btexts.CANCEL,
    }


async def page_context(
    staff: StaffContext, config: TenantConfig, memo_id: uuid.UUID
) -> dict[str, Any] | None:
    """Страница «Изменить мероприятие»: форма с нынешними данными и отмена с причиной. Менять здесь
    нечего — записка прежней версии, не банкетная или вошедший не автор — None; чужая —
    ERR-MEMO-001. Порядков или стандартов нет — формы нет, а отменить можно."""
    card = await memos_api.get_memo(staff, memo_id)
    manage = manage_block(staff, card)
    if manage is None or card.banquet is None:
        return None
    # Стоимость стоит только в записке о снабжении — у остальных её нет и на карточке.
    supply = card.banquet.memos[-1].memo_id
    full = (await memos_api.get_memo(staff, supply)).banquet if supply != card.id else card.banquet
    form = None
    if memos_api.runs_banquets(config, staff.user_id) and full is not None:
        form = await memos_banquets.form_fields(staff, full)
    return {
        **confirm_context(staff),
        "event": f"{card.id}/banquet",
        "paid": manage["paid"],
        "form": form,
        "gone": None if form is not None else btexts.CHANGE_GONE,
        "texts": btexts,
        "card_href": card_href(staff, card.id),
        "reason_max": memos_api.BANQUET_REASON_MAX_CHARS,
        "reason_label": btexts.CANCEL_REASON,
        "fill_reason": texts.MESSAGES["reason_required"],
    }


def push_text(kind: memos_api.BanquetChangeKind, memo: memos_api.ClosedMemo) -> str:
    """Уведомление участнику закрытой записки: номер, без названия мероприятия, имён и сумм."""
    return btexts.PUSH_CLOSED[kind, memo.taken_off].format(number=memo.number)
