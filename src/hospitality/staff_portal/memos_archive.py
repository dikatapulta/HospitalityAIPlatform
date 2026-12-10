"""«Архив» — вкладка хранителя архива записок и строка выгрузки участнику (spec 0088 §3, §5).

Хранитель видит закончившиеся месяцы, число записок, прошлые выгрузки и кнопку «Скачать
архив» — и ничего больше: карточек чужих записок, поиска и списка «весь отель» у него
нет. Файл собирает `memos_archive_file.py`, действия — `memos_archive_api.py`, право на
каждом шаге проверяет модуль по базе.

Способ подтверждения выгрузки назван теми же словами, что у строки листа подписей, со
сбросом пароля: задать пароль хранителя по ссылке мог другой человек (spec 0077 §4).
Суперадмин — хранитель по умолчанию (#1358): вкладка у него своим вступлением, а его
выгрузку строка называет «Суперадмин» — в списке сотрудников записок его нет. Выгрузка
за период с отбором (§3.1, #1396) — блок `memos_selection.py` над месяцами, при флаге отеля.
"""

from __future__ import annotations

import uuid
from datetime import tzinfo
from typing import Any

from hospitality.modules.memos import api as memos_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal import memos_selection
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.memos import (
    confirm_context,
    confirmation_line,
    confirmation_parts,
    tabs_context,
)
from hospitality.staff_portal.memos_people import Person, directory, person_name
from hospitality.staff_portal.team import SUPERADMIN_LABEL


def _method(export: memos_api.ArchiveExportRead, zone: tzinfo) -> str:
    """Способ подтверждения выгрузки с датой и оговоркой о сбросе пароля."""
    parts = confirmation_parts(
        export.method,
        export.proof_status,
        password_reset_at=export.password_reset_at,
        key_reset_revoked_at=export.key_reset_revoked_at,
        key_bound_after_reset_at=export.key_bound_after_reset_at,
        mismatch=texts.ARCHIVE_MISMATCH,
        zone=zone,
    )
    return confirmation_line(parts, export.exported_at, zone)


def _exporter(people: dict[uuid.UUID, Person], export: memos_api.ArchiveExportRead) -> str:
    return SUPERADMIN_LABEL if export.by_superadmin else person_name(people, export.user_id)


def card_line(
    export: memos_api.ArchiveExportRead, people: dict[uuid.UUID, Person], zone: tzinfo
) -> str:
    """Строка карточки участника: выгрузка не скрыта от тех, чья подпись в записке (§5)."""
    if export.selection is not None:
        return memos_selection.CARD_LINE.format(
            period=memos_selection.period_text(export.selection),
            name=_exporter(people, export),
            method=_method(export, zone),
        )
    return texts.ARCHIVE_LINE.format(
        month=texts.month_text(export.month),
        name=_exporter(people, export),
        method=_method(export, zone),
    )


async def _selection_lines(
    staff: StaffContext, config: TenantConfig, people: dict[uuid.UUID, Person]
) -> list[dict[str, str]]:
    """Прошлые выгрузки за период (§3.1) — новые сверху, с отбором."""
    exports = await memos_api.list_selection_exports(staff)
    services = await memos_selection.service_names() if exports else {}
    return [
        {
            "line": memos_selection.EXPORT_LINE.format(
                selection=memos_selection.selection_text(export.selection, services, config),
                name=_exporter(people, export),
                method=_method(export, config.tzinfo),
                count=export.memo_count,
            ),
            "sum": texts.ARCHIVE_SUM.format(sha256=export.sha256),
        }
        for export in exports
        if export.selection is not None
    ]


async def page_context(staff: StaffContext, config: TenantConfig) -> dict[str, Any]:
    """Контекст `memo_archive.html`; не хранителю — ERR-AUTH-003 модуля."""
    zone = config.tzinfo
    months = await memos_api.list_archive_months(staff)
    selection_on = config.memo_archive_selection_enabled
    people = await directory(staff) if months or selection_on else {}
    lines = await _selection_lines(staff, config, people) if selection_on else []
    confirm = confirm_context(staff)
    return {
        **await tabs_context(staff, "archive"),
        **confirm,
        "confirm_messages": {**confirm["confirm_messages"], **memos_selection.MESSAGES},
        "selection": await memos_selection.form_context(config, zone, lines),
        "intro": texts.ARCHIVE_INTRO_SUPERADMIN if staff.is_platform_admin else texts.ARCHIVE_INTRO,
        "contents": texts.ARCHIVE_CONTENTS,
        "seen": texts.ARCHIVE_SEEN,
        "empty": texts.ARCHIVE_EMPTY,
        "button": texts.ARCHIVE_BUTTON,
        "not_yet": texts.ARCHIVE_NOT_YET,
        "done": texts.ARCHIVE_DONE,
        "months": [
            {
                # «2026-11» — адрес действия и имя файла.
                "key": f"{month.month:%Y-%m}",
                "title": texts.month_text(month.month).capitalize(),
                "count": texts.ARCHIVE_COUNT.format(count=month.memo_count),
                "exports": [
                    {
                        "line": texts.ARCHIVE_EXPORT.format(
                            name=_exporter(people, export),
                            method=_method(export, zone),
                            count=export.memo_count,
                        ),
                        "sum": texts.ARCHIVE_SUM.format(sha256=export.sha256),
                    }
                    for export in reversed(month.exports)
                ],
            }
            for month in months
        ],
    }
