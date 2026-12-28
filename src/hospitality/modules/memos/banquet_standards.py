"""Стандарты банкетов (spec 0117 §6, #1897): какая версия действует, что о каждой показать и чем
подтверждено её утверждение. Предложить и утвердить — `banquet_approving.py`.

Действует последняя утверждённая; прежние остаются как были, отправленные записки несут номер
своей. Видят стандарты тот, кто ведёт банкеты, менеджер и тот, кто утверждает: ставки приглашённых
посторонним не показывают.
"""

from __future__ import annotations

import json
import uuid
from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pydantic import TypeAdapter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.access import not_found
from hospitality.modules.memos.banquet_models import MemoBanquetStandard
from hospitality.modules.memos.banquet_schemas import (
    BanquetRules,
    StandardRead,
    StandardsRead,
    StandardState,
)
from hospitality.modules.memos.codec import (
    ACTION_STANDARD,
    SEALED_SUBJECT,
    open_row,
    seal_row,
)
from hospitality.modules.memos.proofs import proof_fields, proof_keys
from hospitality.platform.memo_routes_config import BANQUET_KINDS, MemoRouteKind
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_confirm import (
    ConfirmationProof,
    ConfirmationSubject,
    ProofStatus,
    content_sha256,
)
from hospitality.shared.db import session_scope
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.config import TenantConfig
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

STANDARD_RULES: TypeAdapter[BanquetRules] = TypeAdapter(BanquetRules)


@dataclass(frozen=True)
class ActiveStandard:
    """Действующая версия вида: номер и правила."""

    version: int
    rules: BanquetRules


def can_propose(staff: StaffContext, config: TenantConfig) -> bool:
    """Предлагает версию тот, кто ведёт банкеты, или менеджер отеля."""
    return staff.role_key is StaffRole.MANAGER or staff.user_id in config.memo_banquets.author_ids


def can_approve(staff: StaffContext, config: TenantConfig) -> bool:
    return staff.user_id == config.memo_banquets.standard_approver_id


def sees_standards(staff: StaffContext, config: TenantConfig) -> bool:
    return can_propose(staff, config) or can_approve(staff, config)


async def standard_versions(
    session: AsyncSession, *, lock: bool = False
) -> dict[MemoRouteKind, list[MemoBanquetStandard]]:
    """Все версии видов, свежие сверху."""
    query = select(MemoBanquetStandard).order_by(MemoBanquetStandard.version.desc())
    if lock:  # populate_existing: ждали чужое «Утвердить» — прочитать, что получилось
        query = query.with_for_update().execution_options(populate_existing=True)
    found: defaultdict[MemoRouteKind, list[MemoBanquetStandard]] = defaultdict(list)
    for row in await session.scalars(query):
        found[MemoRouteKind(row.kind)].append(row)
    return found


def active_version(rows: list[MemoBanquetStandard]) -> MemoBanquetStandard | None:
    return next((row for row in rows if row.approved_at is not None), None)


def version_state(rows: list[MemoBanquetStandard], row: MemoBanquetStandard) -> StandardState:
    if row is active_version(rows):
        return StandardState.ACTIVE
    # Ждёт утверждения только последняя: предложенная до неё уже заменена.
    return StandardState.PENDING if row is rows[0] else StandardState.PAST


async def active_standards(session: AsyncSession) -> dict[MemoRouteKind, ActiveStandard]:
    """Действующие стандарты — последние утверждённые; у вида без утверждённой версии их нет."""
    found = {}
    for kind, rows in (await standard_versions(session)).items():
        row = active_version(rows)
        if row is not None:
            rules = STANDARD_RULES.validate_python(row.rules)
            found[kind] = ActiveStandard(version=row.version, rules=rules)
    return found


def standard_subject(row: MemoBanquetStandard) -> ConfirmationSubject:
    """Что утверждается: вид, номер версии и её числа."""
    rules = json.dumps(row.rules, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return ConfirmationSubject(
        tenant_id=row.tenant_id,
        record_id=row.id,
        action=ACTION_STANDARD,
        content_sha256=content_sha256(row.kind, str(row.version), rules),
    )


def seal_approval(row: MemoBanquetStandard, proof: ConfirmationProof) -> bytes:
    """Доказательство с подтверждённым предметом (sec#35): у пароля оно к числам не привязано."""
    payload = {
        **proof.model_dump(mode="json"),
        SEALED_SUBJECT: standard_subject(row).model_dump(mode="json"),
    }
    return seal_row(
        row.tenant_id,
        MemoBanquetStandard.__tablename__,
        row.id,
        "proof_ciphertext",
        json.dumps(payload, ensure_ascii=False),
    )


def _open_proof(row: MemoBanquetStandard) -> tuple[ConfirmationProof, ConfirmationSubject] | None:
    if row.proof_ciphertext is None:
        return None
    raw = open_row(
        row.tenant_id,
        MemoBanquetStandard.__tablename__,
        row.id,
        "proof_ciphertext",
        row.proof_ciphertext,
    )
    sealed = ConfirmationSubject.model_validate(json.loads(raw)[SEALED_SUBJECT])
    return ConfirmationProof.model_validate_json(raw), sealed


async def _checked(
    rows: list[MemoBanquetStandard],
) -> dict[uuid.UUID, object]:
    """Сходится ли утверждение каждой версии с её нынешними числами."""
    opened = {row.id: _open_proof(row) for row in rows}
    keys = await proof_keys(found[0] for found in opened.values() if found is not None)
    checked: dict[uuid.UUID, object] = {}
    for row in rows:
        found = opened[row.id]
        if found is None or row.approved_by_id is None:
            continue
        stored, sealed = found
        fields = await proof_fields(standard_subject(row), stored, row.approved_by_id, keys)
        checked[row.id] = fields["proof_status"]
        if sealed != standard_subject(row):
            logger.warning("memo_banquet_standard_changed", standard_id=str(row.id))
            checked[row.id] = ProofStatus.MISMATCH
    return checked


async def list_standards(staff: StaffContext, config: TenantConfig) -> StandardsRead:
    """Стандарты трёх записок с прежними версиями — тому, кто предлагает или утверждает; иначе
    ERR-MEMO-001: ставки приглашённых посторонний не видит."""
    if not sees_standards(staff, config):
        raise not_found()
    async with session_scope() as session:
        versions = await standard_versions(session)
    checked = await _checked([row for rows in versions.values() for row in rows])
    return StandardsRead(
        standards={
            kind: [
                StandardRead.model_validate(
                    {
                        "id": row.id,
                        "version": row.version,
                        "rules": row.rules,
                        "state": version_state(versions[kind], row),
                        "proposed_by_id": row.proposed_by_id,
                        "proposed_at": row.proposed_at,
                        "approved_by_id": row.approved_by_id,
                        "approver_job_title": row.approver_job_title,
                        "approved_at": row.approved_at,
                        "method": row.method,
                        "proof_status": checked.get(row.id),
                    }
                )
                for row in versions.get(kind, [])
            ]
            for kind in BANQUET_KINDS
        },
        can_propose=can_propose(staff, config),
        can_approve=can_approve(staff, config),
    )
