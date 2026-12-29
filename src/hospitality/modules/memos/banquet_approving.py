"""«Стандарты банкетов»: предложить версию и «Утвердить» (spec 0117 §6, #1897).

Предлагает тот, кто ведёт банкеты, или менеджер; действует версия с «Утвердить» того, кого назвала
настройка (`MemoBanquetSettings.standard_approver_id`, обычно генеральный менеджер), — с
подтверждением, тем же окном `platform/staff_confirm`, что подпись; образца не нужно. Утверждается
только последняя предложенная: пока её читали, предложили другую — ERR-MEMO-002.

В логах — id, вид и номер версии; без чисел.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.access import invalid_input, not_found, wrong_state
from hospitality.modules.memos.banquet_models import MemoBanquetStandard
from hospitality.modules.memos.banquet_schemas import BanquetRules, StandardState
from hospitality.modules.memos.banquet_standards import (
    STANDARD_RULES,
    can_approve,
    can_propose,
    seal_approval,
    standard_subject,
    standard_versions,
    version_state,
)
from hospitality.modules.memos.schemas import PasskeyAnswer, PasswordAnswer
from hospitality.modules.memos.signing import confirm_answer
from hospitality.platform.config import hold_tenant_config
from hospitality.platform.memo_routes_config import MemoRouteKind
from hospitality.platform.staff_confirm import ConfirmationRequest, begin_confirmation
from hospitality.platform.staff_job_titles import signer_identity
from hospitality.shared.db import session_scope
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)


async def propose_standard(staff: StaffContext, rules: BanquetRules) -> uuid.UUID:
    """Новая версия — ждёт утверждения и до него ничего не меняет. Те же числа, что у последней, —
    `unchanged`. Двое предложили разом — второй ERR-MEMO-002: номер версии занят."""
    async with session_scope() as session:
        config = await hold_tenant_config(session, staff.tenant_id)
        if not can_propose(staff, config):
            raise not_found()
        rows = (await standard_versions(session)).get(rules.kind, [])
        if rows and STANDARD_RULES.validate_python(rows[0].rules) == rules:
            raise invalid_input("rules", "unchanged")
        row = MemoBanquetStandard(
            id=uuid.uuid4(),
            tenant_id=staff.tenant_id,
            kind=rules.kind.value,
            version=rows[0].version + 1 if rows else 1,
            rules=rules.model_dump(mode="json"),
            proposed_by_id=staff.user_id,
        )
        session.add(row)
        try:
            await session.flush()
        except IntegrityError:
            raise wrong_state() from None
    logger.info(
        "memo_banquet_standard_proposed",
        standard_id=str(row.id),
        kind=row.kind,
        version=row.version,
    )
    return row.id


async def _to_approve(
    session: AsyncSession, staff: StaffContext, standard_id: uuid.UUID, *, lock: bool = False
) -> MemoBanquetStandard:
    """Версия, которую он вправе утвердить сейчас: ждущая. Не его дело или её нет — ERR-MEMO-001,
    уже утверждена или заменена — ERR-MEMO-002."""
    config = await hold_tenant_config(session, staff.tenant_id)
    row = await session.get(MemoBanquetStandard, standard_id)
    if row is None or not can_approve(staff, config):
        raise not_found()
    rows = (await standard_versions(session, lock=lock))[MemoRouteKind(row.kind)]
    if version_state(rows, row) is not StandardState.PENDING:
        raise wrong_state()
    return row


async def begin_standard_approval(
    staff: StaffContext, standard_id: uuid.UUID
) -> ConfirmationRequest:
    """«Утвердить»: открыть окно подтверждения — право и состояние до вызова."""
    async with session_scope() as session:
        confirmed = standard_subject(await _to_approve(session, staff, standard_id))
    return await begin_confirmation(staff, confirmed)


async def complete_standard_approval(
    staff: StaffContext, standard_id: uuid.UUID, answer: PasskeyAnswer | PasswordAnswer
) -> None:
    """Принять подтверждение: с этой минуты считают по этой версии. Отказ подтверждения —
    ERR-AUTH-017 (ERR-AUTH-006 — бюджет пароля); версию за это время заменили — ERR-MEMO-002."""
    async with session_scope() as session:
        confirmed = standard_subject(await _to_approve(session, staff, standard_id))
    proof = await confirm_answer(staff, confirmed, answer)
    async with session_scope() as session:
        row = await _to_approve(session, staff, standard_id, lock=True)
        if standard_subject(row) != confirmed:
            raise wrong_state()
        _, job_title = await signer_identity(session, staff.user_id, staff.tenant_id)
        row.approved_at = proof.confirmed_at
        row.approved_by_id = staff.user_id
        row.approver_job_title = job_title
        row.method = proof.method.value
        row.proof_ciphertext = seal_approval(row, proof)
    logger.info(
        "memo_banquet_standard_approved",
        standard_id=str(standard_id),
        kind=row.kind,
        version=row.version,
        method=proof.method.value,
    )
