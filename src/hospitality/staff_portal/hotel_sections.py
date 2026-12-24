"""Экран «Разделы отеля» (spec 0087 §6, #1215): какие разделы кабинета показывает отель.

Только суперадмин; страница — `management_pages.py`, сохранение — `hotel_sections_api.py`.
Галочка показывает то, что открыто на деле (`open_sections`), а не записанное: раздел, который
открыла включённая функция, стоит отмеченным и с причиной. Правила — в одном месте,
`platform/cabinet_sections.py`; список и названия — `section_list.py`, общие с меню.
"""

from __future__ import annotations

from typing import Any, Final

from hospitality.platform import cabinet_sections
from hospitality.platform.cabinet_sections import ALWAYS_OPEN, CabinetSection
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal import section_list, shell
from hospitality.staff_portal.section_list import SectionEntry

# Надписи — docs/founder-review/2026-12-01-pr1219-hotel-section-set.md и …-pr1228-….md.
PAGE_SUB: Final = (
    "Что видят сотрудники в меню. Скрытый раздел не удаляется: данные остаются, вернёте "
    "галочку — всё на месте."
)
SHOW_ALL_TEXT: Final = "Показывать все разделы"
ALWAYS_TEXT: Final = "Нужен всегда"
OFF_TITLE: Final = "Выключены на сервере"
OFF_HINT: Final = "Галочка сама их не откроет: раздел появится, когда его включат и на сервере."
SAVED_TEXT: Final = "Сохранено. У сотрудников меню изменится, когда они откроют следующую страницу."
FAILED_TEXT: Final = "Не сохранилось. Попробуйте ещё раз."


def build_context(
    staff: StaffContext, config: TenantConfig | None, *, open_requests: int, saved: bool
) -> dict[str, Any]:
    """Контекст шаблона: группы меню, отдельно — разделы с выключенным выключателем."""
    open_keys = cabinet_sections.open_sections(config)
    on_keys = section_list.switched_on(config, staff.tenant_slug)
    hints, locked = _needs(config)
    if CabinetSection.REQUESTS not in locked and open_requests:
        hints[CabinetSection.REQUESTS] = (
            f"Открытых заявок: {shell.count_label(open_requests)}. Скроете раздел — кабинет "
            "перестанет о них напоминать."
        )
    work: list[dict[str, Any]] = []
    admin: list[dict[str, Any]] = []
    off: list[dict[str, Any]] = []
    for entry in section_list.SECTIONS:
        row = _row(entry, config, checked=entry.key in open_keys, locked=entry.key in locked)
        row["hint"] = hints.get(entry.key)
        target = off if entry.key not in on_keys else admin if entry.admin else work
        target.append(row)
    groups: list[dict[str, Any]] = [
        {"title": "Работа", "hint": None, "rows": work},
        {"title": "Управление", "hint": None, "rows": admin},
        {"title": OFF_TITLE, "hint": OFF_HINT, "rows": off},
    ]
    return {
        "tenant_name": staff.tenant_name,
        "title": section_list.SCREEN_TITLE,
        "page_sub": PAGE_SUB,
        "show_all": not cabinet_sections.has_set(config),
        "show_all_text": SHOW_ALL_TEXT,
        "groups": [group for group in groups if group["rows"]],
        "saved_text": SAVED_TEXT if saved else None,
        "failed_text": FAILED_TEXT,
        "endpoint": f"/staff/{staff.tenant_slug}/api/sections",
    }


def _row(
    entry: SectionEntry, config: TenantConfig | None, *, checked: bool, locked: bool
) -> dict[str, Any]:
    always = entry.key in ALWAYS_OPEN
    return {
        "key": entry.key.value,
        "title": entry.title,
        "icon": entry.icon,
        "demo": section_list.is_demo(entry, config),
        "external": entry.external,
        "checked": checked,
        # «Обзор» и «Сотрудники» набор не называет: они открыты и без него.
        "in_set": not always,
        "locked": always or locked,
    }


def _needs(
    config: TenantConfig | None,
) -> tuple[dict[CabinetSection, str], frozenset[CabinetSection]]:
    """Пояснения «Нужен …» и разделы, чью галочку не снять никаким набором.

    Доска выездов нужна, только пока открыт тот, кто в неё пишет: её галочку снимают вместе
    с ними, отказ решает сохранение (`cabinet_sections.with_sections`) от нового набора.
    """
    hints = {section: ALWAYS_TEXT for section in ALWAYS_OPEN}
    if config is None:
        return hints, frozenset()
    always = cabinet_sections.required_sections(config.model_copy(update={"cabinet_sections": ()}))
    with_all = cabinet_sections.required_sections(
        config.model_copy(update={"cabinet_sections": None})
    )
    for section, texts in with_all.items():
        reasons = f"туда приходят {', '.join(texts)}."
        hints[section] = (
            f"Нужен: {reasons}"
            if section in always
            else f"Нужен, пока показываются {_writer_titles()}: {reasons}"
        )
    return hints, frozenset(always)


def _writer_titles() -> str:
    """«Заселение» или «Номера» — названия разделов, которые пишут на доску выездов."""
    titles = [
        f"«{entry.title}»"
        for entry in section_list.SECTIONS
        if entry.key in cabinet_sections.TURNOVER_WRITERS
    ]
    return " или ".join(titles)
