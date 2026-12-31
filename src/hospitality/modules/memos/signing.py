"""Действия под именем — отправка, подпись, «на переделку», отказ — и образец подписи
(spec 0077 §3, §4).

Два шага, как окно подтверждения в браузере: `begin_action` описывает действие
(`ConfirmationSubject`: отель, запись, действие, SHA-256 содержимого с маршрутом, у «на
переделку» и отказа — ещё комментарий) и открывает вызов `staff_confirm`;
`complete_action` принимает ответ ключа или пароль, получает доказательство и под
блокировкой записи сверяет, что запись не изменилась, — иначе ERR-MEMO-002 (вторая
вкладка, чужой переход, сменился этап). Доказательство ложится шифртекстом в строку
листа. Без образца подписи действие не начинается — ERR-MEMO-003.

Отправка записки собирает маршрут по нынешним этапам (`route.plan_route`) и список «На
ознакомление» (`acks.plan_acks`, §13.2) и пишет их в листы — дальше записка идёт по листу
(§3.2–3.3). Без подписантов она сразу `issued` — направлена на ознакомление (§13.3).
Вопрос и ответ — `questions.py`; отметка ознакомления — `acknowledging.py`.
Вложения (§5.2) входят в подтверждаемое суммой прочитанных из хранилища байтов — на обоих
шагах заново (`attachments.memo_attachments`): файл, подменённый между шагами, даёт
ERR-MEMO-002, как правка текста. Записка «Возврат депозита» (spec 0095) идёт шагами из
настройки отеля — маршрут, решение ГМ и подпись исполнителя собирает `deposit.py`. У записки
бывают редакции (spec 0095 §5, `editions.py`): получатель подтверждает последнюю, и строка листа
несёт её номер; намерение несёт номер показанной ему редакции — не последняя, ERR-MEMO-002 (sec#45).
Ушла записка дальше или закрылась — `advancing.py`: после правки ждут ещё и утверждающего.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.access import (
    ack_ids,
    check_explanation_addressee,
    invalid_input,
    load_sheet,
    no_signature_sample,
    not_found,
    outdated_revision,
    own_signer_row,
    reached,
    require_author,
    wrong_state,
)
from hospitality.modules.memos.acks import ack_sheet, plan_acks
from hospitality.modules.memos.advancing import advance_stage
from hospitality.modules.memos.approvals import close_own_approval
from hospitality.modules.memos.attachment_schemas import MemoAttachmentRead
from hospitality.modules.memos.attachments import memo_attachments, require_basis
from hospitality.modules.memos.banquet_route import is_banquet, plan_banquet
from hospitality.modules.memos.codec import (
    ACTION_REJECT,
    ACTION_RETURN,
    ACTION_SEND,
    ACTION_SIGN,
    memo_deposit,
    memo_form,
    seal_deposit,
    seal_form,
    seal_memo,
    seal_proof,
    seal_signature,
    subject,
)
from hospitality.modules.memos.deposit import deposit_subject, is_deposit, plan_deposit_route
from hospitality.modules.memos.deposit_schemas import DecideIntent, DepositRecord
from hospitality.modules.memos.editions import (
    Edition,
    Frame,
    editions,
    first_edition,
    revision_rows,
)
from hospitality.modules.memos.execution_schemas import MemoForm
from hospitality.modules.memos.models import (
    Memo,
    MemoAcknowledgement,
    MemoKind,
    MemoSignature,
    MemoStatus,
    SignatureResponse,
    SignatureRole,
)
from hospitality.modules.memos.pairing import StepHook, follow_step
from hospitality.modules.memos.payment_route import plan_payment, stage_recipients
from hospitality.modules.memos.payout_route import is_payout, plan_payout
from hospitality.modules.memos.revision_models import MemoRevision
from hospitality.modules.memos.route import (
    Stop,
    plan_route,
    route_of,
    signer_rows,
)
from hospitality.modules.memos.samples import current_sample
from hospitality.modules.memos.schemas import (
    MemoIntent,
    PasskeyAnswer,
    PasswordAnswer,
    RejectIntent,
    ReturnIntent,
    SendIntent,
)
from hospitality.modules.memos.service import hotel_config, next_number, replace_recipients
from hospitality.platform.config import hold_tenant_config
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
class _Plan:
    """Что подтверждается сверх текста: маршрут, список «На ознакомление» и поля «Возврата
    депозита» — у отправки собранные ею, у остальных действий — из листов и записи; редакции
    2… — из `memo_revisions` (spec 0095 §5)."""

    route: list[Stop]
    acks: list[uuid.UUID]
    deposit: DepositRecord | None = None
    revisions: tuple[MemoRevision, ...] = ()
    form: MemoForm | None = None  # порядок записки, у банкета и расчёт (spec 0117 §4, §6)


@dataclass(frozen=True)
class _Prepared:
    subject: ConfirmationSubject
    memo_hash: str
    own_row: MemoSignature | None  # строка получателя; у автора — None
    plan: _Plan
    edition: Edition  # подтверждаемая редакция — последняя


async def _plan(
    staff: StaffContext,
    memo: Memo,
    rows: list[MemoSignature],
    acks: list[MemoAcknowledgement],
    intent: MemoIntent,
    revisions: list[MemoRevision],
    attachments: list[MemoAttachmentRead],
) -> _Plan:
    """Маршрут и ознакомляемые действия: отправка записки собирает их по нынешним этапам
    и «Сотрудникам» и проверяет участников (кто-то мог уйти из отеля); остальные действия
    идут по листам. Пусты оба — отправить нечего (`empty`). Записка о возврате депозита
    собирает маршрут шагами и расчёт по правилам на момент отправки (spec 0095 §4).
    Денежная записка и возврат без вложения-основания не отправляются (§5.2, #1593); у денежной
    с порядком к этапам добавлены его шаги (`payment_route.py`), у выплаты маршрут — одни шаги
    (`payout_route.py`), у записки банкета — ещё и расчёт по стандарту (`banquet_route.py`)."""
    if not isinstance(intent, SendIntent) or memo.author_id != staff.user_id:
        return _Plan(
            route_of(rows), ack_ids(acks), memo_deposit(memo), tuple(revisions), memo_form(memo)
        )
    if memo.kind is MemoKind.EXPLANATION:
        await check_explanation_addressee(staff, memo)
        return _Plan([], [])
    config = await hotel_config(staff.tenant_id)
    require_basis(memo, config, attachments)
    deposit = form = None
    if is_deposit(memo):
        route, deposit = await plan_deposit_route(staff, memo, config)
    elif is_payout(memo):
        route, form = await plan_payout(staff, memo, config)
    elif is_banquet(memo):
        route, form = await plan_banquet(staff, memo, config)
    else:
        stages = await plan_route(staff, stage_recipients(rows))
        route, form = await plan_payment(staff, memo, config, stages)
    chosen = await plan_acks(
        staff,
        memo.ack_service_keys,
        memo.ack_user_ids,
        [stop.user_id for stop in route],
        enabled=config.memo_acknowledgements_enabled,
    )
    if not route and not chosen:
        raise invalid_input("recipient_ids", "empty")
    return _Plan(route, chosen, deposit, form=form)


def _prepare(
    memo: Memo,
    rows: list[MemoSignature],
    staff: StaffContext,
    intent: MemoIntent,
    plan: _Plan,
    attachments: list[MemoAttachmentRead],
) -> _Prepared:
    """Можно ли этому сотруднику это действие сейчас, и что он подтверждает: содержимое
    последней редакции (spec 0095 §5; без редакций — записи, как было)."""
    frame = Frame(plan.route, plan.acks, attachments, plan.form)
    first = first_edition(memo, frame, plan.deposit)
    edition = editions(memo, frame, plan.revisions, first=first)[-1]
    memo_hash = edition.hash
    if isinstance(intent, SendIntent):
        require_author(memo, staff, MemoStatus.DRAFT)
        return _Prepared(subject(memo, ACTION_SEND, memo_hash), memo_hash, None, plan, edition)
    own = own_signer_row(memo, rows, staff.user_id)
    # До своего этапа получатель записку не видит — и кнопок у него нет (§3.5).
    if own is None or not reached(memo, own):
        raise not_found()
    if (
        memo.status is not MemoStatus.SIGNING
        or own.response is not None
        or own.stage != memo.current_stage
    ):
        raise wrong_state()
    # Ответ ложится на ту редакцию, что была на экране (spec 0095 §5, sec#45): страница с прежней —
    # отказ и в начале подтверждения, и в его конце.
    # Номер обязателен у записки о возврате и у любой с редакциями; у остальных страница, открытая
    # до доработок, его не шлёт.
    named = is_deposit(memo) or edition.number > 1 or intent.revision is not None
    if named and intent.revision != edition.number:
        raise outdated_revision()
    if isinstance(intent, ReturnIntent):
        returned = subject(memo, ACTION_RETURN, memo_hash, intent.comment)
        return _Prepared(returned, memo_hash, own, plan, edition)
    if isinstance(intent, RejectIntent):
        rejected = subject(memo, ACTION_REJECT, memo_hash, intent.comment)
        return _Prepared(rejected, memo_hash, own, plan, edition)
    if is_deposit(memo) and edition.deposit is not None:
        confirmed = deposit_subject(memo, rows, own, intent, edition.deposit, memo_hash)
        return _Prepared(confirmed, memo_hash, own, plan, edition)
    if isinstance(intent, DecideIntent):  # решение — только у записки о возврате депозита
        raise wrong_state()
    return _Prepared(subject(memo, ACTION_SIGN, memo_hash), memo_hash, own, plan, edition)


async def begin_action(
    staff: StaffContext, memo_id: uuid.UUID, intent: MemoIntent
) -> ConfirmationRequest:
    """Открыть окно подтверждения действия: проверки статуса, маршрута и образца — до вызова."""
    async with session_scope() as session:
        memo, rows, acks = await load_sheet(session, staff, memo_id)
        has_sample = await current_sample(session, staff.user_id) is not None
        attachments = await memo_attachments(session, memo)
        revisions = (await revision_rows(session, [memo.id]))[memo.id]
    plan = await _plan(staff, memo, rows, acks, intent, revisions, attachments)
    prepared = _prepare(memo, rows, staff, intent, plan, attachments)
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
    *,
    on_step: StepHook | None = None,
) -> MemoStatus:
    """Принять подтверждение и выполнить действие; вернуть новый статус записи.
    `on_step` — пара записки, закупка бюджета, в той же транзакции (`pairing`).

    Отказ подтверждения — ERR-AUTH-017 (ERR-AUTH-006 — бюджет пароля); запись или маршрут
    за это время изменились — ERR-MEMO-002, подтверждение при этом израсходовано."""
    async with session_scope() as session:
        memo, rows, acks = await load_sheet(session, staff, memo_id)
        attachments = await memo_attachments(session, memo)
        revisions = (await revision_rows(session, [memo.id]))[memo.id]
    plan = await _plan(staff, memo, rows, acks, intent, revisions, attachments)
    prepared = _prepare(memo, rows, staff, intent, plan, attachments)
    proof = await confirm_answer(staff, prepared.subject, answer)
    local_year = utc_now().astimezone((await hotel_config(staff.tenant_id)).tzinfo).year
    async with session_scope() as session:
        memo, rows, acks = await load_sheet(session, staff, memo_id, lock=True)
        attachments = await memo_attachments(session, memo)
        revisions = (await revision_rows(session, [memo.id]))[memo.id]
        plan = await _plan(staff, memo, rows, acks, intent, revisions, attachments)
        again = _prepare(memo, rows, staff, intent, plan, attachments)
        if again.subject != prepared.subject:
            raise wrong_state()
        await _hold_chain(session, memo, intent, plan.form)
        sample = await current_sample(session, staff.user_id)
        if sample is None:
            raise no_signature_sample()
        now = utc_now()
        signer = await signer_identity(session, staff.user_id, staff.tenant_id)
        if isinstance(intent, SendIntent):
            row = await _send(session, memo, again, staff.user_id, local_year, now)
            _sign_row(row, intent, proof, again.subject, sample.id, signer)
        else:
            assert again.own_row is not None  # _prepare гарантирует у получателя
            _sign_row(again.own_row, intent, proof, again.subject, sample.id, signer)
            again.own_row.revision = again.edition.number
            if isinstance(intent, ReturnIntent | RejectIntent):
                _close(memo, intent, now)
            else:
                waiting = await close_own_approval(session, memo.id, staff.user_id)
                advance_stage(memo, rows, now, approvals_open=bool(waiting))
        memo.updated_at = now
        status = memo.status
        signers = [stop.user_id for stop in again.plan.route]
        await follow_step(session, on_step, memo, signers, sent=isinstance(intent, SendIntent))
    logger.info(
        "memo_action_confirmed",
        memo_id=str(memo_id),
        action=prepared.subject.action,
        method=proof.method.value,
        status=status.value,
        stage=memo.current_stage,
        decision=intent.decision.value if isinstance(intent, DecideIntent) else None,
    )
    return status


async def _hold_chain(
    session: AsyncSession, memo: Memo, intent: MemoIntent, form: MemoForm | None
) -> None:
    """Шаги исполнения отправляемой записки есть в настройке и не уйдут из неё до конца
    транзакции: менеджер, удаляющий шаг, ждёт её и увидит записку (`route_settings`). Шаг уже
    удалили — ERR-MEMO-002: повтор соберёт снимок заново."""
    if form is None or not isinstance(intent, SendIntent):
        return
    config = await hold_tenant_config(session, memo.tenant_id)
    known = {step.key for step in config.memo_execution_chains.of(form.method)}
    if any(step.key not in known for step in form.chain):
        raise wrong_state()


async def _send(
    session: AsyncSession,
    memo: Memo,
    prepared: _Prepared,
    author_id: uuid.UUID,
    local_year: int,
    now: datetime,
) -> MemoSignature:
    """Отправка: номер, хэш, маршрут и список «На ознакомление» в листы (§3.2, §13.2);
    без подписантов — сразу `issued` (§13.3); объяснительная — сразу подана (§6)."""
    memo.number = await next_number(session, memo.tenant_id, memo.kind, local_year)
    memo.content_hash_ciphertext = seal_memo(memo, "content_hash_ciphertext", prepared.memo_hash)
    if prepared.plan.deposit is not None:  # расчёт по правилам на момент отправки (spec 0095 §3)
        memo.deposit_ciphertext = seal_deposit(memo, prepared.plan.deposit)
    form = prepared.plan.form  # снимок порядка; порядок у отеля сняли — способ черновика уходит
    memo.form_ciphertext = None if form is None else seal_form(memo, form)
    memo.sent_at = now
    route = prepared.plan.route
    if memo.kind is MemoKind.EXPLANATION:
        memo.status = MemoStatus.SUBMITTED
        memo.submitted_at = now
    else:
        await replace_recipients(session, memo, signer_rows(memo.tenant_id, memo.id, route))
        session.add_all(ack_sheet(memo.tenant_id, memo.id, prepared.plan.acks))
        if route:
            memo.status = MemoStatus.SIGNING
            memo.current_stage = route[0].stage
        else:
            memo.status = MemoStatus.ISSUED
    row = MemoSignature(
        id=uuid.uuid4(),
        tenant_id=memo.tenant_id,
        memo_id=memo.id,
        user_id=author_id,
        role=SignatureRole.AUTHOR,
    )
    session.add(row)
    return row


def _close(memo: Memo, intent: ReturnIntent | RejectIntent, now: datetime) -> None:
    """«На переделку» и «Отказ» закрывают записку на любом этапе (§3.4)."""
    memo.status = MemoStatus.RETURNED if isinstance(intent, ReturnIntent) else MemoStatus.REJECTED
    memo.decided_at = now


def _sign_row(
    row: MemoSignature,
    intent: MemoIntent,
    proof: ConfirmationProof,
    confirmed: ConfirmationSubject,
    sample_id: uuid.UUID,
    signer: tuple[str, str | None],
) -> None:
    """Ответ, доказательство с подтверждённым предметом (sec#35) и снимок имени с должностью
    на момент подписи (§5.1, #1335): переименование учётки подписанную строку не трогает.
    Решение ГМ — ответ `signed` с вариантом и комментарием (spec 0095 §4)."""
    if isinstance(intent, ReturnIntent | RejectIntent):
        row.response = (
            SignatureResponse.RETURNED
            if isinstance(intent, ReturnIntent)
            else SignatureResponse.REJECTED
        )
        row.remark_ciphertext = seal_signature(row, "remark_ciphertext", intent.comment)
    else:
        row.response = SignatureResponse.SIGNED
    if isinstance(intent, DecideIntent):
        row.decision = intent.decision
        if intent.comment is not None:
            row.remark_ciphertext = seal_signature(row, "remark_ciphertext", intent.comment)
    row.method = proof.method.value
    row.proof_ciphertext = seal_proof(row, proof, confirmed)
    row.sample_id = sample_id
    row.signed_at = proof.confirmed_at
    row.signer_name, row.signer_job_title = signer
