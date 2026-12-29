"""«Стереть данные человека» в «Продажах» (spec 0108 §5): запрос субъекта, действие суперадмина.

Человек находится по почте, телефону, имени или ИИН: контактные лица, частные заказчики (они же
плательщики и получатели — роли сделки ссылаются на клиента), поступления, где он плательщик —
по ИИН или имени, с запросом или без, письма, где он отправитель, адресат или в копии: по
почте из запроса и почте найденных контактов, — и ручные задачи, в тексте которых он назван
(#1514), и записи звонков, встреч и показов — с его контактом или где он назван в тексте (Н-4).
Суперадмин видит найденное (`find_person`) и подтверждает его числом (`erase_person`):
нашлось другое число — ERR-SALES-002, ничего не тронуто. Контакт удаляется, частный заказчик,
лента его запросов и поступления обезличиваются (`scrub.py`); у запроса компании уходит только
ссылка на контакт; у найденного письма — тема, текст, адреса и вложения (`mail_scrub.py`); текст
задач — найденных, его запросов и его частного заказчика — обезличивается. Гость в списке группы
находится по имени целиком (`group_retention.py`): строка обезличивается, упоминание соседом —
тоже. Текст писем шифрован, по нему поиск не идёт — письма находятся по адресу.
Флаг раздела не важен. Работает под `tenant_context` вызывающего (`tools/sales_erase_person.py`).
"""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Final, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import ColumnElement, SQLColumnExpression, and_, false, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import invalid_transition
from hospitality.modules.sales.client_models import ClientKind, SalesClient, SalesContact
from hospitality.modules.sales.group_retention import (
    FoundGuestRow,
    find_guest_rows,
    scrub_guest_rows,
)
from hospitality.modules.sales.mail_models import MessageDirection, SalesMessage
from hospitality.modules.sales.mail_scrub import scrub_messages
from hospitality.modules.sales.models import SalesInquiry
from hospitality.modules.sales.money_models import SalesReceipt
from hospitality.modules.sales.notes import FoundNote, find_notes, scrub_notes
from hospitality.modules.sales.scrub import (
    SCRUBBED_SUMMARY,
    delete_contacts,
    payer_is_person,
    scrub_inquiries,
    scrub_private_clients,
    scrub_receipts,
    scrub_tasks,
)
from hospitality.modules.sales.task_models import SalesTask, TaskRule
from hospitality.modules.sales.timeline_models import SalesNote
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

_NOT_DIGIT: Final = re.compile(r"\D")
_MIN_PHONE_DIGITS: Final = 7
# «8 701 …» и «+7 701 …» — один номер Казахстана: сравниваем с семёркой.
_TRUNK_EIGHT: Final = re.compile(r"^8([0-9]{10})$")
# В тексте задачи номер ищется по последним цифрам: «8 701…», «+7 701…» и «701…» — один номер.
_PHONE_TAIL: Final = 10


class PersonQuery(BaseModel):
    """По чему искать: хоть одно поле. Телефон сравнивается цифрами («8…» = «+7…»), почта и имя —
    без регистра, имя — целиком (однофамильца суперадмин отсеет по выдаче), ИИН — 12 цифр."""

    model_config = ConfigDict(frozen=True)

    email: str | None = Field(default=None, max_length=254)
    phone: str | None = Field(default=None, max_length=32)
    name: str | None = Field(default=None, max_length=255)
    iin: str | None = Field(default=None, pattern=r"^[0-9]{12}$")

    @model_validator(mode="after")
    def _something(self) -> Self:
        if self.phone is not None and len(_NOT_DIGIT.sub("", self.phone)) < _MIN_PHONE_DIGITS:
            raise ValueError(f"phone needs at least {_MIN_PHONE_DIGITS} digits")
        if not any(_clean(value) for value in (self.email, self.phone, self.name, self.iin)):
            raise ValueError("email, phone, name or iin is required")
        return self


class FoundContact(BaseModel):
    id: uuid.UUID
    client_id: uuid.UUID
    client_name: str
    full_name: str
    email: str | None
    phone: str | None


class FoundClient(BaseModel):
    id: uuid.UUID
    name: str


class FoundReceipt(BaseModel):
    id: uuid.UUID
    received_on: date
    amount: Decimal
    payer_name: str | None


class FoundTask(BaseModel):
    id: uuid.UUID
    text: str


class FoundMessage(BaseModel):
    """Письмо, где адрес человека — отправитель, адресат или копия; тему суперадмин не видит."""

    id: uuid.UUID
    occurred_at: datetime
    direction: MessageDirection
    from_address: str | None
    inquiry_id: uuid.UUID | None


class PersonMatches(BaseModel):
    """Выдача суперадмину — с именами: он сверяет, тот ли человек. В логи не пишется."""

    contacts: list[FoundContact]
    clients: list[FoundClient]
    receipts: list[FoundReceipt]
    tasks: list[FoundTask]
    messages: list[FoundMessage]
    inquiry_ids: list[uuid.UUID]
    guest_rows: list[FoundGuestRow] = []
    notes: list[FoundNote] = []

    @property
    def total(self) -> int:
        return (
            len(self.contacts)
            + len(self.clients)
            + len(self.receipts)
            + len(self.messages)
            + len(self.tasks)
            + len(self.guest_rows)
            + len(self.notes)
        )


class ErasedPerson(BaseModel):
    contacts_deleted: int
    clients_anonymized: int
    inquiries_anonymized: int
    receipts_anonymized: int
    tasks_scrubbed: int
    messages_anonymized: int
    guest_rows_anonymized: int = 0
    notes_anonymized: int = 0


def _clean(value: str | None) -> str:
    return " ".join((value or "").split()).lower()


def _same_name(
    column: SQLColumnExpression[str] | SQLColumnExpression[str | None], name: str
) -> ColumnElement[bool]:
    return func.lower(func.regexp_replace(func.btrim(column), r"\s+", " ", "g")) == name


def _contact_filter(query: PersonQuery) -> ColumnElement[bool]:
    parts: list[ColumnElement[bool]] = []
    if email := _clean(query.email):
        parts.append(func.lower(func.btrim(SalesContact.email)) == email)
    if query.phone:
        digits = _TRUNK_EIGHT.sub(r"7\1", _NOT_DIGIT.sub("", query.phone))
        stored = func.regexp_replace(SalesContact.phone, r"\D", "", "g")
        parts.append(func.regexp_replace(stored, _TRUNK_EIGHT.pattern, r"7\1") == digits)
    if name := _clean(query.name):
        parts.append(_same_name(SalesContact.full_name, name))
    return or_(false(), *parts)  # только ИИН — у контакта его нет


def _task_filter(query: PersonQuery) -> ColumnElement[bool]:
    """Текст ручной задачи называет человека: почта, имя целиком или ИИН — подстрокой без
    регистра, телефон — последними цифрами среди цифр текста."""
    text = func.lower(func.regexp_replace(SalesTask.text, r"\s+", " ", "g"))
    digits = func.regexp_replace(SalesTask.text, r"\D", "", "g")
    needles: list[tuple[ColumnElement[str], str]] = []
    if email := _clean(query.email):
        needles.append((text, email))
    if query.phone:
        needles.append((digits, _NOT_DIGIT.sub("", query.phone)[-_PHONE_TAIL:]))
    if name := _clean(query.name):
        needles.append((text, name))
    if query.iin:
        needles.append((digits, query.iin))
    return and_(
        SalesTask.rule == TaskRule.MANUAL,
        SalesTask.text != SCRUBBED_SUMMARY,
        or_(false(), *(func.strpos(haystack, needle) > 0 for haystack, needle in needles)),
    )


async def find_person(query: PersonQuery) -> PersonMatches:
    """Найденное по запросу субъекта в текущем отеле."""
    async with session_scope() as session:
        contact_rows = (
            await session.execute(
                select(SalesContact, SalesClient.name, SalesClient.kind)
                .join(SalesClient, SalesContact.client_id == SalesClient.id)
                .where(_contact_filter(query))
                .order_by(SalesClient.name, SalesContact.full_name)
            )
        ).all()
        private_ids = {
            contact.client_id for contact, _, kind in contact_rows if kind is ClientKind.PRIVATE
        }
        name = _clean(query.name)
        if name or query.iin:
            private_ids.update(
                await session.scalars(
                    select(SalesClient.id).where(
                        SalesClient.kind == ClientKind.PRIVATE,
                        SalesClient.anonymized_at.is_(None),
                        or_(
                            _same_name(SalesClient.name, name) if name else false(),
                            SalesClient.bin_iin == query.iin if query.iin else false(),
                        ),
                    )
                )
            )
        clients = list(
            await session.execute(
                select(SalesClient.id, SalesClient.name, SalesClient.bin_iin)
                .where(SalesClient.id.in_(private_ids), SalesClient.anonymized_at.is_(None))
                .order_by(SalesClient.name)
            )
        )
        client_ids = [row.id for row in clients]
        iins = {row.bin_iin for row in clients if row.bin_iin}
        if query.iin:
            iins.add(query.iin)
        receipts = await _payer_receipts(session, iins, name)
        addresses = {_clean(contact.email) for contact, _, _ in contact_rows if contact.email}
        if email := _clean(query.email):
            addresses.add(email)
        messages = await _letters(session, addresses)
        guest_rows = await find_guest_rows(session, name)
        notes = await find_notes(
            session,
            {contact.id for contact, _, _ in contact_rows},
            email=query.email,
            phone=query.phone,
            name=query.name,
            iin=query.iin,
        )
        inquiry_ids = list(
            await session.scalars(
                select(SalesInquiry.id)
                .where(
                    or_(
                        SalesInquiry.client_id.in_(client_ids),
                        SalesInquiry.payer_client_id.in_(client_ids),
                        SalesInquiry.recipient_client_id.in_(client_ids),
                    )
                )
                .order_by(SalesInquiry.number)
            )
        )
        tasks = [
            FoundTask(id=row.id, text=row.text or "")
            for row in await session.execute(
                select(SalesTask.id, SalesTask.text)
                .where(_task_filter(query))
                .order_by(SalesTask.created_at, SalesTask.id)
            )
        ]
    return PersonMatches(
        contacts=[
            FoundContact(
                id=contact.id,
                client_id=contact.client_id,
                client_name=client_name,
                full_name=contact.full_name,
                email=contact.email,
                phone=contact.phone,
            )
            for contact, client_name, _ in contact_rows
        ],
        clients=[FoundClient(id=row.id, name=row.name) for row in clients],
        receipts=receipts,
        tasks=tasks,
        messages=messages,
        inquiry_ids=inquiry_ids,
        guest_rows=guest_rows,
        notes=notes,
    )


async def _payer_receipts(session: AsyncSession, iins: set[str], name: str) -> list[FoundReceipt]:
    """Поступления, где человек — плательщик: по ИИН или имени целиком, с запросом и без."""
    if not iins and not name:
        return []
    rows = await session.execute(
        select(
            SalesReceipt.id, SalesReceipt.received_on, SalesReceipt.amount, SalesReceipt.payer_name
        )
        .where(
            payer_is_person(),
            or_(
                SalesReceipt.payer_bin_iin.in_(iins) if iins else false(),
                _same_name(SalesReceipt.payer_name, name) if name else false(),
            ),
        )
        .order_by(SalesReceipt.received_on, SalesReceipt.id)
    )
    return [
        FoundReceipt(
            id=row.id, received_on=row.received_on, amount=row.amount, payer_name=row.payer_name
        )
        for row in rows
    ]


async def _letters(session: AsyncSession, addresses: set[str]) -> list[FoundMessage]:
    """Не обезличенные письма с этими адресами — в отправителе, адресатах или копии."""
    if not addresses:
        return []
    values = sorted(addresses)
    rows = await session.scalars(
        select(SalesMessage)
        .where(
            SalesMessage.anonymized_at.is_(None),
            or_(
                SalesMessage.from_address.in_(values),
                SalesMessage.to_addresses.overlap(values),
                SalesMessage.cc_addresses.overlap(values),
            ),
        )
        .order_by(SalesMessage.occurred_at, SalesMessage.id)
    )
    return [
        FoundMessage(
            id=row.id,
            occurred_at=row.occurred_at,
            direction=row.direction,
            from_address=row.from_address,
            inquiry_id=row.inquiry_id,
        )
        for row in rows
    ]


async def erase_person(query: PersonQuery, *, confirm: int) -> ErasedPerson:
    """Обезличить найденное одним действием; `confirm` — число найденного, которое видел
    суперадмин. Повтор находит пустое и с `confirm=0` ничего не меняет (P-8)."""
    found = await find_person(query)
    if found.total != confirm:
        raise invalid_transition(f"Found {found.total} records, confirmed {confirm}")
    now = utc_now()
    async with session_scope() as session:
        # Сначала найденные поступления и письма: часть ушла бы с лентой запроса без счёта.
        receipts = await scrub_receipts(session, [item.id for item in found.receipts])
        messages = await scrub_messages(session, [item.id for item in found.messages], now)
        # Записи с его контактом — до удаления контакта: ссылка на него ушла бы в NULL.
        notes = await scrub_notes(session, SalesNote.id.in_([item.id for item in found.notes]))
        # И задачи его запросов и заказчика — здесь, чтобы число вернулось целиком.
        tasks = await scrub_tasks(
            session,
            SalesTask.id.in_([item.id for item in found.tasks]),
            SalesTask.inquiry_id.in_(found.inquiry_ids),
            SalesTask.client_id.in_([item.id for item in found.clients]),
        )
        inquiries = await scrub_inquiries(session, found.inquiry_ids, now)
        clients = await scrub_private_clients(session, [item.id for item in found.clients], now)
        contacts = await delete_contacts(session, [item.id for item in found.contacts])
        guests = await scrub_guest_rows(
            session, [item.id for item in found.guest_rows], _clean(query.name)
        )
    logger.info(
        "sales.person_erased",
        contacts_deleted=contacts,
        clients_anonymized=clients,
        inquiries_anonymized=inquiries,
        receipts_anonymized=receipts,
        tasks_scrubbed=tasks,
        messages_anonymized=messages,
        guest_rows_anonymized=guests,
        notes_anonymized=notes,
    )
    return ErasedPerson(
        contacts_deleted=contacts,
        clients_anonymized=clients,
        inquiries_anonymized=inquiries,
        receipts_anonymized=receipts,
        tasks_scrubbed=tasks,
        messages_anonymized=messages,
        guest_rows_anonymized=guests,
        notes_anonymized=notes,
    )
