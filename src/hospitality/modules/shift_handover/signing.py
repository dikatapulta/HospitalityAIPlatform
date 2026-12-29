"""Подписи смены (spec 0103 §6, ADR-034 §5, #1564): «Ждут моей подписи», подпись в своей
сессии ключом устройства или паролем и закрытие передачи.

Каждый из состава подписывает в собственной сессии — со своего телефона — действующим
подтверждением `platform/staff_confirm`, как исправление после закрытия: предмет — отель,
редакция, действие и хэш. Сдающий подписывает `handover_hand_over` над хэшем редакции,
принимающий — `handover_accept` над хэшем редакции вместе с замечанием («Принять
с замечанием», до 300 знаков). Хэш — тот, что записан при фиксации (`content_sha256`), а не
пересчёт: когда в снимок войдут хвосты (#1562), прежние подписи останутся верными.

Подписант называет номер редакции, которую видел: под подпись стоит другая — ERR-HANDOVER-002.
`complete_signature` под замком передачи проверяет всё снова и пишет подпись (только вставка);
подписали хотя бы один сдающий и один принимающий — передача `closed`. Отзыва подписи нет:
до закрытия — «Исправить» (§4). Поздняя подпись объявленного ложится к той же редакции.

`shown_target` и `write_signature` — общие с подписью паролем на общем экране
(`colleague.py`, #1565): подписант там не вошедший, остальное — то же самое.
"""

from __future__ import annotations

import json
import uuid
from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from sqlalchemy import select

from hospitality.modules.shift_handover.access import Desk, load_desk
from hospitality.modules.shift_handover.blank import clean_text
from hospitality.modules.shift_handover.correction import confirm_answer
from hospitality.modules.shift_handover.errors import bad_value, not_found, wrong_state
from hospitality.modules.shift_handover.models import (
    HandoverRevision,
    HandoverStatus,
    ShiftHandover,
)
from hospitality.modules.shift_handover.roster import eligible_signers
from hospitality.modules.shift_handover.schemas import HandoverRead, PasskeyAnswer, PasswordAnswer
from hospitality.modules.shift_handover.signature_models import (
    HandoverSignature,
    SignatureMethod,
    SignatureSide,
)
from hospitality.modules.shift_handover.signature_reading import (
    SIGNABLE,
    roster_read,
    signable_revision,
    signature_aad,
    signature_rows,
)
from hospitality.modules.shift_handover.signature_schemas import (
    MAX_REMARK_CHARS,
    AwaitingSignature,
    SignerOption,
)
from hospitality.modules.shift_handover.store import locked, read_in_session
from hospitality.platform.field_encryption import encrypt_field
from hospitality.platform.staff_confirm import (
    ConfirmationProof,
    ConfirmationRequest,
    ConfirmationSubject,
    begin_confirmation,
    content_sha256,
)
from hospitality.platform.staff_job_titles import signer_identity
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_shift_handover
from hospitality.shared.pii import mask_payment_card_numbers
from hospitality.shared.tenancy import current_tenant_id

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

ACTION_HAND_OVER: Final = "handover_hand_over"
ACTION_ACCEPT: Final = "handover_accept"
AWAITING_LIMIT: Final = 62  # месяц при двух сменах в сутки, как список прошлых смен


def signed_sha(revision_sha: str, side: SignatureSide, remark: str) -> str:
    """Что подписывается: у сдающего — хэш редакции, у принимающего — вместе с замечанием."""
    if side is SignatureSide.OUT:
        return revision_sha
    return content_sha256(revision_sha, remark)


def _remark(remark: str) -> str:
    """Замечание принимающего: номер карты в нём не хранится (NG-3) — маска до хэша."""
    return mask_payment_card_numbers(clean_text(remark, MAX_REMARK_CHARS))


@dataclass(frozen=True)
class SigningTarget:
    """Что подписывает этот сотрудник: редакция, его сторона, замечание и предмет."""

    signer_user_id: uuid.UUID
    revision: HandoverRevision
    side: SignatureSide
    remark: str
    subject: ConfirmationSubject


async def signing_desk(staff: StaffContext) -> Desk:
    desk = await load_desk(staff)
    if not desk.config.signatures_enabled:
        raise not_found()
    return desk


async def _target(
    session: AsyncSession,
    signer_user_id: uuid.UUID,
    handover: ShiftHandover,
    shown_revision: int,
    remark: str,
) -> SigningTarget:
    """Редакция под подпись этого сотрудника. Подписывать нечего (черновик после «Исправить»,
    передана на бумаге), редакция другая или подпись уже стоит — ERR-HANDOVER-002; не в
    составе — ERR-HANDOVER-001; замечание сдающего — ERR-HANDOVER-004 (`remark`)."""
    revision = await signable_revision(session, handover)
    if revision is None or revision.content_sha256 is None:
        raise wrong_state()
    roster = roster_read(revision)
    side = roster.side_of(signer_user_id) if roster is not None else None
    if side is None:
        raise not_found()
    if revision.number != shown_revision:
        raise wrong_state()
    if await session.scalar(
        select(HandoverSignature.id).where(
            HandoverSignature.revision_id == revision.id,
            HandoverSignature.signer_user_id == signer_user_id,
        )
    ):
        raise wrong_state()
    if side is SignatureSide.OUT and remark:
        raise bad_value("remark")
    action = ACTION_HAND_OVER if side is SignatureSide.OUT else ACTION_ACCEPT
    subject = ConfirmationSubject(
        tenant_id=handover.tenant_id,
        record_id=revision.id,
        action=action,
        content_sha256=signed_sha(revision.content_sha256, side, remark),
        shared_screen=True,
    )
    return SigningTarget(
        signer_user_id=signer_user_id, revision=revision, side=side, remark=remark, subject=subject
    )


async def shown_target(
    signer_user_id: uuid.UUID, handover_id: uuid.UUID, revision: int, remark: str
) -> SigningTarget:
    """Что подпишет сотрудник под редакцией, которую видел; отказы — `_target`."""
    text = _remark(remark)
    async with session_scope() as session:
        handover = await session.get(ShiftHandover, handover_id)
        if handover is None:
            raise not_found()
        return await _target(session, signer_user_id, handover, revision, text)


async def begin_signature(
    staff: StaffContext, handover_id: uuid.UUID, revision: int, remark: str = ""
) -> ConfirmationRequest:
    """Окно подтверждения подписи редакции `revision`, которую подписант видел."""
    await signing_desk(staff)
    target = await shown_target(staff.user_id, handover_id, revision, remark)
    return await begin_confirmation(staff, target.subject)


async def complete_signature(
    staff: StaffContext,
    handover_id: uuid.UUID,
    revision: int,
    remark: str,
    answer: PasskeyAnswer | PasswordAnswer,
) -> HandoverRead:
    """Принять подтверждение и записать подпись; отказ подтверждения — ERR-AUTH-017 (бюджет
    пароля — ERR-AUTH-006); редакцию за это время исправили — ERR-HANDOVER-002."""
    desk = await signing_desk(staff)
    shown = await shown_target(staff.user_id, handover_id, revision, remark)
    proof = await confirm_answer(staff, shown.subject, answer)
    return await write_signature(staff, desk, handover_id, shown, proof)


async def write_signature(
    staff: StaffContext,
    desk: Desk,
    handover_id: uuid.UUID,
    shown: SigningTarget,
    proof: ConfirmationProof,
) -> HandoverRead:
    """Записать подтверждённую подпись под замком передачи; `staff` — чья сессия, подписант —
    `shown.signer_user_id`. Редакцию за это время исправили — ERR-HANDOVER-002."""
    signer_user_id, text = shown.signer_user_id, shown.remark
    async with session_scope() as session:
        handover = await locked(session, handover_id)
        target = await _target(session, signer_user_id, handover, shown.revision.number, text)
        if target.revision.id != shown.revision.id:
            raise wrong_state()
        name, job_title = await signer_identity(session, signer_user_id, staff.tenant_id)
        signature = HandoverSignature(
            id=uuid.uuid4(),
            tenant_id=current_tenant_id(),
            revision_id=target.revision.id,
            side=target.side,
            signer_user_id=signer_user_id,
            method=SignatureMethod(proof.method.value),
            content_sha256=target.subject.content_sha256,
            session_user_id=staff.user_id,
            signed_at=utc_now(),
        )
        signature.signer_ciphertext = encrypt_field(
            json.dumps({"name": name, "job_title": job_title}, ensure_ascii=False),
            signature_aad(signature, "signer_ciphertext"),
        )
        signature.proof_ciphertext = encrypt_field(
            proof.model_dump_json(), signature_aad(signature, "proof_ciphertext")
        )
        if text:
            signature.remark_ciphertext = encrypt_field(
                text, signature_aad(signature, "remark_ciphertext")
            )
        session.add(signature)
        await session.flush()
        closed = await _close_if_signed(session, handover, target.revision, signer_user_id)
        result = await read_in_session(session, desk, handover)
    record_shift_handover("signed_out" if target.side is SignatureSide.OUT else "signed_in")
    logger.info(
        "shift_handover.signed",
        handover_id=str(handover_id),
        revision=target.revision.number,
        side=target.side.value,
        method=proof.method.value,
        with_remark=bool(text),
        actor_user_id=str(signer_user_id),
        session_user_id=str(staff.user_id),
    )
    if closed:
        record_shift_handover("signed_in_program")
        logger.info(
            "shift_handover.closed",
            handover_id=str(handover_id),
            by="signatures",
            actor_user_id=str(signer_user_id),
        )
    return result


async def _close_if_signed(
    session: AsyncSession,
    handover: ShiftHandover,
    revision: HandoverRevision,
    signer_user_id: uuid.UUID,
) -> bool:
    """Подписали хотя бы один сдающий и один принимающий — смена передана."""
    if handover.status is not HandoverStatus.FROZEN:
        return False
    sides = set(
        await session.scalars(
            select(HandoverSignature.side).where(HandoverSignature.revision_id == revision.id)
        )
    )
    if sides != {SignatureSide.OUT, SignatureSide.IN}:
        return False
    handover.status = HandoverStatus.CLOSED
    handover.closed_at = utc_now()
    handover.closed_by_user_id = signer_user_id
    return True


async def awaiting_signatures(staff: StaffContext) -> list[AwaitingSignature]:
    """«Ждут моей подписи»: передачи последнего месяца, где сотрудник в составе редакции под
    подпись и ещё не подписал — незакрытые и закрытые без него (поздняя подпись)."""
    desk = await signing_desk(staff)
    labels = {shift.key: shift.label for shift in desk.config.shifts}
    async with session_scope() as session:
        handovers = list(
            await session.scalars(
                select(ShiftHandover)
                .where(ShiftHandover.status.in_(SIGNABLE))
                .order_by(ShiftHandover.shift_date.desc(), ShiftHandover.shift_key.desc())
                .limit(AWAITING_LIMIT)
            )
        )
        latest: dict[uuid.UUID, HandoverRevision] = {}
        if handovers:
            for row in await session.scalars(
                select(HandoverRevision)
                .where(
                    HandoverRevision.handover_id.in_([handover.id for handover in handovers]),
                    HandoverRevision.frozen_at.is_not(None),
                    HandoverRevision.after_close.is_(False),
                    HandoverRevision.roster.is_not(None),
                )
                .order_by(HandoverRevision.number)
            ):
                latest[row.handover_id] = row
        signed: defaultdict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
        for signature in await signature_rows(session, [rev.id for rev in latest.values()]):
            signed[signature.revision_id].add(signature.signer_user_id)
    found = []
    for handover in handovers:
        revision = latest.get(handover.id)
        roster = roster_read(revision) if revision is not None else None
        side = roster.side_of(staff.user_id) if roster is not None else None
        if revision is None or side is None or staff.user_id in signed[revision.id]:
            continue
        found.append(
            AwaitingSignature(
                handover_id=handover.id,
                shift_date=handover.shift_date,
                shift_key=handover.shift_key,
                shift_label=labels.get(handover.shift_key, handover.shift_key),
                status=handover.status,
                revision=revision.number,
                code=(revision.content_sha256 or "")[:8],
                side=side,
            )
        )
    return found


async def signer_options(staff: StaffContext) -> list[SignerOption]:
    """Список для строк состава смены: служба ресепшена любого уровня и менеджеры."""
    await signing_desk(staff)
    return list((await eligible_signers()).values())
