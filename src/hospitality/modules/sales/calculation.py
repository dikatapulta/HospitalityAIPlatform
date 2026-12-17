"""Расчёт запроса (spec 0098 §5): строки, сумма, разбивка по месяцам, подсказки тарифа и
бесплатных номеров.

Сумма — (номеров − бесплатных) × ночей × тариф по всем строкам. Ночь относится к месяцу своей
даты: заезд 30 марта, выезд 2 апреля — две ночи марта и одна апреля (план по месяцам, #1514).
Строка без тарифа в сумму не идёт, расчёт помечен неполным. Подсказки только подсказывают:
тариф и бесплатные номера ставит человек (P-9); группе договорной тариф не подставляется, пока
отель не включил `group_uses_agreement_rate`.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Sequence
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import load_inquiry, require_open, sales_config
from hospitality.modules.sales.availability import refresh_availability
from hospitality.modules.sales.client_models import SalesAgreement
from hospitality.modules.sales.models import InquiryKind, SalesInquiryLine
from hospitality.modules.sales.schemas import (
    MAX_INQUIRY_LINES,
    InquiryLineInput,
    InquiryLineRead,
    InquiryTotal,
    MonthAmount,
    SalesActor,
)
from hospitality.platform.sales_config import SalesConfig
from hospitality.shared.db import session_scope
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

_ZERO = Decimal("0.00")


def compute_total(lines: Sequence[InquiryLineRead]) -> InquiryTotal:
    """Сумма и разбивка по месяцам ночей — чистая функция над строками."""
    by_month: dict[date, Decimal] = defaultdict(lambda: _ZERO)
    for line in lines:
        if line.rate is None:
            continue
        per_night = (line.rooms - line.comp_rooms) * line.rate
        for offset in range(line.nights):
            night = line.check_in + timedelta(days=offset)
            by_month[night.replace(day=1)] += per_night
    months = [MonthAmount(month=month, amount=by_month[month]) for month in sorted(by_month)]
    return InquiryTotal(
        total=sum((item.amount for item in months), _ZERO),
        complete=bool(lines) and all(line.rate is not None for line in lines),
        by_month=months,
        lines=list(lines),
    )


def comp_rooms_hint(rules: SalesConfig, rooms: int) -> int | None:
    """«По правилу отеля положено {k}»: один бесплатный на каждые `comp_rooms_per` платных,
    бесплатный входит в число номеров строки. Правила нет — None, строки подсказки нет."""
    if rules.comp_rooms_per is None:
        return None
    return rooms // (rules.comp_rooms_per + 1)


async def _lines(session: AsyncSession, inquiry_id: uuid.UUID) -> list[InquiryLineRead]:
    rows = await session.scalars(
        select(SalesInquiryLine)
        .where(SalesInquiryLine.inquiry_id == inquiry_id)
        .order_by(SalesInquiryLine.position)
    )
    return [InquiryLineRead.model_validate(row) for row in rows]


async def set_inquiry_lines(
    actor: SalesActor, inquiry_id: uuid.UUID, lines: Sequence[InquiryLineInput]
) -> InquiryTotal:
    """Заменить строки расчёта открытого запроса целиком (повтор — тот же итог, P-8). Другие
    даты, типы или число номеров снимают «Проверено в PMS» (§5)."""
    if len(lines) > MAX_INQUIRY_LINES:
        raise AppError(
            code=VALIDATION_ERROR_CODE,
            message=f"At most {MAX_INQUIRY_LINES} calculation lines",
            status_code=422,
        )
    await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id, edit=True)
        require_open(row)
        await session.execute(delete(SalesInquiryLine).where(SalesInquiryLine.inquiry_id == row.id))
        for position, line in enumerate(lines, start=1):
            session.add(SalesInquiryLine(inquiry_id=row.id, position=position, **line.model_dump()))
        await session.flush()
        await refresh_availability(session, row)
        total = compute_total(await _lines(session, row.id))
    logger.info(
        "sales.inquiry_lines_set",
        inquiry_id=str(inquiry_id),
        lines=len(lines),
        complete=total.complete,
        actor_user_id=str(actor.user_id),
    )
    return total


async def inquiry_total(actor: SalesActor, inquiry_id: uuid.UUID) -> InquiryTotal:
    await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id)
        return compute_total(await _lines(session, row.id))


async def suggest_rate(
    actor: SalesActor, inquiry_id: uuid.UUID, *, room_type: str, on_date: date
) -> Decimal | None:
    """Тариф из договора клиента, действующего на дату заезда строки (§5). Только брони, а
    группе — если отель разрешил; договора или тарифа этого типа номера нет — None."""
    config = await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id)
        if row.client_id is None or not (
            row.kind is InquiryKind.BOOKING
            or (row.kind is InquiryKind.GROUP and config.sales.group_uses_agreement_rate)
        ):
            return None
        agreements = await session.scalars(
            select(SalesAgreement)
            .where(
                SalesAgreement.client_id == row.client_id,
                SalesAgreement.valid_from <= on_date,
                SalesAgreement.valid_to >= on_date,
            )
            .order_by(SalesAgreement.valid_from.desc())
        )
        wanted = room_type.strip().casefold()
        for agreement in agreements:
            for rate in agreement.rates:
                if str(rate.get("room_type", "")).strip().casefold() == wanted:
                    return Decimal(str(rate["rate"]))
    return None
