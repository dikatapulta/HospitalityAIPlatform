"""Мероприятие банкета (spec 0117 §6, #1897): один ввод — три черновика — и что о банкете показать
на карточке.

Отправку каждой записки собирает `banquet_route.plan_banquet`, подпись и исполнение — обычный ход,
замена возвращённой — `service.create_based_on`. Своей страницы у мероприятия нет: его видно только
внутри записки, и право то же — участник записки. Записки соседних мест названы только автору,
остальным — лишь номер отказанной (`banquet_store.rejected_numbers`).

В логах — id; без названия, числа гостей и сумм.
"""

from __future__ import annotations

import uuid
from datetime import datetime, tzinfo
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.access import invalid_input, not_found
from hospitality.modules.memos.banquet_models import MemoBanquet, MemoBanquetMemo
from hospitality.modules.memos.banquet_route import (
    banquet_memo_title,
    banquet_routes,
    runs_banquets,
    standard_problem,
)
from hospitality.modules.memos.banquet_schemas import (
    BanquetCalc,
    BanquetInput,
    BanquetPlace,
    BanquetRead,
    BanquetSums,
    SupplyBase,
    SupplyRules,
    calculate,
)
from hospitality.modules.memos.banquet_standards import ActiveStandard, active_standards
from hospitality.modules.memos.banquet_store import (
    banquet_event,
    linked_banquet,
    place_memos,
    seal_banquet_title,
    snapshot_read,
)
from hospitality.modules.memos.codec import memo_form, seal_form, seal_memo
from hospitality.modules.memos.deposit import masked
from hospitality.modules.memos.execution_schemas import MemoForm
from hospitality.modules.memos.models import Memo, MemoKind, MemoStatus
from hospitality.modules.memos.service import hotel_config
from hospitality.platform.memo_routes_config import (
    BANQUET_KINDS,
    KINDS_WITH_METHOD,
    MemoRouteKind,
    PaymentMethod,
)
from hospitality.shared.db import session_scope
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)


async def form_standards(staff: StaffContext) -> dict[MemoRouteKind, ActiveStandard]:
    """Действующие стандарты — форме «Новый банкет»; банкеты ведёт не он или у отеля они не
    действуют — ERR-MEMO-001."""
    if not runs_banquets(await hotel_config(staff.tenant_id), staff.user_id):
        raise not_found()
    async with session_scope() as session:
        return await active_standards(session)


async def preview_banquet(
    staff: StaffContext, sums: BanquetSums
) -> dict[MemoRouteKind, BanquetCalc]:
    """Расчёт, пока заполняют форму; вида без стандарта, а без суммы и снабжения, в ответе нет."""
    found = {}
    for kind, standard in (await form_standards(staff)).items():
        if isinstance(standard.rules, SupplyRules):
            if sums.amount is not None:
                found[kind] = calculate(standard.rules, sums.guests, sums.amount)
        else:
            found[kind] = calculate(standard.rules, sums.guests, sums.amount or Decimal(0))
    return found


def _check_standards(
    standards: dict[MemoRouteKind, ActiveStandard], amount_base: SupplyBase
) -> None:
    """Все три стандарта утверждены, и снабжение считает от той суммы, что ввели."""
    if any(kind not in standards for kind in BANQUET_KINDS):
        raise invalid_input("standard", "standard_required")
    supply = standards[MemoRouteKind.BANQUET_SUPPLY].rules
    if isinstance(supply, SupplyRules) and supply.base is not amount_base:
        raise invalid_input("amount_base", "base_changed")


async def create_banquet(staff: StaffContext, data: BanquetInput) -> list[uuid.UUID]:
    """Мероприятие и три черновика одной транзакцией; вернуть записки в порядке отправки. Номер
    карты в названии и зале маскируется, как в тексте (NG-3)."""
    config = await hotel_config(staff.tenant_id)
    routes = banquet_routes(config)
    if routes is None or not runs_banquets(config, staff.user_id):
        raise not_found()
    start = data.start.replace(second=0, microsecond=0, tzinfo=None)
    async with session_scope() as session:
        _check_standards(await active_standards(session), data.amount_base)
        banquet = MemoBanquet(
            id=uuid.uuid4(),
            tenant_id=staff.tenant_id,
            author_id=staff.user_id,
            starts_at=datetime.combine(data.day, start, tzinfo=config.tzinfo),
            hall=masked(data.hall),
            guests=data.guests,
            amount=data.amount,
            amount_base=data.amount_base.value,
            supply_method=data.supply_method.value,
            version=1,
        )
        banquet.title_ciphertext = seal_banquet_title(banquet, masked(data.title))
        session.add(banquet)
        memos = []
        for kind in BANQUET_KINDS:
            route = routes[kind]
            assert route.body is not None  # схема: у банкетного порядка заготовка есть всегда
            memo = Memo(
                id=uuid.uuid4(),
                tenant_id=staff.tenant_id,
                kind=MemoKind.MEMO,
                template_key=route.key,
                author_id=staff.user_id,
                status=MemoStatus.DRAFT,
            )
            title = banquet_memo_title(route, data.day)
            memo.title_ciphertext = seal_memo(memo, "title_ciphertext", title)
            memo.body_ciphertext = seal_memo(memo, "body_ciphertext", masked(route.body))
            method = data.supply_method if kind in KINDS_WITH_METHOD else None
            memo.form_ciphertext = seal_form(memo, MemoForm(kind=kind, method=method))
            memos.append(memo)
        session.add_all(memos)
        await session.flush()
        session.add_all(
            MemoBanquetMemo(
                tenant_id=staff.tenant_id,
                banquet_id=banquet.id,
                version=banquet.version,
                place=place,
                memo_id=memo.id,
            )
            for place, memo in enumerate(memos, start=1)
        )
    logger.info(
        "memo_banquet_created",
        banquet_id=str(banquet.id),
        memo_ids=[str(memo.id) for memo in memos],
    )
    return [memo.id for memo in memos]


async def _draft_read(session: AsyncSession, memo: Memo, zone: tzinfo) -> BanquetRead | None:
    """Банкет черновика: данные мероприятия и расчёт по нынешнему стандарту — тот, что подпишет
    отправка, если до неё не утвердят другой."""
    form, banquet = memo_form(memo), await linked_banquet(session, memo.id)
    if form is None or banquet is None:
        return None
    standard = (await active_standards(session)).get(form.kind)
    rules = standard.rules if standard is not None else None
    problem = standard_problem(banquet, rules)
    supply = form.kind is MemoRouteKind.BANQUET_SUPPLY
    return BanquetRead(
        event=banquet_event(banquet, zone),
        supply_method=PaymentMethod(banquet.supply_method) if supply else None,
        amount=banquet.amount if supply else None,
        amount_base=SupplyBase(banquet.amount_base) if supply else None,
        standard=standard.version if standard is not None else None,
        calc=(
            calculate(rules, banquet.guests, banquet.amount)
            if rules is not None and problem is None
            else None
        ),
        problem=problem,
    )


async def read_banquet(
    session: AsyncSession, staff: StaffContext, memo: Memo, zone: tzinfo
) -> BanquetRead | None:
    """Банкет на карточке: отправленной — подписанное, черновика — нынешнее; автору — ещё и три
    записки мероприятия. Записка не банкетная — None."""
    form = memo_form(memo)
    if form is None or form.kind not in BANQUET_KINDS:
        return None
    found = snapshot_read(form) or await _draft_read(session, memo, zone)
    if found is None or memo.author_id != staff.user_id:
        return found
    return found.model_copy(
        update={
            "memos": [
                BanquetPlace(
                    kind=BANQUET_KINDS[place - 1],
                    memo_id=item.id,
                    number=item.number,
                    status=item.status,
                )
                for place, item in await place_memos(session, memo.id)
            ]
        }
    )
