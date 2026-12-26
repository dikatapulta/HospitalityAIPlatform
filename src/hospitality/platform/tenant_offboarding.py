"""Оффбординг отеля — доля ядра (spec 0113 §2): сколько данных у отеля и удаление их всех.

Ядро владеет реестром отелей, учётками и хранилищем, поэтому удаление — здесь, а выгрузку и
вопрос оператору собирает команда `tools/offboard_tenant.py`. Порядок удаления (§2.3):

1. файлы отеля — `FileStoragePort.delete_tenant`, весь его префикс, бесхозный шифртекст тоже;
2. одной транзакцией — строка `tenants` (каскад уносит все таблицы с `tenant_id`, перечень —
   `offboarding_inventory.py`) и учётки, у которых все членства были в этом отеле;
3. ещё раз файлы — загрузка, успевшая проскочить между шагами 1 и 2;
4. проверка: ни строки отеля ни в одной таблице перечня, ни файла по описи, ни строки
   `tenants`; иначе `ERR-PLATFORM-014` и исключение.

Файлы первыми — как у ретеншна (`files.delete_expired_files`): упади транзакция, отель на месте
и повтор команды доделает (P-8); обратный порядок оставил бы файлы без отеля, то есть навсегда.
Каскад идёт мимо RLS (проверки внешних ключей Postgres делает владелец таблиц), но берёт ровно
строки с этим `tenant_id`. В логах — `tenant_id` и счётчики, имён и названия отеля нет.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from sqlalchemy import Select, column, delete, exists, func, select, table
from sqlalchemy.orm import aliased

from hospitality.platform.file_content import FilePurpose
from hospitality.platform.files import UploadedFile
from hospitality.platform.models import Tenant, TenantMembership, User
from hospitality.platform.offboarding_inventory import HOTEL_TABLE_GROUPS, HOTEL_TABLES
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.file_storage import get_file_storage
from hospitality.shared.tenancy import tenant_context

logger = get_logger(module=__name__)

ERR_OFFBOARDING_INCOMPLETE: Final = "ERR-PLATFORM-014"


class OffboardingIncompleteError(Exception):
    """После удаления у отеля что-то осталось (§2.3 п. 4) — текст называет что."""


@dataclass(frozen=True)
class HotelRef:
    """Отель, найденный по коду: id для работы, код и название — для глаз оператора."""

    id: uuid.UUID
    slug: str
    name: str


@dataclass(frozen=True)
class HotelData:
    """Сколько у отеля данных (§2.2): строк в каждой таблице перечня, файлов по описи, учёток."""

    rows: Mapping[str, int]
    files: Mapping[FilePurpose, int]
    accounts_to_delete: int
    accounts_kept: int

    @property
    def total_rows(self) -> int:
        return sum(self.rows.values())

    @property
    def total_files(self) -> int:
        return sum(self.files.values())

    def by_group(self) -> list[tuple[str, int]]:
        """Строки по группам перечня, в его порядке; пустые группы — тоже (сухой прогон)."""
        return [
            (group, sum(self.rows.get(name, 0) for name in tables))
            for group, tables in HOTEL_TABLE_GROUPS
        ]


@dataclass(frozen=True)
class HotelErasure:
    """Итог удаления: что было до него, сколько объектов хранилища и учёток удалено, когда."""

    before: HotelData
    objects_deleted: int
    accounts_deleted: int
    erased_at: datetime


async def find_hotel(slug: str) -> HotelRef | None:
    """Отель по коду (slug) или `None`."""
    async with platform_session_scope() as session:
        row = (
            await session.execute(
                select(Tenant.id, Tenant.slug, Tenant.name).where(Tenant.slug == slug)
            )
        ).one_or_none()
    return None if row is None else HotelRef(id=row.id, slug=row.slug, name=row.name)


def _accounts_to_delete(tenant_id: uuid.UUID) -> Select[uuid.UUID]:
    """Учётки с членством здесь и ни в одном другом отеле, кроме суперадмина (§2.2)."""
    other = aliased(TenantMembership)
    elsewhere = exists().where(other.user_id == User.id, other.tenant_id != tenant_id)
    return (
        select(User.id)
        .join(TenantMembership, TenantMembership.user_id == User.id)
        .where(
            TenantMembership.tenant_id == tenant_id,
            User.is_platform_admin.is_(False),
            ~elsewhere,
        )
        .distinct()
    )


async def count_hotel_data(tenant_id: uuid.UUID) -> HotelData:
    """Строки отеля по таблицам перечня, файлы по описи, учётки к удалению и остающиеся.

    Таблицы читаются в контексте отеля с явным условием на `tenant_id`: у RLS-таблиц его
    добавляет политика, а `tenant_memberships` и `staff_invites` политики не имеют (ADR-008 §6).
    """
    rows: dict[str, int] = {}
    with tenant_context(tenant_id):
        async with session_scope() as session:
            for name in HOTEL_TABLES:
                rows[name] = (
                    await session.scalar(
                        select(func.count())
                        .select_from(table(name, column("tenant_id")))
                        .where(column("tenant_id") == tenant_id)
                    )
                ) or 0
            files = {
                FilePurpose(purpose): count
                for purpose, count in await session.execute(
                    select(UploadedFile.purpose, func.count()).group_by(UploadedFile.purpose)
                )
            }
    async with platform_session_scope() as session:
        doomed = len(list(await session.scalars(_accounts_to_delete(tenant_id))))
        members = (
            await session.scalar(
                select(func.count(func.distinct(TenantMembership.user_id))).where(
                    TenantMembership.tenant_id == tenant_id
                )
            )
        ) or 0
    return HotelData(
        rows=rows, files=files, accounts_to_delete=doomed, accounts_kept=members - doomed
    )


async def erase_hotel(tenant_id: uuid.UUID) -> HotelErasure:
    """Удалить все данные отеля (§2.3); необратимо. Вопрос оператору — до вызова, у команды."""
    before = await count_hotel_data(tenant_id)
    storage = get_file_storage()
    objects = await storage.delete_tenant(tenant_id)
    async with platform_session_scope() as session:
        doomed = list(await session.scalars(_accounts_to_delete(tenant_id)))
        await session.execute(delete(Tenant).where(Tenant.id == tenant_id))
        if doomed:
            await session.execute(delete(User).where(User.id.in_(doomed)))
    objects += await storage.delete_tenant(tenant_id)
    await _verify_erased(tenant_id, doomed)
    logger.info(
        "tenant_offboarding_erased",
        offboarded_tenant_id=str(tenant_id),
        rows=before.total_rows,
        files=before.total_files,
        objects_deleted=objects,
        accounts_deleted=len(doomed),
        accounts_kept=before.accounts_kept,
    )
    return HotelErasure(
        before=before, objects_deleted=objects, accounts_deleted=len(doomed), erased_at=utc_now()
    )


async def _verify_erased(tenant_id: uuid.UUID, user_ids: Collection[uuid.UUID]) -> None:
    after = await count_hotel_data(tenant_id)
    async with platform_session_scope() as session:
        tenant_left = await session.scalar(select(exists().where(Tenant.id == tenant_id)))
        users_left = (
            await session.scalar(select(func.count(User.id)).where(User.id.in_(user_ids)))
            if user_ids
            else 0
        )
    left = [f"{name}: {count}" for name, count in after.rows.items() if count]
    left += [f"файлы {purpose.value}: {count}" for purpose, count in after.files.items() if count]
    if tenant_left:
        left.append("строка tenants")
    if users_left:
        left.append(f"учётки: {users_left}")
    if left:
        logger.error(
            "tenant_offboarding_incomplete",
            error_code=ERR_OFFBOARDING_INCOMPLETE,
            offboarded_tenant_id=str(tenant_id),
            left=left,
        )
        raise OffboardingIncompleteError(
            f"После удаления остались данные отеля ({ERR_OFFBOARDING_INCOMPLETE}): "
            + "; ".join(left)
        )
