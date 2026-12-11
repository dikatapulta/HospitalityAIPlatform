"""«Выгрузка за период» на вкладке «Архив» (spec 0088 §3.1, #1396): тексты, форма отбора,
строки журнала и подписи файла.

Блок виден хранителю и суперадмину, только когда у отеля включён флаг
`memo_archive_selection_enabled` (допсоглашение № 1); право, даты и отбор проверяет модуль
`memos` по базе на каждом шаге. Названия служб — категории заявок отеля, видов — шаблоны
отеля из конфига; удалённые называются ключом и «Шаблон удалён», как в реестре архива.
"""

from __future__ import annotations

from datetime import date, tzinfo
from typing import Any, Final

from hospitality.modules.memos import api as memos_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import TenantConfig
from hospitality.shared.db import utc_now
from hospitality.staff_portal import memos_deposit
from hospitality.staff_portal import memos_texts as texts

TITLE: Final = "Выгрузка за период"
HINT: Final = (
    "Завершённые записки за выбранные даты — тот же файл, что у месяца: листы, подписи, "
    "доказательства, реестр. Официальное хранение — файлы месяцев ниже, выгрузка — рабочая "
    "копия под задачу."
)
START: Final = "С"
END: Final = "По"
SERVICE: Final = "Служба автора"
TEMPLATE: Final = "Вид записки"
STATUS: Final = "Статус"
ANY: Final = "Все"
ANY_STATUS: Final = "Все завершённые"
BUTTON: Final = "Скачать выгрузку"
DONE: Final = "Выгрузка скачана. Сумма файла (SHA-256):"
EXPORTS: Final = "Выгрузки"
BAD_PERIOD: Final = "Дата «с» позже даты «по»."
EXPORT_LINE: Final = "{selection}. Скачал(а) {name} — {method}. Записок: {count}."
CARD_LINE: Final = "В выгрузке архива отеля за {period}, скачал(а) {name} — {method}"
PUSH: Final = "Суперадмин скачал выгрузку записок за {period}"
REGISTER: Final = "Выгрузка служебных записок за {period}"
TAIL: Final = "Из выгрузки архива отеля за {period}."
FILTERS: Final = "Отбор: {parts}."
NO_FILTERS: Final = "Отбор: все завершённые записки за эти даты."
FILE_NAME: Final = "выгрузка-записок-{start}-{end}.zip"
# Ответы окна подтверждения (static/memo_confirm.js, `data-msg-*`): только на этой вкладке.
MESSAGES: Final = {
    "archive_empty": "За эти даты и с этим отбором завершённых записок нет.",
    "archive_too_large": "Выгрузка больше 200 МБ вложений — сузьте даты или отбор.",
    "archive_in_future": "Дата «по» — не позже сегодняшней.",
}


def _day(value: date) -> str:
    return f"{value:%d.%m.%Y}"


def period_text(selection: memos_api.ArchiveSelection) -> str:
    """«01.12.2026 — 10.12.2026»."""
    return f"{_day(selection.start)} — {_day(selection.end)}"


def file_name(selection: memos_api.ArchiveSelection) -> str:
    return FILE_NAME.format(start=selection.start.isoformat(), end=selection.end.isoformat())


def _template_names(config: TenantConfig) -> dict[str, str]:
    """Вид записки в отборе выгрузки: «Свободная форма», шаблоны отеля и «Возврат депозита»
    (spec 0095), если отель его настраивал."""
    names = memos_deposit.template_names(config, always=False)
    return {memos_api.FREE_FORM_TEMPLATE: texts.FREE_FORM, **names}


async def service_names() -> dict[str, str]:
    """Службы отеля — категории заявок: ключ → название."""
    return {category.key: category.name for category in await requests_api.list_categories()}


def _filter_parts(
    selection: memos_api.ArchiveSelection, services: dict[str, str], config: TenantConfig
) -> list[str]:
    parts = []
    if selection.service_key is not None:
        name = services.get(selection.service_key, selection.service_key)
        parts.append(f"служба автора «{name}»")
    if selection.template_key is not None:
        name = _template_names(config).get(selection.template_key, texts.ARCHIVE_TEMPLATE_GONE)
        parts.append(f"вид «{name}»")
    if selection.status is not None:
        parts.append(f"статус «{texts.STATUS[selection.status]}»")
    return parts


def selection_text(
    selection: memos_api.ArchiveSelection, services: dict[str, str], config: TenantConfig
) -> str:
    """Строка журнала: «01.12.2026 — 10.12.2026 · служба автора «Кухня» · статус «Отказ»»."""
    return " · ".join([period_text(selection), *_filter_parts(selection, services, config)])


def filters_text(
    selection: memos_api.ArchiveSelection, services: dict[str, str], config: TenantConfig
) -> str:
    """Строка реестра в файле: какой отбор дал этот набор записок."""
    parts = _filter_parts(selection, services, config)
    return FILTERS.format(parts=", ".join(parts)) if parts else NO_FILTERS


async def form_context(
    config: TenantConfig, zone: tzinfo, exports: list[dict[str, str]]
) -> dict[str, Any] | None:
    """Блок «Выгрузка за период» с прошлыми выгрузками; флаг отеля выключен — None."""
    if not config.memo_archive_selection_enabled:
        return None
    today = utc_now().astimezone(zone).date()
    services = await service_names()
    return {
        "title": TITLE,
        "hint": HINT,
        "labels": {
            "start": START,
            "end": END,
            "service": SERVICE,
            "template": TEMPLATE,
            "status": STATUS,
        },
        "any": ANY,
        "any_status": ANY_STATUS,
        "start": today.replace(day=1).isoformat(),
        "end": today.isoformat(),
        "services": sorted(services.items(), key=lambda item: item[1].lower()),
        "templates": list(_template_names(config).items()),
        "statuses": [
            (status.value, texts.STATUS[status]) for status in memos_api.COMPLETED_STATUSES
        ],
        "button": BUTTON,
        "done": DONE,
        "bad_period": BAD_PERIOD,
        "exports_title": EXPORTS,
        "exports": exports,
    }
