"""«Было → стало» порядков записок в «Журнале изменений» (spec 0117 §3, #1917).

Строка — на каждого, чьё место изменилось, и на каждую часть порядков отдельно: порядок одного вида,
цепочка исполнения, кто ведёт банкеты. Место — номер, название и документ шага, поэтому новое
название, порядок шагов и документ видны строками людей, которые на шаге стоят. Имён в тексте нет:
чья строка — `subject_user_id`, имя подставляет страница, а обезличивание учётки чистит строку по
нему же (spec 0105). Смена без людей — заготовка текста, график банкетов — строка без сотрудника.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.platform.memo_routes_config import (
    ExecutionDocument,
    ExecutionStep,
    MemoRoute,
    MemoRouteKind,
)
from hospitality.platform.models import MAX_DISPLAY_NAME_CHARS, StaffAction, User
from hospitality.platform.staff_actions import StaffActionRecord, record_staff_action

if TYPE_CHECKING:
    from hospitality.platform.config import TenantConfig
    from hospitality.platform.staff_auth import StaffContext

NOWHERE: Final = "нет"
_DOCUMENTS: Final = {
    ExecutionDocument.CASH_ORDER: "расходный кассовый ордер",
    ExecutionDocument.PAYMENT_ORDER: "платёжное поручение",
}


@dataclass(frozen=True)
class _Section:
    """Часть порядков: как называется и кто в ней на каких местах."""

    label: str
    places: defaultdict[uuid.UUID, list[str]] = field(default_factory=lambda: defaultdict(list))

    def standing(self, user_id: uuid.UUID) -> str:
        places = self.places.get(user_id)
        return f"{self.label} — {', '.join(places)}" if places else NOWHERE


def _route_label(route: MemoRoute) -> str:
    if route.kind is MemoRouteKind.PAYMENT:
        return "Денежная записка"
    kind = "Выплата" if route.kind is MemoRouteKind.PAYOUT else "Банкет"
    return f"{kind} «{route.title}»"


def _step_label(number: int, step: ExecutionStep) -> str:
    document = "" if step.document is None else f" ({_DOCUMENTS[step.document]})"
    return f"{number}. {step.title}{document}"


def _sections(config: TenantConfig) -> dict[str, _Section]:
    """Части порядков по ключу, который правка не меняет: ключ порядка, цепочка, банкеты."""
    found: dict[str, _Section] = {}
    for route in config.memo_routes:
        found[f"route:{route.key}"] = section = _Section(_route_label(route))
        for user_id in route.author_ids:
            section.places[user_id].append("подаёт")
        for number, step in enumerate(route.steps, start=1):
            for user_id in step.people_ids:
                section.places[user_id].append(f"{number}. {step.title}")
    chains = config.memo_execution_chains
    for key, label, chain in (
        ("cash", "Исполнение «Наличные»", chains.cash),
        ("invoice", "Исполнение «Счёт на оплату»", chains.invoice),
        ("payroll", "Исполнение выплат", chains.payroll),
    ):
        found[f"chain:{key}"] = section = _Section(label)
        for number, chain_step in enumerate(chain, start=1):
            for user_id in chain_step.people_ids:
                section.places[user_id].append(_step_label(number, chain_step))
    found["banquets"] = section = _Section("Банкеты")
    for user_id in config.memo_banquets.author_ids:
        section.places[user_id].append("ведёт")
    if config.memo_banquets.standard_approver_id is not None:
        section.places[config.memo_banquets.standard_approver_id].append("утверждает стандарт")
    return found


def _fit(text: str) -> str:
    """Подпись — в колонку журнала: длинные названия шагов не должны отказывать самой правке."""
    return text if len(text) <= MAX_DISPLAY_NAME_CHARS else text[: MAX_DISPLAY_NAME_CHARS - 1] + "…"


def _texts_changed(before: TenantConfig, after: TenantConfig) -> list[str]:
    """Что изменилось без людей: заготовки прежних порядков и кому виден график банкетов."""
    bodies = {route.key: route.body for route in before.memo_routes}
    changed = [
        f"{_route_label(route)} — заготовка текста"
        for route in after.memo_routes
        if route.key in bodies and bodies[route.key] != route.body
    ]
    old, new = before.memo_banquets, after.memo_banquets
    if (old.calendar_service_keys, old.calendar_shows_pending) != (
        new.calendar_service_keys,
        new.calendar_shows_pending,
    ):
        changed.append("Банкеты — кому и что показывает график")
    return changed


def route_changes(before: TenantConfig, after: TenantConfig) -> list[StaffActionRecord]:
    """Строки журнала одной правки. Настройка прежняя — ни одной; изменилось то, чего менеджер на
    экране не видит (ключ шага), — одна пустая."""
    was, now, empty = _sections(before), _sections(after), _Section("")
    rows: list[StaffActionRecord] = []
    for key in dict.fromkeys((*was, *now)):
        old, new = was.get(key, empty), now.get(key, empty)
        for user_id in dict.fromkeys((*old.places, *new.places)):
            stood, stands = old.standing(user_id), new.standing(user_id)
            if stood != stands:
                rows.append(
                    StaffActionRecord(
                        action=StaffAction.MEMO_ROUTES_SAVED,
                        subject_user_id=user_id,
                        subject_name=_fit(stood),
                        subject_name_to=_fit(stands),
                    )
                )
    rows += [
        StaffActionRecord(action=StaffAction.MEMO_ROUTES_SAVED, subject_name_to=_fit(text))
        for text in _texts_changed(before, after)
    ]
    if not rows and before != after:
        rows.append(StaffActionRecord(action=StaffAction.MEMO_ROUTES_SAVED))
    return rows


async def journal_routes(
    session: AsyncSession, staff: StaffContext, before: TenantConfig, after: TenantConfig
) -> None:
    """Записать правку порядков той же транзакцией, что сама правка. Человека, чьей учётки нет
    (id вписан в настройку мимо экрана), строка не называет: внешний ключ не должен отказывать
    менеджеру, который такую настройку исправляет."""
    rows = route_changes(before, after)
    people = {row.subject_user_id for row in rows if row.subject_user_id is not None}
    known = set(await session.scalars(select(User.id).where(User.id.in_(people))))
    for row in rows:
        if row.subject_user_id not in known:
            row = row.model_copy(update={"subject_user_id": None})
        record_staff_action(session, staff.actor(), row)
