"""Записка о выплате — экстра-выходы, бонусы, доплаты (spec 0117 §3–§4, §9; #1894).

Порядков у отеля столько, сколько служб их подаёт: `memos.template_key` — ключ порядка. Маршрут —
только его шаги, этапов сотрудников у выплаты нет; шаги, снимок и исполнение — те же, что у
денежной записки (`payment_route.py`, `executing.py`), цепочка одна — `payroll`.

Это сведения о заработке коллег, поэтому (§9):
- порядок видит в черновике только тот, кто его подаёт; остальным он — неизвестный шаблон;
- заголовок — из порядка: он стоит в списках и в реестре архива, фамилии и суммы — только в тексте;
- «На ознакомление» нет, получателей автор не выбирает;
- номер карты в тексте маскируется до шифрования (NG-3), как у «Возврата депозита».
Что запись — выплата, она помнит сама (`MemoForm.kind`): порядок у отеля могли уже убрать.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from hospitality.modules.memos.access import invalid_input
from hospitality.modules.memos.codec import memo_form, memo_title, seal_memo
from hospitality.modules.memos.execution_schemas import MemoForm
from hospitality.modules.memos.models import Memo
from hospitality.modules.memos.payment_route import chain_records, route_stops
from hospitality.platform.memo_routes_config import MemoRoute, MemoRouteKind

if TYPE_CHECKING:
    from hospitality.modules.memos.route import Stop
    from hospitality.modules.memos.schemas import MemoDraftInput
    from hospitality.platform.config import TenantConfig
    from hospitality.platform.staff_auth import StaffContext


def is_payout_form(form: MemoForm | None) -> bool:
    return form is not None and form.kind is MemoRouteKind.PAYOUT


def is_payout(memo: Memo) -> bool:
    return is_payout_form(memo_form(memo))


def payout_key(config: TenantConfig, key: str | None) -> bool:
    """Ключ порядка выплаты этого отеля — действует порядок сейчас или нет."""
    return any(r.key == key for r in config.memo_routes if r.kind is MemoRouteKind.PAYOUT)


def payout_routes(config: TenantConfig, author_id: uuid.UUID) -> tuple[MemoRoute, ...]:
    """Порядки выплат, которые подаёт этот сотрудник. Действуют при флаге и настроенной цепочке
    `payroll`: без неё согласованную выплату некому было бы исполнить."""
    if not (config.memo_payout_routes_enabled and config.memo_execution_chains.payroll):
        return ()
    return tuple(
        route
        for route in config.memo_routes
        if route.kind is MemoRouteKind.PAYOUT and author_id in route.author_ids
    )


def _own_route(config: TenantConfig, author_id: uuid.UUID, key: str | None) -> MemoRoute | None:
    return next((route for route in payout_routes(config, author_id) if route.key == key), None)


def draft_payout(
    staff: StaffContext, config: TenantConfig, draft: MemoDraftInput
) -> MemoRoute | None:
    """Порядок, по которому пишется черновик; ключ не выплаты или порядок не его — None (дальше —
    «неизвестный шаблон»). Лишнее для выплаты — ERR-PLATFORM-002: получателей задаёт порядок
    (`route_by_template`); ознакомление, отметка «Денежная записка» и способ — `not_for_payout`."""
    route = _own_route(config, staff.user_id, draft.template_key)
    if route is None:
        return None
    refuse_not_for_payout(draft)
    return route


def refuse_not_for_payout(draft: MemoDraftInput) -> None:
    """Чего у записки о выплате и у банкетной не бывает — причины `draft_payout`."""
    if draft.recipient_ids:
        raise invalid_input("recipient_ids", "route_by_template")
    for name, chosen in (
        ("ack_user_ids", draft.ack_service_keys or draft.ack_user_ids),
        ("monetary", draft.monetary),
        ("payment_method", draft.payment_method),
        ("deposit", draft.deposit),
    ):
        if chosen:
            raise invalid_input(name, "not_for_payout")


async def plan_payout(
    staff: StaffContext, memo: Memo, config: TenantConfig
) -> tuple[list[Stop], MemoForm]:
    """Отправка: шаги порядка и снимок цепочки по нынешней настройке. Заголовок — тоже нынешний:
    менеджер мог убрать из него лишнее, пока черновик лежал. Порядок убрали или автор его больше
    не подаёт — `route_not_configured`; остальные отказы — `payment_route.route_stops`."""
    route = _own_route(config, staff.user_id, memo.template_key)
    if route is None:
        raise invalid_input("route", "route_not_configured")
    assert route.title is not None  # схема: у выплаты заголовок есть всегда
    if memo_title(memo) != route.title:
        memo.title_ciphertext = seal_memo(memo, "title_ciphertext", route.title)
    stops, titles = await route_stops(staff, route)
    if not stops:
        raise invalid_input("route", "author_only")
    chain = chain_records(config.memo_execution_chains.payroll)
    return sorted(stops), MemoForm(kind=MemoRouteKind.PAYOUT, steps=titles, chain=chain)
