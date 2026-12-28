"""«Шаблоны записок», карточка «Порядки подписи» — менеджер (spec 0117 §3, #1883, PR 2б).

Настройка — данные отеля (`TenantConfig.memo_routes`, `memo_execution_chains`, NG-7): шаги подписи
денежной записки после этапов и шаги бухгалтерии по способу оплаты. Карточка есть при флаге
`memo_routes_enabled`; включают его руками по слову основателя (`pilot-copy.md`). Что вправе
сохранить менеджер — модуль (`route_settings.save_payment_route`), запись — `memos_execution_api`.

Себя менеджер не ставит: в списке людей шага его нет, пока его не поставил другой. Кто ушёл из
отеля, в списке тоже нет — сохранение снимет его с шага.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from typing import Any

from hospitality.modules.memos import api as memos_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.memo_routes_config import (
    MAX_CHAIN_STEPS,
    MAX_ROUTE_PEOPLE,
    MAX_ROUTE_STEP_PEOPLE,
    MAX_ROUTE_STEPS,
    MAX_ROUTE_TITLE_CHARS,
    MemoRouteKind,
    PaymentMethod,
)
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal import memos_execution_texts as etexts
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.memos_people import Person, directory, picker_row


def _row(  # noqa: PLR0913 — шаг настройки и из кого на него выбирать
    me: uuid.UUID,
    people: dict[uuid.UUID, Person],
    *,
    key: str = "",
    title: str = "",
    chosen: Collection[uuid.UUID] = (),
    document: str = "",
) -> dict[str, Any]:
    active = sorted(
        ((user_id, person) for user_id, person in people.items() if person.active),
        key=lambda item: item[1].name.casefold(),
    )
    return {
        "key": key,
        "title": title,
        "document": document,
        "people": [
            {**picker_row(people, user_id, person), "checked": user_id in chosen}
            for user_id, person in active
            if user_id != me or user_id in chosen
        ],
    }


async def settings_context(staff: StaffContext, config: TenantConfig) -> dict[str, Any] | None:
    """Карточка на «Шаблонах записок»; флаг у отеля снят — None, карточки нет. Порядка ещё нет —
    заготовка: главный бухгалтер, касса с авансовым отчётом, безналичные платежи."""
    if not config.memo_routes_enabled:
        return None
    me, people = staff.user_id, await directory(staff)
    route = next((r for r in config.memo_routes if r.kind is MemoRouteKind.PAYMENT), None)
    signing = (
        [_row(me, people, title=step.title, chosen=step.people_ids) for step in route.steps]
        if route is not None
        else [_row(me, people, title=title) for title in etexts.DEFAULT_SIGNING]
    )
    chains = []
    for method in PaymentMethod:
        steps = config.memo_execution_chains.of(method)
        rows = [
            _row(
                me,
                people,
                key=step.key,
                title=step.title,
                chosen=step.people_ids,
                document=step.document.value if step.document is not None else "",
            )
            for step in steps
        ] or [
            _row(me, people, title=title, document=document)
            for title, document in etexts.DEFAULT_CHAINS[method.value]
        ]
        heading = etexts.SETTINGS_AFTER.format(method=etexts.PAY_METHODS[method.value])
        chains.append({"key": method.value, "title": heading, "rows": rows})
    return {
        "api": f"/staff/{staff.tenant_slug}/api/memos/templates/routes",
        "signing": signing,
        "chains": chains,
        "blank": _row(me, people),
        "documents": list(etexts.SETTINGS_DOCUMENTS.items()),
        "warning": (
            etexts.SETTINGS_NO_FILES
            if not config.memo_attachments_enabled
            else None
            if memos_api.payment_route(config) is not None
            else etexts.SETTINGS_NOT_READY
        ),
        # Заданный порядок предупреждение снимает сам; выключенные вложения — нет.
        "warning_until_saved": config.memo_attachments_enabled,
        "limits": {
            "steps": MAX_ROUTE_STEPS,
            "chain": MAX_CHAIN_STEPS,
            "step_people": MAX_ROUTE_STEP_PEOPLE,
            "people": MAX_ROUTE_PEOPLE,
            "title": MAX_ROUTE_TITLE_CHARS,
        },
        "texts": {
            "heading": etexts.SETTINGS_TITLE,
            "kind": etexts.SETTINGS_KIND,
            "intro": etexts.SETTINGS_INTRO,
            "signing": etexts.SETTINGS_SIGNING,
            "after_hint": etexts.SETTINGS_AFTER_HINT,
            "self": etexts.SETTINGS_SELF,
            "step": etexts.SETTINGS_STEP,
            "people": etexts.SETTINGS_PEOPLE,
            "document": etexts.SETTINGS_DOCUMENT,
            "add": etexts.SETTINGS_ADD,
            "up": etexts.SETTINGS_UP,
            "delete": etexts.SETTINGS_DELETE,
            "password": etexts.SETTINGS_CONFIRM_LABEL,
            "password_hint": etexts.SETTINGS_CONFIRM_HINT,
            "save": etexts.SETTINGS_SAVE,
        },
        "messages": {
            **etexts.SETTINGS_MESSAGES,
            "many": etexts.SETTINGS_MESSAGES["many"].format(count=MAX_ROUTE_PEOPLE),
        },
        "picker": {**texts.RECIPIENT_TEXTS, **etexts.SETTINGS_PICKER},
    }
