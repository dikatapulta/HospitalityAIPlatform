"""Клиенты, контактные лица и условия договора (spec 0098 §3).

Клиент общий для обоих отделов: видит любой с отметкой, правит ведущий любого отдела, а
«смотрит» и бухгалтер — нет (006). Сегмент и источник — ключи из списков отеля
(`TenantConfig.sales`), чужой ключ — 008. «Что помнить» — шифртекст (канон
`platform/field_encryption.py`, AAD строки): привычки людей клиента бывают личными, и тем, кто
не ведёт отдел, поле не показывается (spec 0108 §3). В логах — id, без имён и контактов.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    acting,
    not_found,
    require_any_edit,
    sales_config,
    setting_missing,
)
from hospitality.modules.sales.client_models import (
    CLIENTS_TABLE,
    REMEMBER_COLUMN,
    SalesAgreement,
    SalesClient,
    SalesContact,
)
from hospitality.modules.sales.client_schemas import (
    AgreementInput,
    AgreementRead,
    ClientCreate,
    ClientRead,
    ClientUpdate,
    ContactInput,
    ContactRead,
)
from hospitality.modules.sales.schemas import SalesActor
from hospitality.platform.field_encryption import decrypt_field, encrypt_field, field_aad
from hospitality.platform.sales_config import SalesConfig
from hospitality.platform.staff_sales_access import load_member_sales_access
from hospitality.shared.db import session_scope
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

_LIST_LIMIT: Final = 2000


def _remember_aad(client_id: uuid.UUID) -> str:
    return field_aad(current_tenant_id(), CLIENTS_TABLE, client_id, REMEMBER_COLUMN)


def _to_read(row: SalesClient, actor: SalesActor) -> ClientRead:
    remember = None
    if row.remember_ciphertext is not None and actor.works_anywhere:
        remember = decrypt_field(row.remember_ciphertext, _remember_aad(row.id))
    return ClientRead(
        id=row.id,
        kind=row.kind,
        name=row.name,
        bin_iin=row.bin_iin,
        segment_key=row.segment_key,
        source_key=row.source_key,
        manager_user_id=row.manager_user_id,
        remember=remember,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _check_list_keys(rules: SalesConfig, segment_key: str | None, source_key: str | None) -> None:
    if segment_key is not None and segment_key not in {i.key for i in rules.client_segments}:
        raise setting_missing(f"Segment {segment_key!r} is not in the hotel list")
    if source_key is not None and source_key not in {i.key for i in rules.client_sources}:
        raise setting_missing(f"Client source {source_key!r} is not in the hotel list")


async def _check_client_manager(user_id: uuid.UUID) -> None:
    access = await load_member_sales_access(user_id, current_tenant_id())
    if access is None or not access.departments:
        raise AppError(
            code=VALIDATION_ERROR_CODE,
            message="Client manager must be a member of a sales department",
            status_code=422,
        )


async def create_client(actor: SalesActor, data: ClientCreate) -> ClientRead:
    config = await sales_config(actor)
    require_any_edit(actor)
    _check_list_keys(config.sales, data.segment_key, data.source_key)
    if data.manager_user_id is not None:
        await _check_client_manager(data.manager_user_id)
    client_id = uuid.uuid4()
    async with session_scope() as session:
        row = SalesClient(
            id=client_id,
            kind=data.kind,
            name=data.name,
            bin_iin=data.bin_iin,
            segment_key=data.segment_key,
            source_key=data.source_key,
            manager_user_id=data.manager_user_id,
            remember_ciphertext=(
                encrypt_field(data.remember, _remember_aad(client_id)) if data.remember else None
            ),
        )
        session.add(row)
        await session.flush()
        read = _to_read(row, actor)
    logger.info(
        "sales.client_created",
        client_id=str(client_id),
        kind=data.kind.value,
        **acting(actor),
    )
    return read


async def update_client(actor: SalesActor, client_id: uuid.UUID, data: ClientUpdate) -> ClientRead:
    config = await sales_config(actor)
    require_any_edit(actor)
    changes: dict[str, Any] = data.model_dump(include=data.model_fields_set)
    _check_list_keys(config.sales, changes.get("segment_key"), changes.get("source_key"))
    if changes.get("manager_user_id") is not None:
        await _check_client_manager(changes["manager_user_id"])
    async with session_scope() as session:
        row = await load_client(session, client_id)
        if row.anonymized_at is not None and (
            changes.get("name", row.name) != row.name or changes.get("bin_iin") is not None
        ):
            # Обезличенную карточку взяли снова: имя и ИИН — опять ПД, их уберёт следующий
            # срок, а «Стереть данные человека» найдёт (spec 0108 §5).
            row.anonymized_at = None
        if "remember" in changes:
            remember = changes.pop("remember")
            row.remember_ciphertext = (
                encrypt_field(remember, _remember_aad(row.id)) if remember else None
            )
        for field, value in changes.items():
            setattr(row, field, value)
        await session.flush()
        read = _to_read(row, actor)
    logger.info(
        "sales.client_updated",
        client_id=str(client_id),
        fields=sorted(data.model_fields_set),
        **acting(actor),
    )
    return read


async def load_client(session: AsyncSession, client_id: uuid.UUID) -> SalesClient:
    row = await session.get(SalesClient, client_id)
    if row is None:
        raise not_found("Client")
    return row


async def get_client(actor: SalesActor, client_id: uuid.UUID) -> ClientRead:
    await sales_config(actor)
    async with session_scope() as session:
        return _to_read(await load_client(session, client_id), actor)


async def list_clients(actor: SalesActor) -> list[ClientRead]:
    await sales_config(actor)
    async with session_scope() as session:
        rows = await session.scalars(
            select(SalesClient).order_by(SalesClient.name).limit(_LIST_LIMIT)
        )
        return [_to_read(row, actor) for row in rows]


async def add_contact(actor: SalesActor, client_id: uuid.UUID, data: ContactInput) -> ContactRead:
    await sales_config(actor)
    require_any_edit(actor)
    async with session_scope() as session:
        await load_client(session, client_id)
        row = SalesContact(client_id=client_id, **data.model_dump())
        session.add(row)
        await session.flush()
        read = ContactRead.model_validate(row)
    logger.info(
        "sales.contact_added",
        client_id=str(client_id),
        contact_id=str(read.id),
        **acting(actor),
    )
    return read


async def update_contact(
    actor: SalesActor, contact_id: uuid.UUID, data: ContactInput
) -> ContactRead:
    """Заменить данные контакта целиком (форма карточки отправляет все поля)."""
    await sales_config(actor)
    require_any_edit(actor)
    async with session_scope() as session:
        row = await session.get(SalesContact, contact_id)
        if row is None:
            raise not_found("Contact")
        for field, value in data.model_dump().items():
            setattr(row, field, value)
        await session.flush()
        read = ContactRead.model_validate(row)
    logger.info("sales.contact_updated", contact_id=str(contact_id), **acting(actor))
    return read


async def list_contacts(actor: SalesActor, client_id: uuid.UUID) -> list[ContactRead]:
    await sales_config(actor)
    async with session_scope() as session:
        await load_client(session, client_id)
        rows = await session.scalars(
            select(SalesContact)
            .where(SalesContact.client_id == client_id)
            .order_by(SalesContact.full_name)
        )
        return [ContactRead.model_validate(row) for row in rows]


async def add_agreement(
    actor: SalesActor, client_id: uuid.UUID, data: AgreementInput
) -> AgreementRead:
    """Условия договора на период; тарифы хранятся строкой суммы — без потери копеек."""
    await sales_config(actor)
    require_any_edit(actor)
    values = data.model_dump(exclude={"rates"})
    rates = [{"room_type": r.room_type, "rate": str(r.rate)} for r in data.rates]
    async with session_scope() as session:
        await load_client(session, client_id)
        row = SalesAgreement(client_id=client_id, rates=rates, **values)
        session.add(row)
        await session.flush()
        read = AgreementRead.model_validate(row)
    logger.info(
        "sales.agreement_added",
        client_id=str(client_id),
        agreement_id=str(read.id),
        rates=len(rates),
        **acting(actor),
    )
    return read


async def list_agreements(actor: SalesActor, client_id: uuid.UUID) -> list[AgreementRead]:
    await sales_config(actor)
    async with session_scope() as session:
        await load_client(session, client_id)
        rows = await session.scalars(
            select(SalesAgreement)
            .where(SalesAgreement.client_id == client_id)
            .order_by(SalesAgreement.valid_from.desc())
        )
        return [AgreementRead.model_validate(row) for row in rows]
