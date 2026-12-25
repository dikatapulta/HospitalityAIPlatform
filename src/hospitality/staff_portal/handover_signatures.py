"""Подписи смены в кабинете (spec 0103 §6, §8; #1564): состав смены на бланке, строка подписей
над бланком, отметки печати и вкладка «Подписи» — «Ждут моей подписи».

Включено флагом отеля `shift_handover.signatures_enabled`; выключен — касса работает как была,
с «Подписано на бумаге». Подписывают модуль и окно подтверждения действия под именем
(`_memo_confirm.html`, `static/handover_signatures.js`): каждый — в своей сессии, со своего
телефона. Здесь только вид: имена — снимок модуля, время — по поясу отеля.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Final
from zoneinfo import ZoneInfo

from fastapi import Request, Response

from hospitality.modules.shift_handover import api as handover_api
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal import memos_texts, pages
from hospitality.staff_portal.timesheet_month import CONFIRM_KEYS

_SIDES: Final = (
    (handover_api.SignatureSide.OUT, "out", "Смену сдали"),
    (handover_api.SignatureSide.IN, "in", "Смену приняли"),
)
NOT_SIGNED: Final = "не подписал(а) в программе"


def _time(moment: datetime, zone: ZoneInfo) -> str:
    return moment.astimezone(zone).strftime("%H:%M %d.%m.%Y")


def _roster_ids(roster: handover_api.Roster, key: str) -> tuple[Any, ...]:
    return roster.out if key == "out" else roster.into


def option_rows(options: list[handover_api.SignerOption]) -> list[dict[str, str]]:
    """Строки списка состава: «Имя · должность»."""
    return [
        {
            "id": str(option.user_id),
            "label": f"{option.name} · {option.job_title}" if option.job_title else option.name,
        }
        for option in options
    ]


def _signed_view(handover: handover_api.HandoverRead) -> bool:
    """Показан бланк той редакции, что под подпись: у черновика и исправления — нет."""
    return handover.signed_revision == handover.revision.number


def signer_rows(handover: handover_api.HandoverRead, zone: ZoneInfo) -> list[dict[str, Any]]:
    """Строка подписей над бланком: кто из состава подписал и когда, кого ждём."""
    roster = handover.revision.roster
    if roster is None or not _signed_view(handover):
        return []
    by_user = {signature.user_id: signature for signature in handover.signatures}
    names = {"out": handover.revision.signers_out, "in": handover.revision.signers_in}
    sides = []
    for _, key, title in _SIDES:
        people = []
        for index, user_id in enumerate(_roster_ids(roster, key)):
            if user_id is None:
                continue
            signature = by_user.get(user_id)
            if signature is None:
                state = "ждём подписи"
            elif signature.remark:
                state = f"✓ принял(а) с замечанием {_time(signature.signed_at, zone)}"
            else:
                state = f"✓ подписал(а) {_time(signature.signed_at, zone)}"
            people.append(
                {
                    "name": names[key][index],
                    "state": state,
                    "signed": signature is not None,
                    "remark": signature.remark if signature is not None else None,
                }
            )
        sides.append({"title": title, "people": people})
    return sides


def sign_marks(handover: handover_api.HandoverRead, zone: ZoneInfo) -> dict[str, str]:
    """Отметки строк подписи на бланке (§8): «✓ в программе {время}», а у закрытой смены
    неподписавшему — «не подписал(а) в программе»; строка для подписи рукой остаётся. До
    закрытия строка без отметки: лист печатают сразу после фиксации, подписи ещё впереди."""
    roster = handover.revision.roster
    if roster is None or not _signed_view(handover):
        return {}
    signed_at = {signature.user_id: signature.signed_at for signature in handover.signatures}
    closed = handover.status is handover_api.HandoverStatus.CLOSED
    marks = {}
    for _, key, _ in _SIDES:
        for number, user_id in enumerate(_roster_ids(roster, key), start=1):
            if user_id is None:
                continue
            moment = signed_at.get(user_id)
            if moment is not None:
                marks[f"{key}.{number}"] = f"✓ в программе {_time(moment, zone)}"
            elif closed:
                marks[f"{key}.{number}"] = NOT_SIGNED
    return marks


def remarks(handover: handover_api.HandoverRead) -> list[dict[str, str]]:
    """Замечания принимающих — на лист: принятая с замечанием смена на бумаге не должна
    выглядеть принятой без него."""
    if not _signed_view(handover):
        return []
    return [
        {"name": signature.name, "text": signature.remark}
        for signature in handover.signatures
        if signature.remark
    ]


def awaits_me(handover: handover_api.HandoverRead, staff: StaffContext) -> bool:
    """Вошедший в составе редакции под подпись и ещё не подписал."""
    roster = handover.revision.roster
    if roster is None or not _signed_view(handover) or roster.side_of(staff.user_id) is None:
        return False
    return all(signature.user_id != staff.user_id for signature in handover.signatures)


def closed_line(handover: handover_api.HandoverRead, zone: ZoneInfo) -> str | None:
    """«Смена передана {время}» — закрыта подписями в программе (§6)."""
    if handover.status is not handover_api.HandoverStatus.CLOSED or not handover.signatures:
        return None
    return f"Смена передана {_time(handover.closed_at, zone)}" if handover.closed_at else None


def awaiting_rows(items: list[handover_api.AwaitingSignature]) -> list[dict[str, Any]]:
    return [
        {
            "id": str(item.handover_id),
            "revision": item.revision,
            "title": f"{item.shift_label}, {item.shift_date:%d.%m.%Y}",
            "code": item.code,
            "query": f"date={item.shift_date.isoformat()}&shift={item.shift_key}",
            "accept": item.side is handover_api.SignatureSide.IN,
            "closed": item.status is handover_api.HandoverStatus.CLOSED,
        }
        for item in items
    ]


async def signatures_page(staff: StaffContext, common: dict[str, Any]) -> Response:
    """Вкладка «Подписи»: передачи, где ждут подписи вошедшего."""
    items = await handover_api.awaiting_signatures(staff)
    return await pages.hotel_page(
        staff,
        "handover.html",
        **common,
        awaiting=awaiting_rows(items),
        remark_limit=handover_api.MAX_REMARK_CHARS,
        memos_api=f"/staff/{staff.tenant_slug}/api/handover",
        confirm_messages={key: memos_texts.MESSAGES[key] for key in CONFIRM_KEYS},
        signature_href="#",
    )


def tab_of(request: Request, *, senior: bool, signatures: bool) -> str:
    tab = request.query_params.get("tab")
    if tab == "history" and senior:
        return "history"
    if tab == "tails":
        return "tails"
    if tab == "signatures" and signatures:
        return "signatures"
    return "cash"
