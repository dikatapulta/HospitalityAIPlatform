"""Тариф из договора клиента (spec 0098 §5): подсказка строки и проверка «ниже договора».

Расчёт запроса — строки черновика коммерческого предложения (spec 0106 §2): суммы и
округление — `quote_rules.py`, запись — `quotes.py`. Подсказки только подсказывают: тариф и
бесплатные номера ставит человек (P-9); группе договорной тариф не подставляется, пока отель не
включил `group_uses_agreement_rate`.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import load_inquiry, sales_config
from hospitality.modules.sales.client_models import SalesAgreement
from hospitality.modules.sales.models import InquiryKind, SalesInquiry
from hospitality.modules.sales.quote_rules import AgreementRate
from hospitality.modules.sales.schemas import SalesActor
from hospitality.platform.sales_config import SalesConfig
from hospitality.shared.db import session_scope


def uses_agreement_rate(kind: InquiryKind, rules: SalesConfig) -> bool:
    """Тариф договора действует для брони и условий на период, группе — если отель разрешил."""
    return kind in (InquiryKind.BOOKING, InquiryKind.AGREEMENT) or (
        kind is InquiryKind.GROUP and rules.group_uses_agreement_rate
    )


async def agreement_rates(
    session: AsyncSession, row: SalesInquiry, rules: SalesConfig
) -> AgreementRate:
    """Тарифы договоров клиента запроса: функция «тип номера, дата заезда → тариф». Договор —
    действующий на дату, при двух — начавшийся позже; вида без договорного тарифа — None."""
    agreements: list[SalesAgreement] = []
    if row.client_id is not None and uses_agreement_rate(row.kind, rules):
        agreements = list(
            await session.scalars(
                select(SalesAgreement)
                .where(SalesAgreement.client_id == row.client_id)
                .order_by(SalesAgreement.valid_from.desc())
            )
        )

    def rate(room_type: str, on_date: date) -> Decimal | None:
        wanted = room_type.strip().casefold()
        for agreement in agreements:
            if not agreement.valid_from <= on_date <= agreement.valid_to:
                continue
            for item in agreement.rates:
                if str(item.get("room_type", "")).strip().casefold() == wanted:
                    return Decimal(str(item["rate"]))
        return None

    return rate


async def suggest_rate(
    actor: SalesActor, inquiry_id: uuid.UUID, *, room_type: str, on_date: date
) -> Decimal | None:
    """Тариф из договора клиента, действующего на дату заезда строки (§5). Только брони и
    условия на период, а группе — если отель разрешил; договора или тарифа нет — None."""
    config = await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id)
        rate = await agreement_rates(session, row, config.sales)
    return rate(room_type, on_date)
