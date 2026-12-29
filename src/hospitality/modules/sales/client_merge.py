"""«Объединить клиентов» — две карточки одной компании (spec 0098 §7, Н-4, #1602).

К остающемуся переходят контакты, договоры, реквизиты (когда своих нет), задачи и запросы во
всех ролях сделки — заказчик, плательщик, получатель; журнал прежних объединений тоже. Пустые
поля карточки (БИН/ИИН, сегмент, источник, ответственный) берутся у второй, «Что помнить»
складывается из обеих. Вторая карточка удаляется, когда у неё ничего не осталось: что делать
с каждой таблицей, где есть ссылка на клиента, — `CLIENT_MOVED`, и тест сверяет его с
метаданными (урок #1641). В журнал `sales_merges` — id и числа, без названия: у частного
заказчика оно ПД.

Клиенты общие для отделов: объединяет ведущий любой отдел (`work`); разные БИН/ИИН —
только руководитель (`assign` хоть в одном отделе, иначе 006). Обезличенная карточка и разные
реквизиты у обеих — ERR-SALES-010: какие реквизиты верны, решает человек, правкой карточки.
"""

from __future__ import annotations

import uuid
from typing import Any, Final, cast

from sqlalchemy import ColumnElement, delete, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    acting,
    forbidden,
    lock_row,
    merge_refused,
    require_any,
    require_any_edit,
    sales_config,
)
from hospitality.modules.sales.client_models import (
    CLIENTS_TABLE,
    REMEMBER_COLUMN,
    SalesAgreement,
    SalesClient,
    SalesClientRequisites,
    SalesContact,
)
from hospitality.modules.sales.clients import load_client
from hospitality.modules.sales.models import SalesInquiry
from hospitality.modules.sales.schemas import SalesActor
from hospitality.modules.sales.task_models import SalesTask
from hospitality.modules.sales.timeline_models import MergeKind, SalesMerge
from hospitality.modules.sales.timeline_schemas import MergeResult
from hospitality.platform.field_encryption import decrypt_field, encrypt_field, field_aad
from hospitality.platform.sales_access import SalesDepartment, SalesPermission
from hospitality.shared.db import session_scope
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

# Таблица со ссылкой на клиента → что с её строками делает объединение клиентов.
CLIENT_MOVED: Final[dict[str, str]] = {
    "sales_contacts": "контактные лица",
    "sales_agreements": "условия договора",
    "sales_client_requisites": "реквизиты — когда у остающегося их нет; одинаковые — свои",
    "sales_tasks": "задачи по клиенту",
    "sales_inquiries": "запросы — во всех трёх ролях сделки",
    "sales_merges": "прежние объединения во вторую карточку",
}
_REQUISITE_FIELDS: Final = ("legal_address", "iik", "bik", "bank_name", "onec_counterparty_code")
_FILLED: Final = ("bin_iin", "segment_key", "source_key", "manager_user_id")
_ROLES: Final = ("client_id", "payer_client_id", "recipient_client_id")


async def _update(
    session: AsyncSession, model: Any, *where: ColumnElement[bool], **values: Any
) -> int:
    result = await session.execute(update(model).where(*where).values(**values))
    return cast("CursorResult[Any]", result).rowcount or 0


def _remember_aad(client_id: uuid.UUID) -> str:
    return field_aad(current_tenant_id(), CLIENTS_TABLE, client_id, REMEMBER_COLUMN)


def _remember(row: SalesClient) -> str | None:
    if row.remember_ciphertext is None:
        return None
    return decrypt_field(row.remember_ciphertext, _remember_aad(row.id))


def _same_requisites(one: SalesClientRequisites, other: SalesClientRequisites) -> bool:
    def norm(row: SalesClientRequisites, field: str) -> str:
        return " ".join(str(getattr(row, field) or "").split()).lower()

    return all(norm(one, field) == norm(other, field) for field in _REQUISITE_FIELDS)


async def _requisites(session: AsyncSession, kept: SalesClient, merged: SalesClient) -> int:
    """Реквизиты второй карточки — остающейся, если своих нет; одинаковые — свои остаются,
    проверку бухгалтера второй берут, если своей нет; разные — 010."""
    rows = {
        row.client_id: row
        for row in await session.scalars(
            select(SalesClientRequisites).where(
                SalesClientRequisites.client_id.in_([kept.id, merged.id])
            )
        )
    }
    theirs = rows.get(merged.id)
    if theirs is None:
        return 0
    mine = rows.get(kept.id)
    if mine is None:
        theirs.client_id = kept.id
        return 1
    if not _same_requisites(mine, theirs):
        raise merge_refused("Both clients have different requisites")
    if mine.verified_at is None and theirs.verified_at is not None:
        mine.verified_at, mine.verified_by_user_id = theirs.verified_at, theirs.verified_by_user_id
    await session.delete(theirs)
    return 0


def _fill(kept: SalesClient, merged: SalesClient) -> None:
    for field in _FILLED:
        if getattr(kept, field) is None and getattr(merged, field) is not None:
            setattr(kept, field, getattr(merged, field))
    notes = [text for text in (_remember(kept), _remember(merged)) if text]
    kept.remember_ciphertext = (
        encrypt_field("\n\n".join(notes), _remember_aad(kept.id)) if notes else None
    )


async def _move(session: AsyncSession, kept: SalesClient, merged: SalesClient) -> dict[str, int]:
    moved = {
        "sales_contacts": await _update(
            session, SalesContact, SalesContact.client_id == merged.id, client_id=kept.id
        ),
        "sales_agreements": await _update(
            session, SalesAgreement, SalesAgreement.client_id == merged.id, client_id=kept.id
        ),
        "sales_tasks": await _update(
            session, SalesTask, SalesTask.client_id == merged.id, client_id=kept.id
        ),
        "sales_merges": await _update(
            session, SalesMerge, SalesMerge.kept_client_id == merged.id, kept_client_id=kept.id
        ),
        "sales_client_requisites": await _requisites(session, kept, merged),
        "sales_inquiries": 0,
    }
    for role in _ROLES:
        column = getattr(SalesInquiry, role)
        moved["sales_inquiries"] += await _update(
            session, SalesInquiry, column == merged.id, **{role: kept.id}
        )
    return {table: count for table, count in moved.items() if count}


def _require_head(actor: SalesActor) -> None:
    """Разные БИН/ИИН — решение руководителя: `assign` хоть в одном отделе."""
    if not any(actor.can(SalesPermission.ASSIGN, d) for d in SalesDepartment):
        raise forbidden("Merging clients with different BIN/IIN needs a department head")


async def merge_clients(actor: SalesActor, kept_id: uuid.UUID, merged_id: uuid.UUID) -> MergeResult:
    """«Объединить клиентов»: всё второй карточки — в `kept_id`, вторая удаляется."""
    await sales_config(actor)
    require_any_edit(actor)
    if kept_id == merged_id:
        raise merge_refused("A client is not merged with itself")
    async with session_scope() as session:
        for key in sorted((kept_id, merged_id)):
            await lock_row(session, SalesClient.id, key)
        kept = await load_client(session, kept_id)
        done = await session.scalar(
            select(SalesMerge).where(
                SalesMerge.kept_client_id == kept_id, SalesMerge.merged_client_id == merged_id
            )
        )
        if done is not None:  # повтор: вторая карточка уже удалена этим объединением (P-8)
            return MergeResult(kept_id=kept_id, merged_id=merged_id, moved=dict(done.moved))
        merged = await load_client(session, merged_id)
        if kept.anonymized_at is not None or merged.anonymized_at is not None:
            raise merge_refused("An anonymized client is not merged")
        if kept.bin_iin and merged.bin_iin and kept.bin_iin != merged.bin_iin:
            _require_head(actor)
        moved = await _move(session, kept, merged)
        _fill(kept, merged)
        behalf = require_any(actor, SalesPermission.WORK)
        session.add(
            SalesMerge(
                kind=MergeKind.CLIENT,
                kept_client_id=kept.id,
                merged_client_id=merged.id,
                moved=moved,
                by_user_id=actor.user_id,
                on_behalf_of_user_id=behalf,
            )
        )
        await session.flush()
        await session.execute(delete(SalesClient).where(SalesClient.id == merged.id))
    logger.info(
        "sales.clients_merged",
        kept_client_id=str(kept_id),
        merged_client_id=str(merged_id),
        moved=moved,
        **acting(actor),
    )
    return MergeResult(kept_id=kept_id, merged_id=merged_id, moved=moved)
