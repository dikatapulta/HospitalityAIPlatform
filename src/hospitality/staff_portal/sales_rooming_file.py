"""«Файл для Opera» в разделе «Группа» карточки «Продаж» (spec 0100 §2, #1521): «Скачать для
Opera», что в файл не попало, памятка «Поправить в PMS руками».

Блок видит тот, кто ведёт открытый запрос; кнопка — когда модуль соберёт файл сейчас и у
сотрудника есть `export_pd` (в файле имена гостей), иначе строка, почему нет. Отметки памятки —
то же действие, что у строк списка (`…/rooming/pms`, `sales_group_api.py`): «Исправлено в PMS»
ставит «В PMS», «Убран из PMS» снимает отметки гостя, которого в списке уже нет. Скачивание —
канон `sales_accounting_pages.py`: вложением без кэша, отказ — 409 ERR-SALES-081.
Шаблон — `_sales_rooming_file.html`, надписи — запись founder-review PR этой задачи.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from fastapi import APIRouter, Request, Response

from hospitality.modules.sales import api as sales_api
from hospitality.shared.humanize import plural
from hospitality.staff_portal import pages, sales
from hospitality.staff_portal.sales_accounting_pages import attachment

router = APIRouter(tags=["staff-portal"])

TITLE: Final = "Файл для Opera"
INTRO: Final = (
    "Файл загружает менеджер: в Opera откройте блок группы, список гостей, импорт. Opera только "
    "добавляет гостей, поэтому в файле — те, кого в ней ещё нет. После загрузки отметьте в "
    "таблице выше каждую строку: «В PMS» или «PMS не приняла»."
)
BUTTON: Final = "Скачать для Opera"
COUNT: Final = "В файле {n} {guests} из {listed}, блок {block}."
_Problem = sales_api.RoomingFileProblem
PROBLEMS: Final[dict[sales_api.RoomingFileProblem, str]] = {
    _Problem.NO_LIST: "Файл собирается по списку гостей — его ещё не загрузили.",
    _Problem.NO_BLOCK: (
        "Чтобы скачать файл, впишите код блока Opera — шаг «Придержка в Opera» в «Шагах»."
    ),
    _Problem.BAD_BLOCK: (
        "Код в шаге «Придержка в Opera» не похож на код блока: в Opera он не длиннее 20 знаков. "
        "Поправьте шаг."
    ),
    _Problem.NOTHING_NEW: "Новых гостей для Opera нет.",
}
NO_EXPORT_PD: Final = (
    "В файле — имена гостей: скачивает тот, у кого есть право скачивать персональные данные "
    "(руководитель отдела)."
)
TRAINING: Final = "Учебный режим: Opera не подключена, настоящая Opera этот файл не примет."
SKIPPED: Final = "Строки списка {lines} в файл не попали: нет фамилии или дат проживания."
PLAIN_TYPES: Final = (
    "Тип номера в файле — только кодом Opera (например, DBL). Без кода: {types} — проставьте "
    "тип в Opera при загрузке."
)
FIXES_TITLE: Final = "Поправить в PMS руками"
FIXES_INTRO: Final = "Этих гостей Opera уже знает, файл их не исправит."
FIXED: Final = "Исправлено в PMS"
REMOVED: Final = "Убран из PMS"
REMOVED_CONFIRM: Final = "Гость уже убран из Opera? Строка исчезнет из памятки."


def _person(row: sales_api.RoomingRowRead) -> str:
    return f"{row.last_name} {row.first_name or ''}".strip()


def _stay(row: sales_api.RoomingRowRead) -> str:
    dates = "–".join(f"{day:%d.%m}" if day else "—" for day in (row.check_in, row.check_out))
    return f"{row.room_type}, {dates}" if row.room_type else dates


def _fix_text(fix: sales_api.PmsFix) -> str:
    before, after = fix.before, fix.after
    if after is None:
        return f"Убрать: {_person(before)} ({_stay(before)})"
    if fix.kind == "replaced":
        return f"Заменить: {_person(before)} ({_stay(before)}) → {_person(after)} ({_stay(after)})"
    if fix.kind == "changed":
        return f"Сменить даты или тип: {_person(after)} — {_stay(before)} → {_stay(after)}"
    if fix.kind == "share":
        return f"Поселить вместе после загрузки: {_person(after)} и {_person(before)} (уже в PMS)"
    return f"Поправить: {_person(after)} ({_stay(after)})"


def _fix(fix: sales_api.PmsFix) -> dict[str, Any]:
    button = None
    if fix.row_id is not None:
        gone = fix.after is None
        button = {
            "label": REMOVED if gone else FIXED,
            "confirm": REMOVED_CONFIRM if gone else None,
            "payload": {"row_ids": [str(fix.row_id)], "status": None if gone else "accepted"},
        }
    return {"text": _fix_text(fix), "button": button}


async def file_context(
    actor: sales_api.SalesActor, inquiry_id: uuid.UUID, *, base: str
) -> dict[str, Any]:
    """Блок «Файл для Opera»; `href` None — кнопки нет, `hint` говорит почему."""
    state = await sales_api.rooming_file_state(actor, inquiry_id)
    ready = state.problem is None and state.export_allowed
    hint = PROBLEMS[state.problem] if state.problem else None
    if hint is None and not state.export_allowed:
        hint = NO_EXPORT_PD
    notes = []
    if state.problem is None:
        guests = plural(state.guests, "гость", "гостя", "гостей")
        notes.append(
            COUNT.format(n=state.guests, guests=guests, listed=state.listed, block=state.block_code)
        )
    if state.skipped_lines:
        notes.append(SKIPPED.format(lines=", ".join(str(line) for line in state.skipped_lines)))
    if state.plain_types:
        types = ", ".join(f"«{name}»" for name in state.plain_types)
        notes.append(PLAIN_TYPES.format(types=types))
    if state.training:
        notes.append(TRAINING)
    return {
        "title": TITLE,
        "intro": INTRO,
        "button": BUTTON,
        "href": f"{base}/inquiries/{inquiry_id}/rooming-file" if ready else None,
        "hint": hint,
        "notes": notes,
        "fixes_title": FIXES_TITLE,
        "fixes_intro": FIXES_INTRO,
        "fixes": [_fix(item) for item in state.fixes],
    }


@router.get(
    "/{tenant_slug}/sales/inquiries/{inquiry_id}/rooming-file",
    summary="«Продажи»: «Скачать для Opera» — список гостей группы для импорта (spec 0100 §2)",
    include_in_schema=False,
)
async def sales_rooming_file(request: Request, tenant_slug: str, inquiry_id: uuid.UUID) -> Response:
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    await sales.require_view(result)
    actor = await sales.actor_of(result)
    return attachment(await sales_api.export_rooming_file(actor, inquiry_id))
