"""Реестр записок: вкладки «Ждут меня», «Мои», «Все» (spec 0077 §5, §9; #936, PR 4б-2) и тот
же список слева от открытой записки (#1683). Строка ведёт на карточку с вкладкой и условиями
поиска в адресе (`?tab=mine&q=…`): открыв записку, человек видит тот же список, а стрелка
на телефоне возвращает в него. Адрес без вкладки (уведомление, ссылка из записки) — «Ждут
меня», если записка там, иначе «Все».

Данные — только `modules/memos/api.py`, только свои строки вошедшего, без текста записи.
Сам список записку не открывает: открытие пишет строку «Просмотров», это делает человек.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import tzinfo
from typing import Any, Final
from urllib.parse import urlencode

from hospitality.modules.memos import api as memos_api
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import utc_now
from hospitality.staff_portal import memos_banquet_texts as btexts
from hospitality.staff_portal import (
    memos_banquets,
    memos_demands,
    memos_execution_card,
    memos_search,
    memos_waiting,
    queue,
)
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.checkin import format_local
from hospitality.staff_portal.memos import BOXES, base_path, card_href, tabs_context
from hospitality.staff_portal.memos_card import to_whom
from hospitality.staff_portal.memos_people import can_demand, directory, person_name

WAITING_TAB: Final = "waiting"
ALL_TAB: Final = "all"


async def list_context(
    staff: StaffContext,
    tab: str,
    zone: tzinfo,
    condition: memos_search.MemoFilter,
    current: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Вкладка реестра (`_memo_register.html`): свежие сверху, «Ждут меня» — старые сверху
    с плашкой «ждёт …» (§14.2, `memos_waiting`); без текста записи, с поиском и фильтрами по
    своим строкам (§5, `memos_search`). Требования объяснения вкладки (§5, §6) — строками рядом
    с записками; в «Ждут меня» требование ждёт с вручения. `current` — открытая записка."""
    box = BOXES[tab]
    waiting = box is memos_api.MemoBox.WAITING
    rows = await memos_api.list_memos(staff, box)
    demands = await memos_api.list_demands(staff, box)
    people = await directory(staff) if rows or demands else {}
    query = urlencode({"tab": tab, **memos_search.params(condition)})

    def name(user_id: uuid.UUID) -> str:
        return person_name(people, user_id)

    entries = [
        (
            (memo.waiting_since or memo.updated_at) if waiting else memo.updated_at,
            {
                "href": f"{card_href(staff, memo.id)}?{query}",
                "current": memo.id == current,
                "number": memo.number or texts.STATUS[memos_api.MemoStatus.DRAFT],
                "title": memo.title,
                "status": memos_execution_card.status_text(memo),
                "status_key": memos_execution_card.status_key(memo),
                "author": name(memo.author_id),
                "addressee": to_whom(memo, people),
                "day": format_local(memo.sent_at or memo.created_at, zone)[:10],
                "files": memo.attachments_count,
                "notices": [
                    line
                    for line in (
                        memos_banquets.rejected_line(memo),
                        memos_waiting.approval_notice(memo, people, staff.user_id),
                    )
                    if line
                ],
                "files_text": texts.LIST_FILES.format(count=memo.attachments_count),
            },
        )
        for memo in rows
        if memos_search.matches(memo, condition, name, zone)
    ]
    entries += memos_demands.list_rows(staff, demands, condition, name, zone)
    path = base_path(staff.tenant_slug)
    return {
        **await tabs_context(staff, tab),
        **memos_search.form_context(condition, f"{path}/{tab}"),
        "empty_text": texts.SEARCH_EMPTY if condition.active else texts.EMPTY[box],
        "found_text": (
            texts.SEARCH_FOUND.format(count=len(entries)) if condition.active and entries else None
        ),
        "new_href": f"{path}/new",
        "explanation_href": f"{path}/explanations/new",
        "explanation_button": texts.EXPLANATION_NEW,
        # «Новый банкет» — только тому, кто их ведёт (spec 0117 §6).
        "banquet_new_href": memos_banquets.new_href(staff, await queue.tenant_config(staff)),
        "banquet_button": btexts.NEW,
        "demand_new_href": f"{path}/demands/new" if can_demand(staff) else None,
        "demand_button": texts.DEMAND_NEW,
        "order_hint": texts.WAITING_ORDER if waiting and entries else None,
        "memos": memos_waiting.arrange(entries, waiting=waiting, now=utc_now()),
        "pick_title": texts.PICK_TITLE,
        "pick_hint": texts.PICK_HINT,
    }


async def beside_card(
    staff: StaffContext, memo_id: uuid.UUID, zone: tzinfo, params: Mapping[str, str]
) -> dict[str, Any]:
    """Список слева от карточки `memo_id` и адрес стрелки «← Служебные записки» телефона."""
    condition = memos_search.parse_filter(params)
    tab = params.get("tab", "")
    if tab not in BOXES:
        waiting = await memos_api.list_memos(staff, BOXES[WAITING_TAB])
        tab = WAITING_TAB if any(memo.id == memo_id for memo in waiting) else ALL_TAB
    context = await list_context(staff, tab, zone, condition, memo_id)
    query = urlencode(memos_search.params(condition))
    back = f"{base_path(staff.tenant_slug)}/{tab}"
    return {**context, "page_back_href": f"{back}?{query}" if query else back}
