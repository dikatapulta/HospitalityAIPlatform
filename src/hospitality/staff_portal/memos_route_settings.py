"""«Шаблоны записок», «Порядки подписи» — менеджер (spec 0117 §3, #1883, #1894, #1897).

Настройка — данные отеля (`TenantConfig.memo_routes`, `memo_execution_chains`, `memo_banquets`,
NG-7). Карточек три, каждая со своей кнопкой: денежная записка (`memo_routes_enabled`) — шаги
подписи после этапов и шаги бухгалтерии по способу оплаты; при `memo_payout_routes_enabled` —
выплаты: порядок каждой службы (заголовок, заготовка, кто подаёт, шаги) и одна цепочка исполнения на
все — и банкеты: порядки трёх записок, кто их ведёт, кто утверждает стандарт. Флаги
включают руками по слову основателя (`pilot-copy.md`). Что вправе сохранить менеджер — модуль
(`route_settings.py`, `banquet_settings.py`), запись — `memos_execution_api` и `memos_banquet_api`.

Себя менеджер не ставит: в списке людей шага его нет, пока его не поставил другой; среди тех, кто
подаёт выплату, он есть. Кто ушёл из отеля, в списке тоже нет — сохранение снимет его с шага.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping
from typing import Any, Final

from hospitality.modules.memos import api as memos_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.memo_config import MAX_TEMPLATE_BODY_CHARS, MAX_TEMPLATE_TITLE_CHARS
from hospitality.platform.memo_routes_config import (
    BANQUET_KINDS,
    MAX_CHAIN_STEPS,
    MAX_MEMO_ROUTES,
    MAX_ROUTE_AUTHORS,
    MAX_ROUTE_PEOPLE,
    MAX_ROUTE_STEP_PEOPLE,
    MAX_ROUTE_STEPS,
    MAX_ROUTE_TITLE_CHARS,
    ExecutionStep,
    MemoRoute,
    MemoRouteKind,
    PaymentMethod,
)
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal import memos_banquet_texts as btexts
from hospitality.staff_portal import memos_execution_texts as etexts
from hospitality.staff_portal import memos_selection
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.memos_people import Person, directory, picker_row


def _choice(
    me: uuid.UUID, people: dict[uuid.UUID, Person], chosen: Collection[uuid.UUID], *, own: bool
) -> list[dict[str, Any]]:
    """Галочки сотрудников; `own` — и сам менеджер, иначе он — только если уже отмечен."""
    active = sorted(
        ((user_id, person) for user_id, person in people.items() if person.active),
        key=lambda item: item[1].name.casefold(),
    )
    return [
        {**picker_row(people, user_id, person), "checked": user_id in chosen}
        for user_id, person in active
        if own or user_id != me or user_id in chosen
    ]


def _row(  # noqa: PLR0913 — шаг настройки и из кого на него выбирать
    me: uuid.UUID,
    people: dict[uuid.UUID, Person],
    *,
    key: str = "",
    title: str = "",
    chosen: Collection[uuid.UUID] = (),
    document: str = "",
) -> dict[str, Any]:
    return {
        "key": key,
        "title": title,
        "document": document,
        "people": _choice(me, people, chosen, own=False),
    }


def _chain_rows(
    me: uuid.UUID,
    people: dict[uuid.UUID, Person],
    steps: Collection[ExecutionStep],
    default: Collection[tuple[str, str]],
) -> list[dict[str, Any]]:
    """Шаги цепочки исполнения; не настроена — заготовка без людей."""
    return [
        _row(
            me,
            people,
            key=step.key,
            title=step.title,
            chosen=step.people_ids,
            document=step.document.value if step.document is not None else "",
        )
        for step in steps
    ] or [_row(me, people, title=title, document=document) for title, document in default]


# Подписи и пределы, одинаковые у обеих карточек.
_COMMON_TEXTS: Final = {
    "heading": etexts.SETTINGS_TITLE,
    "self": etexts.SETTINGS_SELF,
    "step": etexts.SETTINGS_STEP,
    "people": etexts.SETTINGS_PEOPLE,
    "document": etexts.SETTINGS_DOCUMENT,
    "add": etexts.SETTINGS_ADD,
    "up": etexts.SETTINGS_UP,
    "delete": etexts.SETTINGS_DELETE,
    "password": etexts.SETTINGS_CONFIRM_LABEL,
}
_LIMITS: Final = {
    "steps": MAX_ROUTE_STEPS,
    "chain": MAX_CHAIN_STEPS,
    "step_people": MAX_ROUTE_STEP_PEOPLE,
    "people": MAX_ROUTE_PEOPLE,
    "title": MAX_ROUTE_TITLE_CHARS,
}


def _common(
    staff: StaffContext, people: dict[uuid.UUID, Person], messages: Mapping[str, str]
) -> dict[str, Any]:
    return {
        "blank": _row(staff.user_id, people),
        "documents": list(etexts.SETTINGS_DOCUMENTS.items()),
        "messages": {**messages, "many": messages["many"].format(count=MAX_ROUTE_PEOPLE)},
        "picker": {**texts.RECIPIENT_TEXTS, **etexts.SETTINGS_PICKER},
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
        rows = _chain_rows(me, people, steps, etexts.DEFAULT_CHAINS[method.value])
        heading = etexts.SETTINGS_AFTER.format(method=etexts.PAY_METHODS[method.value])
        chains.append({"key": method.value, "title": heading, "rows": rows})
    return {
        **_common(staff, people, etexts.SETTINGS_MESSAGES),
        "kind": "payment",
        "api": f"/staff/{staff.tenant_slug}/api/memos/templates/routes",
        "signing": signing,
        "chains": chains,
        "warning": (
            etexts.SETTINGS_NO_FILES
            if not config.memo_attachments_enabled
            else None
            if memos_api.payment_route(config) is not None
            else etexts.SETTINGS_NOT_READY
        ),
        # Заданный порядок предупреждение снимает сам; выключенные вложения — нет.
        "warning_until_saved": config.memo_attachments_enabled,
        "limits": _LIMITS,
        "texts": {
            **_COMMON_TEXTS,
            "kind": etexts.SETTINGS_KIND,
            "intro": etexts.SETTINGS_INTRO,
            "signing": etexts.SETTINGS_SIGNING,
            "after_hint": etexts.SETTINGS_AFTER_HINT,
            "password_hint": etexts.SETTINGS_CONFIRM_HINT,
            "save": etexts.SETTINGS_SAVE,
        },
    }


def _payout_row(
    me: uuid.UUID, people: dict[uuid.UUID, Person], route: MemoRoute | None
) -> dict[str, Any]:
    """Порядок одной службы; None — заготовка нового: шаги по образцу, людей нет."""
    if route is None:
        steps = [_row(me, people, title=title) for title in etexts.DEFAULT_PAYOUT_SIGNING]
        return {
            "key": "",
            "title": etexts.DEFAULT_PAYOUT_TITLE,
            "body": etexts.DEFAULT_PAYOUT_BODY,
            "authors": _choice(me, people, (), own=True),
            "steps": steps,
        }
    return {
        "key": route.key,
        "title": route.title,
        "body": route.body,
        "authors": _choice(me, people, route.author_ids, own=True),
        "steps": [_row(me, people, title=s.title, chosen=s.people_ids) for s in route.steps],
    }


async def payout_context(staff: StaffContext, config: TenantConfig) -> dict[str, Any] | None:
    """Карточка выплат там же; флаг у отеля снят — None. Порядков ещё нет — один из заготовки."""
    if not config.memo_payout_routes_enabled:
        return None
    me, people = staff.user_id, await directory(staff)
    saved = [r for r in config.memo_routes if r.kind is MemoRouteKind.PAYOUT]
    blank = _payout_row(me, people, None)
    payroll = config.memo_execution_chains.payroll
    return {
        **_common(staff, people, etexts.PAYOUTS_MESSAGES),
        "kind": "payout",
        "api": f"/staff/{staff.tenant_slug}/api/memos/templates/payouts",
        "routes": [_payout_row(me, people, route) for route in saved] or [blank],
        "blank_route": blank,
        "payroll": _chain_rows(me, people, payroll, etexts.DEFAULT_PAYROLL),
        "warning": None if saved and payroll else etexts.PAYOUTS_NOT_READY,
        "limits": {
            **_LIMITS,
            "routes": MAX_MEMO_ROUTES,
            "authors": MAX_ROUTE_AUTHORS,
            "route_title": MAX_TEMPLATE_TITLE_CHARS,
            "route_body": MAX_TEMPLATE_BODY_CHARS,
        },
        "texts": {
            **_COMMON_TEXTS,
            "kind": etexts.PAYOUTS_KIND,
            "intro": etexts.PAYOUTS_INTRO,
            "route_title": etexts.PAYOUTS_ROUTE_TITLE,
            "route_title_hint": etexts.PAYOUTS_ROUTE_TITLE_HINT,
            "route_body": etexts.PAYOUTS_ROUTE_BODY,
            "authors": etexts.PAYOUTS_AUTHORS,
            "signing": etexts.PAYOUTS_SIGNING,
            "add_route": etexts.PAYOUTS_ADD,
            "delete_route": etexts.PAYOUTS_DELETE,
            "after": etexts.PAYOUTS_AFTER,
            "after_hint": etexts.PAYOUTS_AFTER_HINT,
            "password_hint": etexts.PAYOUTS_CONFIRM_HINT,
            "save": etexts.PAYOUTS_SAVE,
        },
    }


def _banquet_item(
    me: uuid.UUID, people: dict[uuid.UUID, Person], kind: MemoRouteKind, route: MemoRoute | None
) -> dict[str, Any]:
    """Порядок одной из трёх записок; не задан — заготовка по образцу, людей нет."""
    title, body, signing = btexts.DEFAULT_ROUTES[kind]
    return {
        "kind": kind.value,
        "name": btexts.KIND_NAMES[kind],
        "title": title if route is None else route.title,
        "body": body if route is None else route.body,
        "steps": (
            [_row(me, people, title=name) for name in signing]
            if route is None
            else [_row(me, people, title=s.title, chosen=s.people_ids) for s in route.steps]
        ),
    }


async def banquet_context(staff: StaffContext, config: TenantConfig) -> dict[str, Any] | None:
    """Карточка банкетов там же (spec 0117 §6); флаг выплат у отеля снят — None. Цепочек исполнения
    здесь нет: они общие — чего-то из них не задано, карточка говорит, где."""
    if not config.memo_payout_routes_enabled:
        return None
    me, people = staff.user_id, await directory(staff)
    saved = {r.kind: r for r in config.memo_routes if r.kind in BANQUET_KINDS}
    settings, chains = config.memo_banquets, config.memo_execution_chains
    approver = settings.standard_approver_id
    chained = bool(chains.payroll and chains.cash and chains.invoice)
    return {
        **_common(staff, people, btexts.SETTINGS_MESSAGES),
        "kind": "banquet",
        "api": f"/staff/{staff.tenant_slug}/api/memos/templates/banquets",
        "routes": [_banquet_item(me, people, kind, saved.get(kind)) for kind in BANQUET_KINDS],
        "authors": _choice(me, people, settings.author_ids, own=True),
        "approvers": _choice(me, people, () if approver is None else (approver,), own=False),
        "calendar_shows_pending": settings.calendar_shows_pending,
        "calendar_services": [
            {"key": key, "label": label, "checked": key in settings.calendar_service_keys}
            for key, label in sorted(
                (await memos_selection.service_names()).items(), key=lambda item: item[1].casefold()
            )
        ],
        "warning": (
            btexts.SETTINGS_NO_CHAINS
            if not chained
            else btexts.SETTINGS_NOT_READY
            if len(saved) < len(BANQUET_KINDS)
            else None
        ),
        # Сохранение порядков снимает только своё предупреждение: цепочки — в других карточках.
        "warning_until_saved": chained,
        "limits": {
            **_LIMITS,
            "authors": MAX_ROUTE_AUTHORS,
            "route_title": MAX_TEMPLATE_TITLE_CHARS,
            "route_body": MAX_TEMPLATE_BODY_CHARS,
        },
        "texts": {
            **_COMMON_TEXTS,
            "kind": btexts.SETTINGS_KIND,
            "intro": btexts.SETTINGS_INTRO,
            "after_hint": btexts.SETTINGS_AFTER_HINT,
            "authors": btexts.SETTINGS_AUTHORS,
            "authors_hint": btexts.SETTINGS_AUTHORS_HINT,
            "approver": btexts.SETTINGS_APPROVER,
            "approver_hint": btexts.SETTINGS_APPROVER_HINT,
            "approver_none": btexts.SETTINGS_APPROVER_NONE,
            "calendar": btexts.SETTINGS_CALENDAR,
            "calendar_hint": btexts.SETTINGS_CALENDAR_HINT,
            "calendar_services": btexts.SETTINGS_CALENDAR_SERVICES,
            "calendar_services_hint": btexts.SETTINGS_CALENDAR_SERVICES_HINT,
            "route_title": etexts.PAYOUTS_ROUTE_TITLE,
            "route_title_hint": etexts.PAYOUTS_ROUTE_TITLE_HINT,
            "route_body": etexts.PAYOUTS_ROUTE_BODY,
            "signing": etexts.PAYOUTS_SIGNING,
            "password_hint": btexts.SETTINGS_CONFIRM_HINT,
            "save": etexts.PAYOUTS_SAVE,
        },
    }
