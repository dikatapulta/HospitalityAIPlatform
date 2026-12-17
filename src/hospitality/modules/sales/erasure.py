"""«Стереть данные человека» в «Продажах» (spec 0108 §5): запрос субъекта, действие суперадмина.

Человек находится по почте, телефону или имени: контактные лица и частные заказчики (они же
плательщики и получатели — роли сделки ссылаются на клиента). Суперадмин видит найденное
(`find_person`) и подтверждает его числом (`erase_person`): нашлось другое число — ERR-SALES-002,
ничего не тронуто. Контакт удаляется, частный заказчик и лента его запросов обезличиваются
(`scrub.py`); у запроса компании уходит только ссылка на контакт. Текст писем шифрован, по нему
поиск не идёт — письма находятся по адресу (задача почты #1516 добавит адресатов сюда же).
Флаг раздела не важен. Работает под `tenant_context` вызывающего (`tools/sales_erase_person.py`).
"""

from __future__ import annotations

import re
import uuid
from typing import Final, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import ColumnElement, SQLColumnExpression, func, or_, select

from hospitality.modules.sales.access import invalid_transition
from hospitality.modules.sales.client_models import ClientKind, SalesClient, SalesContact
from hospitality.modules.sales.models import SalesInquiry
from hospitality.modules.sales.scrub import delete_contacts, scrub_inquiries, scrub_private_clients
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

_NOT_DIGIT: Final = re.compile(r"\D")
_MIN_PHONE_DIGITS: Final = 7
# «8 701 …» и «+7 701 …» — один номер Казахстана: сравниваем с семёркой.
_TRUNK_EIGHT: Final = re.compile(r"^8([0-9]{10})$")


class PersonQuery(BaseModel):
    """По чему искать: хоть одно поле. Телефон сравнивается цифрами («8…» = «+7…»), почта и имя —
    без регистра,
    имя — целиком (однофамильца суперадмин отсеет по выдаче)."""

    model_config = ConfigDict(frozen=True)

    email: str | None = Field(default=None, max_length=254)
    phone: str | None = Field(default=None, max_length=32)
    name: str | None = Field(default=None, max_length=255)

    @model_validator(mode="after")
    def _something(self) -> Self:
        if self.phone is not None and len(_NOT_DIGIT.sub("", self.phone)) < _MIN_PHONE_DIGITS:
            raise ValueError(f"phone needs at least {_MIN_PHONE_DIGITS} digits")
        if not any(_clean(value) for value in (self.email, self.phone, self.name)):
            raise ValueError("email, phone or name is required")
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


class PersonMatches(BaseModel):
    """Выдача суперадмину — с именами: он сверяет, тот ли человек. В логи не пишется."""

    contacts: list[FoundContact]
    clients: list[FoundClient]
    inquiry_ids: list[uuid.UUID]

    @property
    def total(self) -> int:
        return len(self.contacts) + len(self.clients)


class ErasedPerson(BaseModel):
    contacts_deleted: int
    clients_anonymized: int
    inquiries_anonymized: int


def _clean(value: str | None) -> str:
    return " ".join((value or "").split()).lower()


def _same_name(column: SQLColumnExpression[str], name: str) -> ColumnElement[bool]:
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
    return or_(*parts)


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
        if name := _clean(query.name):
            private_ids.update(
                await session.scalars(
                    select(SalesClient.id).where(
                        SalesClient.kind == ClientKind.PRIVATE,
                        SalesClient.anonymized_at.is_(None),
                        _same_name(SalesClient.name, name),
                    )
                )
            )
        clients = list(
            await session.execute(
                select(SalesClient.id, SalesClient.name)
                .where(SalesClient.id.in_(private_ids), SalesClient.anonymized_at.is_(None))
                .order_by(SalesClient.name)
            )
        )
        client_ids = [row.id for row in clients]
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
        inquiry_ids=inquiry_ids,
    )


async def erase_person(query: PersonQuery, *, confirm: int) -> ErasedPerson:
    """Обезличить найденное одним действием; `confirm` — число найденного, которое видел
    суперадмин. Повтор находит пустое и с `confirm=0` ничего не меняет (P-8)."""
    found = await find_person(query)
    if found.total != confirm:
        raise invalid_transition(f"Found {found.total} records, confirmed {confirm}")
    now = utc_now()
    async with session_scope() as session:
        inquiries = await scrub_inquiries(session, found.inquiry_ids, now)
        clients = await scrub_private_clients(session, [item.id for item in found.clients], now)
        contacts = await delete_contacts(session, [item.id for item in found.contacts])
    logger.info(
        "sales.person_erased",
        contacts_deleted=contacts,
        clients_anonymized=clients,
        inquiries_anonymized=inquiries,
    )
    return ErasedPerson(
        contacts_deleted=contacts, clients_anonymized=clients, inquiries_anonymized=inquiries
    )
