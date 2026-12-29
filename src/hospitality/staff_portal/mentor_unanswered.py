"""«Наставник» → «Без ответа» (spec 0110 §3.3 п. 3; issue #1613): вопросы «Спросить», на
которые в кодексе не нашлось статьи, — по ним дописывают кодекс. Только менеджеру
(`mentor.page_role`); имён нет — только текст и дата по часам отеля.

Канон — страница «Помощника» (`staff_help.unanswered_context`, spec 0094 §6): окно — срок
хранения строк, предел — `UNANSWERED_LIMIT`; строки читает владелец таблицы — модуль `mentor`.
"""

from __future__ import annotations

from datetime import timedelta, tzinfo
from typing import Any, Final

from hospitality.modules.mentor import api as mentor_api
from hospitality.shared.config import get_settings
from hospitality.shared.db import utc_now
from hospitality.shared.humanize import plural
from hospitality.staff_portal.checkin import format_local

TAB_TITLE: Final = "Без ответа"
UNANSWERED_HINT: Final = (
    "Вопросы сотрудников, на которые в кодексе не нашлось статьи, за {days}. Имён нет — только "
    "текст и дата. По этим вопросам дописывают кодекс."
)
UNANSWERED_EMPTY: Final = "Вопросов без ответа нет."
UNANSWERED_EMPTY_SUB: Final = "Сюда попадёт вопрос «Спросить», на который в кодексе нет статьи."
# Больше строк вкладка не показывает: кодекс дописывают по частым вопросам, не по всем.
UNANSWERED_LIMIT: Final = 500


async def unanswered_context(zone: tzinfo) -> dict[str, Any]:
    """Вкладка «Без ответа» текущего отеля (внутри `tenant_context`, P-4); дата — по отелю."""
    days = get_settings().messages_retention_days
    rows = await mentor_api.list_unanswered(
        created_after=utc_now() - timedelta(days=days), limit=UNANSWERED_LIMIT
    )
    return {
        "tab_title": TAB_TITLE,
        "unanswered_hint": UNANSWERED_HINT.format(
            days=f"{days} {plural(days, 'день', 'дня', 'дней')}"
        ),
        "unanswered_empty": UNANSWERED_EMPTY,
        "unanswered_empty_sub": UNANSWERED_EMPTY_SUB,
        "unanswered_rows": [
            {"question": row.question, "created": format_local(row.created_at, zone)}
            for row in rows
        ],
    }
