"""Действия под именем — отправка, подпись, «на переделку», отказ — и образец подписи
(spec 0077 §3, §4).

Два шага, как окно подтверждения в браузере: `begin_action` описывает действие
(`ConfirmationSubject`: отель, запись, действие, SHA-256 содержимого с маршрутом, у «на
переделку» и отказа — ещё комментарий) и открывает вызов `staff_confirm`;
`complete_action` принимает ответ ключа или пароль, получает доказательство и под
блокировкой записи сверяет, что запись не изменилась, — иначе ERR-MEMO-002 (вторая
вкладка, чужой переход, сменился этап). Доказательство ложится шифртекстом в строку
листа. Без образца подписи действие не начинается — ERR-MEMO-003.

Отправка записки собирает маршрут по нынешним этапам (`route.plan_route`) и пишет его
в лист — дальше записка идёт по листу (§3.2–3.3). Вопрос и ответ — `questions.py`.
Вложения (§5.2) входят в подтверждаемое суммой прочитанных из хранилища байтов — на обоих
шагах заново (`attachments.memo_attachments`): файл, подменённый между шагами, даёт
ERR-MEMO-002, как правка текста.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.access import (
    check_explanation_addressee,
    invalid_input,
    load_visible,
    no_signature_sample,
    not_found,
    reached,
    recipient_ids,
    require_author,
    wrong_state,
)
from hospitality.modules.memos.attachment_schemas import MemoAttachmentRead
from hospitality.modules.memos.attachments import memo_attachments
from hospitality.modules.memos.codec import (
    ACTION_REJECT,
    ACTION_RETURN,
    ACTION_SEND,
    ACTION_SIGN,
    content_hash,
    seal_memo,
    seal_proof,
    seal_signature,
    seal_strokes,
    strokes,
    subject,
)
from hospitality.modules.memos.models import (
    Memo,
    MemoKind,
    MemoSignature,
    MemoSignatureSample,
    MemoStatus,
    SignatureResponse,
    SignatureRole,
)
from hospitality.modules.memos.route import (
    Stop,
    next_stage,
    plan_route,
    route_of,
    signer_rows,
    stage_done,
)
from hospitality.modules.memos.schemas import (
    MemoIntent,
    PasskeyAnswer,
    PasswordAnswer,
    RejectIntent,
    ReturnIntent,
    SendIntent,
    SignatureSampleRead,
    SignatureStrokes,
)
from hospitality.modules.memos.service import hotel_config, next_number, replace_recipients
from hospitality.platform.staff_confirm import (
    ConfirmationProof,
    ConfirmationRequest,
    ConfirmationSubject,
    begin_confirmation,
    confirm_with_passkey,
    confirm_with_password,
)
from hospitality.platform.staff_job_titles import signer_identity
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)


@dataclass(frozen=True)
class _Prepared:
    subject: ConfirmationSubject
    memo_hash: str
    own_row: MemoSignature | None  # строка получателя; у автора — None
    route: list[Stop]  # что подтверждается: у отправки — маршрут, собранный ею


async def _route(
    staff: StaffContext, memo: Memo, rows: list[MemoSignature], intent: MemoIntent
) -> list[Stop]:
    """Маршрут действия: отправка записки собирает его по нынешним этапам и проверяет
    участников (кто-то мог уйти из отеля); остальные действия идут по листу."""
    if not isinstance(intent, SendIntent) or memo.author_id != staff.user_id:
        return route_of(rows)
    if memo.kind is MemoKind.EXPLANATION:
        await check_explanation_addressee(staff, memo)
        return []
    route = await plan_route(staff, recipient_ids(rows))
    if not route:
        raise invalid_input("recipient_ids", "empty")
    return route


def _prepare(
    memo: Memo,
    rows: list[MemoSignature],
    staff: StaffContext,
    intent: MemoIntent,
    route: list[Stop],
    attachments: list[MemoAttachmentRead],
) -> _Prepared:
    """Можно ли этому сотруднику это действие сейчас, и что он подтверждает."""
    memo_hash = content_hash(memo, route, attachments)
    if isinstance(intent, SendIntent):
        require_author(memo, staff, MemoStatus.DRAFT)
        return _Prepared(subject(memo, ACTION_SEND, memo_hash), memo_hash, None, route)
    own = next(
        (r for r in rows if r.user_id == staff.user_id and r.role is SignatureRole.SIGNER), None
    )
    # До своего этапа получатель записку не видит — и кнопок у него нет (§3.5).
    if own is None or not reached(memo, own):
        raise not_found()
    if (
        memo.status is not MemoStatus.SIGNING
        or own.response is not None
        or own.stage != memo.current_stage
    ):
        raise wrong_state()
    if isinstance(intent, ReturnIntent):
        returned = subject(memo, ACTION_RETURN, memo_hash, intent.comment)
        return _Prepared(returned, memo_hash, own, route)
    if isinstance(intent, RejectIntent):
        rejected = subject(memo, ACTION_REJECT, memo_hash, intent.comment)
        return _Prepared(rejected, memo_hash, own, route)
    return _Prepared(subject(memo, ACTION_SIGN, memo_hash), memo_hash, own, route)


async def current_sample(session: AsyncSession, user_id: uuid.UUID) -> MemoSignatureSample | None:
    sample: MemoSignatureSample | None = await session.scalar(
        select(MemoSignatureSample).where(
            MemoSignatureSample.user_id == user_id, MemoSignatureSample.revoked_at.is_(None)
        )
    )
    return sample


async def begin_action(
    staff: StaffContext, memo_id: uuid.UUID, intent: MemoIntent
) -> ConfirmationRequest:
    """Открыть окно подтверждения действия: проверки статуса, маршрута и образца — до вызова."""
    async with session_scope() as session:
        memo, rows = await load_visible(session, staff, memo_id)
        has_sample = await current_sample(session, staff.user_id) is not None
        attachments = await memo_attachments(session, memo)
    route = await _route(staff, memo, rows, intent)
    prepared = _prepare(memo, rows, staff, intent, route, attachments)
    if not has_sample:
        raise no_signature_sample()
    return await begin_confirmation(staff, prepared.subject)


async def confirm_answer(
    staff: StaffContext, confirmed: ConfirmationSubject, answer: PasskeyAnswer | PasswordAnswer
) -> ConfirmationProof:
    if isinstance(answer, PasskeyAnswer):
        return await confirm_with_passkey(
            staff,
            confirmed,
            challenge_id=answer.challenge_id,
            credential_json=answer.credential_json,
        )
    return await confirm_with_password(
        staff,
        confirmed,
        challenge_id=answer.challenge_id,
        password=answer.password,
        client_ip=answer.client_ip,
        device_token=answer.device_token,
    )


async def complete_action(
    staff: StaffContext,
    memo_id: uuid.UUID,
    intent: MemoIntent,
    answer: PasskeyAnswer | PasswordAnswer,
) -> MemoStatus:
    """Принять подтверждение и выполнить действие; вернуть новый статус записи.

    Отказ подтверждения — ERR-AUTH-017 (ERR-AUTH-006 — бюджет пароля); запись или маршрут
    за это время изменились — ERR-MEMO-002, подтверждение при этом израсходовано."""
    async with session_scope() as session:
        memo, rows = await load_visible(session, staff, memo_id)
        attachments = await memo_attachments(session, memo)
    route = await _route(staff, memo, rows, intent)
    prepared = _prepare(memo, rows, staff, intent, route, attachments)
    proof = await confirm_answer(staff, prepared.subject, answer)
    local_year = utc_now().astimezone((await hotel_config(staff.tenant_id)).tzinfo).year
    async with session_scope() as session:
        memo, rows = await load_visible(session, staff, memo_id, lock=True)
        attachments = await memo_attachments(session, memo)
        route = await _route(staff, memo, rows, intent)
        again = _prepare(memo, rows, staff, intent, route, attachments)
        if again.subject != prepared.subject:
            raise wrong_state()
        sample = await current_sample(session, staff.user_id)
        if sample is None:
            raise no_signature_sample()
        now = utc_now()
        signer = await signer_identity(session, staff.user_id, staff.tenant_id)
        if isinstance(intent, SendIntent):
            row = await _send(session, memo, again, staff.user_id, local_year, now)
            _sign_row(row, intent, proof, sample.id, signer)
        else:
            assert again.own_row is not None  # _prepare гарантирует у получателя
            _sign_row(again.own_row, intent, proof, sample.id, signer)
            _advance(memo, rows, intent, now)
        memo.updated_at = now
        status = memo.status
    logger.info(
        "memo_action_confirmed",
        memo_id=str(memo_id),
        action=prepared.subject.action,
        method=proof.method.value,
        status=status.value,
        stage=memo.current_stage,
    )
    return status


async def _send(
    session: AsyncSession,
    memo: Memo,
    prepared: _Prepared,
    author_id: uuid.UUID,
    local_year: int,
    now: datetime,
) -> MemoSignature:
    """Отправка: номер, хэш, маршрут в лист (§3.2); объяснительная — сразу подана (§6)."""
    memo.number = await next_number(session, memo.tenant_id, memo.kind, local_year)
    memo.content_hash_ciphertext = seal_memo(memo, "content_hash_ciphertext", prepared.memo_hash)
    memo.sent_at = now
    if memo.kind is MemoKind.EXPLANATION:
        memo.status = MemoStatus.SUBMITTED
        memo.submitted_at = now
    else:
        await replace_recipients(
            session, memo, signer_rows(memo.tenant_id, memo.id, prepared.route)
        )
        memo.status = MemoStatus.SIGNING
        memo.current_stage = prepared.route[0].stage
    row = MemoSignature(
        id=uuid.uuid4(),
        tenant_id=memo.tenant_id,
        memo_id=memo.id,
        user_id=author_id,
        role=SignatureRole.AUTHOR,
    )
    session.add(row)
    return row


def _advance(memo: Memo, rows: list[MemoSignature], intent: MemoIntent, now: datetime) -> None:
    """Переход записки после ответа получателя (§3.3–3.4); его строка в `rows` уже с ответом."""
    if isinstance(intent, ReturnIntent | RejectIntent):
        memo.status = (
            MemoStatus.RETURNED if isinstance(intent, ReturnIntent) else MemoStatus.REJECTED
        )
        memo.decided_at = now
        return
    stage = memo.current_stage
    assert stage is not None  # `_prepare` пускает только получателя текущего этапа
    if not stage_done(rows, stage):
        return
    following = next_stage(rows, stage)
    if following is None:
        memo.status = MemoStatus.APPROVED
        memo.decided_at = now
    else:
        memo.current_stage = following


def _sign_row(
    row: MemoSignature,
    intent: MemoIntent,
    proof: ConfirmationProof,
    sample_id: uuid.UUID,
    signer: tuple[str, str | None],
) -> None:
    """Ответ, доказательство и снимок имени с должностью на момент подписи (§5.1, #1335):
    переименование учётки подписанную строку не трогает."""
    if isinstance(intent, ReturnIntent | RejectIntent):
        row.response = (
            SignatureResponse.RETURNED
            if isinstance(intent, ReturnIntent)
            else SignatureResponse.REJECTED
        )
        row.remark_ciphertext = seal_signature(row, "remark_ciphertext", intent.comment)
    else:
        row.response = SignatureResponse.SIGNED
    row.method = proof.method.value
    row.proof_ciphertext = seal_proof(row, proof)
    row.sample_id = sample_id
    row.signed_at = proof.confirmed_at
    row.signer_name, row.signer_job_title = signer


async def set_signature_sample(staff: StaffContext, sample: SignatureStrokes) -> uuid.UUID:
    """Новый образец подписи (§4): прежний гасится и живёт, пока на него ссылается лист."""
    async with session_scope() as session:
        await session.execute(
            update(MemoSignatureSample)
            .where(
                MemoSignatureSample.user_id == staff.user_id,
                MemoSignatureSample.revoked_at.is_(None),
            )
            .values(revoked_at=utc_now())
        )
        row = MemoSignatureSample(id=uuid.uuid4(), tenant_id=staff.tenant_id, user_id=staff.user_id)
        row.strokes_ciphertext = seal_strokes(row, sample)
        session.add(row)
        try:
            await session.flush()
        except IntegrityError as exc:  # второй образец той же секунды из другой вкладки
            raise wrong_state() from exc
    logger.info("memo_signature_sample_set", sample_id=str(row.id))
    return row.id


async def current_signature_sample(staff: StaffContext) -> SignatureSampleRead | None:
    async with session_scope() as session:
        row = await current_sample(session, staff.user_id)
        if row is None:
            return None
        return SignatureSampleRead(id=row.id, strokes=strokes(row), created_at=row.created_at)


async def revoke_signature_sample(user_id: uuid.UUID) -> bool:
    """«Сбросить подпись» (§4): образец сотрудника гаснет; права проверяет кабинет (PR 4)."""
    async with session_scope() as session:
        result = await session.execute(
            update(MemoSignatureSample)
            .where(
                MemoSignatureSample.user_id == user_id,
                MemoSignatureSample.revoked_at.is_(None),
            )
            .values(revoked_at=utc_now())
            .returning(MemoSignatureSample.id)
        )
        revoked = result.first() is not None
    logger.info("memo_signature_sample_revoked", user_id=str(user_id), revoked=revoked)
    return revoked
