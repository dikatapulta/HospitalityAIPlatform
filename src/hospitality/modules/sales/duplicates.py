"""Подсказка дубля (spec 0098 §7, Н-4): карточка, только что созданная или открытая, называет
возможные дубли — запрос того же клиента с заездом ±1 день, клиент с тем же БИН/ИИН, почтой
или телефоном контакта. Подсказка, а не запрет: объединяет человек («Объединить с…»).

Телефон сравнивается цифрами («8 701…» = «+7 701…»), почта — без регистра и пробелов по краям,
как в «Стереть данные человека».
"""

from __future__ import annotations

import re
import uuid
from datetime import timedelta
from typing import Final

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import load_inquiry, require_any_edit, sales_config
from hospitality.modules.sales.client_models import SalesClient, SalesContact
from hospitality.modules.sales.clients import load_client
from hospitality.modules.sales.models import SalesInquiry
from hospitality.modules.sales.schemas import SalesActor
from hospitality.modules.sales.steps import FINAL_STATUSES
from hospitality.modules.sales.timeline_schemas import (
    ClientDuplicate,
    DuplicateReason,
    InquiryDuplicate,
)
from hospitality.shared.db import session_scope

_DAYS: Final = timedelta(days=1)
_NOT_DIGIT: Final = re.compile(r"\D")
_TRUNK_EIGHT: Final = re.compile(r"^8([0-9]{10})$")
_MIN_PHONE_DIGITS: Final = 7


def phone_digits(phone: str | None) -> str | None:
    """Номер цифрами, «8…» Казахстана — как «7…»; короче семи цифр — не номер."""
    digits = _NOT_DIGIT.sub("", phone or "")
    if len(digits) < _MIN_PHONE_DIGITS:
        return None
    return _TRUNK_EIGHT.sub(r"7\1", digits)


def _stored_phone() -> ColumnElement[str]:
    stored = func.regexp_replace(SalesContact.phone, r"\D", "", "g")
    return func.regexp_replace(stored, _TRUNK_EIGHT.pattern, r"7\1")


def _email(value: str | None) -> str | None:
    cleaned = (value or "").strip().lower()
    return cleaned or None


async def inquiry_duplicates(actor: SalesActor, inquiry_id: uuid.UUID) -> list[InquiryDuplicate]:
    """Открытые запросы того же отдела и того же заказчика с заездом ±1 день (без дат у
    обоих — тоже: «написал в мессенджер, потом на почту»)."""
    await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id)
        if row.client_id is None or row.status in FINAL_STATUSES:
            return []
        query = select(SalesInquiry).where(
            SalesInquiry.id != row.id,
            SalesInquiry.department == row.department,
            SalesInquiry.client_id == row.client_id,
            SalesInquiry.status.not_in(FINAL_STATUSES),
            SalesInquiry.anonymized_at.is_(None),
        )
        if row.check_in is None:
            query = query.where(SalesInquiry.check_in.is_(None))
        else:
            query = query.where(
                SalesInquiry.check_in.between(row.check_in - _DAYS, row.check_in + _DAYS)
            )
        found = await session.scalars(query.order_by(SalesInquiry.number))
        return [
            InquiryDuplicate(
                id=other.id,
                number=other.number,
                status=other.status,
                check_in=other.check_in,
                check_out=other.check_out,
                rooms_count=other.rooms_count,
                manager_user_id=other.manager_user_id,
                received_at=other.received_at,
                reasons=[DuplicateReason.SAME_CLIENT_DATES],
            )
            for other in found
        ]


async def _by_contacts(
    session: AsyncSession, client_id: uuid.UUID
) -> dict[uuid.UUID, set[DuplicateReason]]:
    contacts = list(
        await session.scalars(select(SalesContact).where(SalesContact.client_id == client_id))
    )
    emails = {email for c in contacts if (email := _email(c.email))}
    phones = {phone for c in contacts if (phone := phone_digits(c.phone))}
    reasons: dict[uuid.UUID, set[DuplicateReason]] = {}
    if emails:
        for other in await session.scalars(
            select(SalesContact.client_id).where(
                SalesContact.client_id != client_id,
                func.lower(func.btrim(SalesContact.email)).in_(emails),
            )
        ):
            reasons.setdefault(other, set()).add(DuplicateReason.SAME_EMAIL)
    if phones:
        for other in await session.scalars(
            select(SalesContact.client_id).where(
                SalesContact.client_id != client_id, _stored_phone().in_(phones)
            )
        ):
            reasons.setdefault(other, set()).add(DuplicateReason.SAME_PHONE)
    return reasons


async def client_duplicates(actor: SalesActor, client_id: uuid.UUID) -> list[ClientDuplicate]:
    """Другие карточки с тем же БИН/ИИН или с контактом той же почты или телефона. Видит
    ведущий любой отдел: объединять — ему."""
    await sales_config(actor)
    require_any_edit(actor)
    async with session_scope() as session:
        row = await load_client(session, client_id)
        if row.anonymized_at is not None:
            return []
        reasons = await _by_contacts(session, row.id)
        if row.bin_iin is not None:
            for other in await session.scalars(
                select(SalesClient.id).where(
                    SalesClient.id != row.id, SalesClient.bin_iin == row.bin_iin
                )
            ):
                reasons.setdefault(other, set()).add(DuplicateReason.SAME_BIN)
        if not reasons:
            return []
        clients = await session.scalars(
            select(SalesClient)
            .where(SalesClient.id.in_(list(reasons)), SalesClient.anonymized_at.is_(None))
            .order_by(SalesClient.name)
        )
        order = list(DuplicateReason)
        return [
            ClientDuplicate(
                id=other.id,
                kind=other.kind,
                name=other.name,
                bin_iin=other.bin_iin,
                reasons=sorted(reasons[other.id], key=order.index),
            )
            for other in clients
        ]
