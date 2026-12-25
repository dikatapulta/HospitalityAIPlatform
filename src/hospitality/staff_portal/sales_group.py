"""Раздел «Группа» в карточке запроса «Продаж» (spec 0098 §6, #1515): сроки, список гостей
с версиями и отметками PMS по строкам, «Файл для Opera» (`sales_rooming_file.py`),
«ночь × категория», «Блок в Opera» (`sales_pms_view.py`), «Лист заезда группы».

Только у запроса вида «Группа»; у остальных раздела нет (`group_context` → None). Кнопки —
тому, кто ведёт запрос (`read.editable` и запрос открыт); последнее слово — у модуля (006,
002, 007, 008, 004). Действия — `sales_group_api.py`, надписи — запись founder-review PR
этой задачи. В логах кабинета имён гостей нет: их пишет только таблица модуля.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date
from typing import Any, Final

from hospitality.modules.sales import api as sales_api
from hospitality.platform.config import TenantConfig
from hospitality.shared.humanize import plural
from hospitality.staff_portal import memos_selection, sales_pms_view, sales_rooming_file
from hospitality.staff_portal.sales_views import day, moment

Remark = sales_api.RoomingRemarkCode
Pms = sales_api.PmsRowStatus

TEMPLATE_FILE: Final = "sales-rooming-template.xlsx"
UPLOAD_HINT: Final = (
    "Файл по шаблону отеля. Паспорта и даты рождения программа не читает и не хранит."
)
NO_ROOMING: Final = "Списка гостей пока нет."
SAME_ROOMING: Final = "Этот список уже загружен — версия {v}."
REMARKS: Final = {
    Remark.EMPTY_LAST_NAME: "Пустая фамилия в строке {line}",
    Remark.BAD_DATE: "Дата не прочитана в строке {line} — взяты даты группы",
    Remark.DATES_OUTSIDE: "Даты вне дат группы — строка {line}",
    Remark.DUPLICATE: "Повтор гостя — строка {line}",
    Remark.TOO_MANY_ROOMS: "Номеров больше, чем в расчёте",
}
PMS_LABELS: Final = {
    Pms.ACCEPTED: "В PMS",
    Pms.REJECTED: "PMS не приняла",
    Pms.MANUAL: "Поправить в PMS руками",
}
PMS_NONE: Final = "Не отмечено"
CHANGE_KINDS: Final = {
    "added": "Добавлен",
    "removed": "Убран",
    "replaced": "Заменён",
    "changed": "Сменил даты или тип",
}
SHEET_TITLE: Final = "Лист заезда группы"
NO_SERVICES: Final = "Службы-получатели листа не настроены — обратитесь к руководителю отдела."
SHEET_NEEDS: Final = "Чтобы отправить лист, укажите даты группы и число гостей."
ACKED: Final = "Принято: {service}, {when}"
NOT_ACKED: Final = "{service}: не принято"
HOTEL_FREE: Final = "Свободно в отеле по PMS: не меньше {n} {rooms} в каждую ночь (на {when})."
HOTEL_UNKNOWN: Final = "Свободных номеров в отеле по PMS здесь нет — проверьте в Opera."
_FINAL: Final = frozenset(
    {
        sales_api.InquiryStatus.CLOSED,
        sales_api.InquiryStatus.LOST,
        sales_api.InquiryStatus.TRANSFERRED,
    }
)


def _short(value: date | None) -> str:
    return value.strftime("%d.%m") if value is not None else "—"


def _person(row: sales_api.RoomingRowRead) -> str:
    return f"{row.last_name} {row.first_name or ''}".strip()


def _stay(row: sales_api.RoomingRowRead) -> str:
    kind = f"{row.room_type}, " if row.room_type else ""
    return f"{kind}{_short(row.check_in)}–{_short(row.check_out)}"


def _deadlines(group: sales_api.GroupRead) -> list[dict[str, Any]]:
    return [
        {
            "key": item.key.value,
            "label": sales_api.DEADLINE_LABELS[item.key],
            "text": day(item.due) if item.due else "не задан",
            "value": item.due.isoformat() if item.due else "",
            "manual": item.manual,
        }
        for item in group.deadlines
    ]


def _remark(remark: sales_api.RoomingRemark) -> str:
    return REMARKS[remark.code].format(line=remark.line or "")


def _row(row: sales_api.RoomingRowRead) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "line": row.line,
        "person": _person(row),
        "room_type": row.room_type or "",
        "dates": f"{_short(row.check_in)}–{_short(row.check_out)}",
        "roommate": row.roommate or "",
        "note": row.note or "",
        "pms": PMS_LABELS[row.pms_status] if row.pms_status else PMS_NONE,
        "pms_reason": row.pms_reason or "",
        "pms_bad": row.pms_status in {Pms.REJECTED, Pms.MANUAL},
    }


def _change(change: sales_api.RoomingChange) -> str:
    label = CHANGE_KINDS[change.kind]
    before, after = change.before, change.after
    if change.kind == "replaced" and before and after:
        return f"{label}: {_person(before)} → {_person(after)} ({_stay(after)})"
    if change.kind == "changed" and before and after:
        return f"{label}: {_person(after)} — {_stay(before)} → {_stay(after)}"
    row = after or before
    return f"{label}: {_person(row)} ({_stay(row)})" if row else label


def _diff(diff: sales_api.RoomingDiff | None) -> dict[str, Any] | None:
    if diff is None or diff.against is None:
        return None
    return {
        "summary": (
            f"Что изменилось против версии {diff.against}: добавлены {diff.added}, убраны "
            f"{diff.removed}, заменены {diff.replaced}, сменили даты {diff.changed}"
        ),
        "lines": [_change(item) for item in diff.items],
    }


def _rooming(
    group: sales_api.GroupRead, config: TenantConfig, names: dict[uuid.UUID, str]
) -> dict[str, Any] | None:
    latest = group.rooming
    if latest is None:
        return None
    guests = plural(latest.rows_count, "гость", "гостя", "гостей")
    who = names.get(latest.created_by_user_id, "сотрудник")
    return {
        "title": (
            f"Версия {latest.version} от {moment(latest.created_at, config)}: "
            f"{latest.rows_count} {guests}"
        ),
        "who": who,
        "rooms": latest.rooms_count,
        "remarks": [_remark(item) for item in latest.remarks],
        "rows": [_row(row) for row in latest.rows],
        "versions": group.rooming_versions,
    }


def _services(keys: Sequence[str], services: dict[str, str]) -> list[str]:
    return [services.get(key, key) for key in keys]


def _rooms_text(rooms: Sequence[sales_api.SheetRooms]) -> str:
    return " · ".join(f"{item.room_type}: {item.rooms}" for item in rooms) or "не названы"


def sheet_lines(
    sheet: sales_api.SheetRead | sales_api.SheetDraft, names: dict[uuid.UUID, str]
) -> list[tuple[str, str]]:
    """Поля листа парами «надпись — значение»; общий вид для карточки и «Листов для служб»."""
    arrival = sheet.arrival_date
    departure = sheet.departure_date
    lines = [
        ("Заезд", day(arrival) if arrival else "не назван"),
        ("Выезд", day(departure) if departure else "не назван"),
        ("Гостей", str(sheet.guests) if sheet.guests else "не названо"),
        ("Номера", _rooms_text(sheet.rooms)),
        ("Менеджер группы", names.get(sheet.manager_user_id, "не назначен"))
        if sheet.manager_user_id
        else ("Менеджер группы", "не назначен"),
    ]
    if isinstance(sheet, sales_api.SheetRead):
        lines.insert(1, ("Время заезда", sheet.arrival_time or "не названо"))
        for label, value in (
            ("Ранний заезд", sheet.early_check_in),
            ("Поздний выезд", sheet.late_check_out),
            ("Питание", sheet.meals),
            ("Пожелания", sheet.wishes),
        ):
            if value:
                lines.append((label, value))
    return lines


def acks(
    sheet: sales_api.SheetRead, config: TenantConfig, services: dict[str, str]
) -> list[dict[str, Any]]:
    """«Принято: {служба}, {когда}» или «{служба}: не принято» — по службам-получателям."""
    done = {ack.service_key: ack for ack in sheet.acks}
    result = []
    for key in sheet.services:
        name = services.get(key, key)
        ack = done.get(key)
        text = (
            ACKED.format(service=name, when=moment(ack.acked_at, config))
            if ack
            else NOT_ACKED.format(service=name)
        )
        result.append({"text": text, "done": ack is not None})
    return result


def _sheet(
    group: sales_api.GroupRead,
    config: TenantConfig,
    names: dict[uuid.UUID, str],
    services: dict[str, str],
) -> dict[str, Any]:
    draft = group.sheet
    last = draft.last
    form = {
        "arrival_time": (last.arrival_time if last else None) or "",
        "early_check_in": (last.early_check_in if last else None) or "",
        "late_check_out": (last.late_check_out if last else None) or "",
        "meals": (last.meals if last else None) or "",
        "wishes": (last.wishes if last else None) or "",
    }
    ready = bool(draft.arrival_date and draft.departure_date and draft.guests)
    return {
        "title": SHEET_TITLE,
        "draft": sheet_lines(draft, names),
        "rooming": f"версия {draft.rooming_version}" if draft.rooming_version else "не загружен",
        "services": " · ".join(_services(draft.services, services)),
        "no_services": NO_SERVICES if not draft.services else None,
        "needs": None if ready else SHEET_NEEDS,
        "form": form,
        "last": {
            "title": f"Версия {last.version} отправлена {moment(last.sent_at, config)}",
            "lines": sheet_lines(last, names),
            "changes": last.changes,
            "acks": acks(last, config, services),
        }
        if last
        else None,
    }


def _nights(table: sales_api.NightTable, config: TenantConfig) -> dict[str, Any] | None:
    if not table.rows:
        return None
    free = None
    if table.hotel_free_min is not None and table.hotel_taken_at is not None:
        rooms = plural(table.hotel_free_min, "номера", "номеров", "номеров")
        free = HOTEL_FREE.format(
            n=table.hotel_free_min, rooms=rooms, when=moment(table.hotel_taken_at, config)
        )
    # Отчёт по категориям есть — «свободных номеров здесь нет» под таблицей уже неправда.
    by_type = sales_pms_view.night_notes(table, config)
    notes = [*by_type, *([free] if free else [] if by_type else [HOTEL_UNKNOWN])]
    return {
        "categories": table.categories,
        "rows": [
            {
                "night": _short(row.night),
                "cells": [
                    sales_pms_view.night_cell(cell, by_type=table.by_type is not None)
                    for cell in row.cells
                ],
                "needed": row.needed,
            }
            for row in table.rows
        ],
        "notes": notes,
    }


async def group_context(
    read: sales_api.InquiryRead,
    actor: sales_api.SalesActor,
    config: TenantConfig,
    names: dict[uuid.UUID, str],
    *,
    base: str,
) -> dict[str, Any] | None:
    """Раздел «Группа» карточки; не группа — None."""
    if read.kind is not sales_api.InquiryKind.GROUP:
        return None
    services = await memos_selection.service_names()
    group = await sales_api.get_group(actor, read.id)
    table = await sales_api.night_table(actor, read.id)
    block = await sales_api.block_check(actor, read.id)
    can_work = read.editable and read.status not in _FINAL
    return {
        "can_work": can_work,
        "deadlines": _deadlines(group),
        "rooming": _rooming(group, config, names),
        "diff": _diff(group.diff),
        "file": await sales_rooming_file.file_context(actor, read.id, base=base)
        if can_work and group.rooming is not None
        else None,
        "nights": _nights(table, config),
        "block": sales_pms_view.block_section(block, config),
        "sheet": _sheet(group, config, names, services),
        "texts": {
            "upload_hint": UPLOAD_HINT,
            "no_rooming": NO_ROOMING,
            "template": TEMPLATE_FILE,
        },
        "pms_statuses": [{"value": key.value, "label": label} for key, label in PMS_LABELS.items()],
    }
