"""«Анкеты до заезда» у ресепшена (spec 0104 §5): блок страницы «Заселение» и карточка анкеты.

Здесь право, контекст шаблонов и тексты; ответы читает `prearrival_api`, страницу карточки
отдаёт `checkin_pages.py`, действия — `prearrival_forms_api.py`. Видит только служба ресепшена
любого уровня: менеджеру без неё блока нет, а карточка и действия отвечают 404. На страницу
данные документа не попадают: их приносит «Показать данные» и рисует `prearrival_form.js`.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, tzinfo
from itertools import groupby
from typing import Any, Final

from hospitality.modules.prearrival import api as prearrival_api
from hospitality.platform.config_values import LocalizedText
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.humanize import month_day_ru, plural
from hospitality.staff_portal.memos_texts import MESSAGES

Time = prearrival_api.ArrivalTime
Field = prearrival_api.PrearrivalField

EMPTY: Final = "Отправленных анкет на сегодня и завтра нет."
UNREADABLE: Final = "ответы сейчас не открываются"
UNREADABLE_CARD: Final = (
    "Ответы сейчас не открываются. Спросите гостя у стойки и сообщите в поддержку кабинета."
)
CLOSED: Final = "Ответов этой анкеты уже нет: её внесли, удалили или вышел её срок."
ARRIVES: Final = {
    Time.BEFORE_14: "приедет до 14:00",
    Time.FROM_14_TO_18: "приедет 14:00–18:00",
    Time.FROM_18_TO_22: "приедет 18:00–22:00",
    Time.AFTER_22: "приедет после 22:00",
    Time.UNKNOWN: "время приезда пока не знает",
}
FIELD_LABELS: Final = {
    Field.LAST_NAME: "Фамилия",
    Field.FIRST_NAME: "Имя",
    Field.CITIZENSHIP: "Гражданство",
    Field.BIRTH_DATE: "Дата рождения",
    Field.DOCUMENT_KIND: "Документ",
    Field.DOCUMENT_NUMBER: "Номер документа",
}
DOCUMENT_KINDS: Final = {
    prearrival_api.DocumentKind.PASSPORT: "Паспорт",
    prearrival_api.DocumentKind.ID_CARD: "Удостоверение личности",
}

# Ответы окна подтверждения (`_memo_confirm.html`): канон окна и два своих отказа.
_CONFIRM_KEYS: Final = (
    "confirm_title",
    "confirm_device",
    "confirm_password",
    "confirm_failed",
    "expired",
    "password",
    "too_many_attempts",
    "failed",
)
_FORM_CLOSED: Final = f"{CLOSED} Вернитесь к списку."
_FORM_CHANGED: Final = (
    "Гость отправил анкету заново, пока вы её смотрели. Обновите страницу и сверьте новые данные."
)
MESSAGES_FOR_JS: Final = {
    "form_closed": _FORM_CLOSED,
    "form_changed": _FORM_CHANGED,
    "unreadable": UNREADABLE_CARD,
    "session": "Сессия истекла — войдите заново.",
    "copied": "Скопировано",
    "copy_failed": "Не скопировалось — выделите текст и скопируйте сами.",
    "discard_confirm": (
        "Удалить данные анкеты? Вернуть их нельзя — данные гостя наберёте с документа."
    ),
    "failed": MESSAGES["failed"],
}


def can_open(staff: StaffContext) -> bool:
    """Служба ресепшена любого уровня; менеджеру без неё ответы гостя не нужны (§6)."""
    return staff.is_reception


async def panel_context(staff: StaffContext, today: date) -> dict[str, Any]:
    """Блок «Анкеты до заезда — N»: дни «Сегодня» и «Завтра», строки по времени приезда."""
    forms = await prearrival_api.list_submitted_forms()
    return {
        "count": len(forms),
        "empty": EMPTY,
        "days": [
            {
                "title": f"{'Сегодня' if day <= today else 'Завтра'}, {month_day_ru(day)}",
                "rows": [_row(staff, form) for form in rows],
            }
            for day, rows in groupby(forms, key=lambda form: form.arrival_date)
        ],
    }


def card_context(
    staff: StaffContext, form: prearrival_api.SubmittedForm, zone: tzinfo
) -> dict[str, Any]:
    """Карточка анкеты; `document_fields` — подписи полей, значения ставит JS после показа."""
    api = f"/staff/{staff.tenant_slug}/api/checkin/forms"
    return {
        "display_name": staff.display_name,
        "tenant_name": staff.tenant_name,
        "tenant_slug": staff.tenant_slug,
        "form": {
            "invite_id": str(form.invite_id),
            "booking_ref": form.booking_ref,
            "arrival": month_day_ru(form.arrival_date),
            "arrives": _sentence(ARRIVES[form.arrival_time]) if form.arrival_time else None,
            "requests": _requests(form.requests),
            "sent": form.submitted_at.astimezone(zone).strftime("%d.%m.%Y %H:%M"),
            "repeated": repeated_label(form.submissions),
            "unreadable": UNREADABLE_CARD if form.arrival_time is None else None,
            "has_document": form.has_document,
            "review_sha256": form.review_sha256,
            "reviewed": form.reviewed_at is not None,
        },
        "document_fields": [
            {"name": name.value, "label": FIELD_LABELS[name]}
            for name in prearrival_api.DOCUMENT_FIELDS
        ],
        "forms_endpoint": api,
        "form_messages": MESSAGES_FOR_JS,
        # Окно подтверждения «Сверено и внесено» — `_memo_confirm.html` (канон окна).
        "memos_api": api,
        "confirm_messages": {
            **{key: MESSAGES[key] for key in _CONFIRM_KEYS},
            "form_closed": _FORM_CLOSED,
            "form_changed": _FORM_CHANGED,
        },
        "signature_href": "#",
    }


def document_values(document: prearrival_api.GuestDocument) -> dict[str, str]:
    """Поля документа для экрана и «Скопировать»: дата — как в Opera, страна — кодом."""
    values = {
        Field.LAST_NAME: document.last_name,
        Field.FIRST_NAME: document.first_name,
        Field.CITIZENSHIP: document.citizenship,
        Field.BIRTH_DATE: document.birth_date.strftime("%d.%m.%Y"),
        Field.DOCUMENT_KIND: DOCUMENT_KINDS[document.document_kind],
        Field.DOCUMENT_NUMBER: document.document_number,
    }
    return {name.value: values[name] for name in prearrival_api.DOCUMENT_FIELDS}


def repeated_label(submissions: int) -> str | None:
    """«отправлена дважды»: ответы могли измениться с прошлого взгляда на строку."""
    if submissions < 2:
        return None
    if submissions == 2:
        return "отправлена дважды"
    return f"отправлена {submissions} {plural(submissions, 'раз', 'раза', 'раз')}"


def _row(staff: StaffContext, form: prearrival_api.SubmittedForm) -> dict[str, Any]:
    arrives = UNREADABLE if form.arrival_time is None else ARRIVES[form.arrival_time]
    return {
        "href": f"/staff/{staff.tenant_slug}/checkin/forms/{form.invite_id}",
        "booking_ref": form.booking_ref,
        "text": " · ".join([arrives, *_requests(form.requests)]),
        "repeated": repeated_label(form.submissions),
        "has_document": form.has_document,
        "reviewed": form.reviewed_at is not None,
    }


def _requests(requests: Sequence[LocalizedText]) -> list[str]:
    return [text.text_for("ru") for text in requests]


def _sentence(text: str) -> str:
    return text[:1].upper() + text[1:]
