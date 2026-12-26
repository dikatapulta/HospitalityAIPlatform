"""Анкета до заезда: приём ответов гостя и закрытие ресепшеном (spec 0104 §2–§4).

Только запись: прочитать ответы по ссылке заезда нельзя — ни здесь, ни на странице; письмо
могло прийти на чужой адрес. Приём (`submit_pre_registration`), по шагам:

1. ссылка неизвестна, погашена или приглашение погасло — `expired`; заперта — `locked`;
   день заезда наступил — `day_has_come`: по ссылке уже спрашивают номер комнаты;
2. поле или галочка, которых отель не включал, — `not_offered`;
3. ответы становятся шифртекстом (ключа нет — ERR-FILES-005, гостю — «чат не работает»),
   и только затем пишется согласие: доказательства без данных безвредны, данные без
   доказательства — нет;
4. под замком приглашения п. 1 проверяется ещё раз и строка анкеты заменяется: повторная
   отправка — та же строка, +1 к числу отправок.

Закрывает анкету человек у стойки (`transfer_pre_registration`, `discard_pre_registration` —
их зовёт блок «Анкеты до заезда»; читает он через `form_desk.py`) или срок
(`form_erasure.py`): ответы стираются в той же транзакции, остаётся квитанция. В логах — id
приглашения и исход, ответов нет.

Замки. Приём и закрытие у стойки берут приглашение, потом анкету. Замок приглашения — `FOR NO
KEY UPDATE`: квитанция ссылается на него внешним ключом (`FOR KEY SHARE`), и с полным `FOR
UPDATE` закрытие по сроку, которое держит анкеты раньше приглашений, вставало бы с ними во
взаимную блокировку.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.guests import api as guests_api
from hospitality.modules.prearrival.form_models import (
    FormExpiry,
    PreRegistration,
    PreRegistrationOutcome,
    PreRegistrationReceipt,
    PreRegistrationState,
)
from hospitality.modules.prearrival.form_schemas import (
    DOCUMENT_FIELDS,
    PrearrivalAnswers,
    PrearrivalField,
    PrearrivalForm,
    PrearrivalRequestOption,
    PreRegistrationResult,
    PreRegistrationSubmit,
    StoredAnswers,
)
from hospitality.modules.prearrival.links import _links_config, hash_arrival_token
from hospitality.modules.prearrival.models import ArrivalInvite, ArrivalLink, InviteState
from hospitality.platform.config import TenantConfig
from hospitality.platform.config_values import LocalizedText
from hospitality.platform.field_encryption import encrypt_field, field_aad
from hospitality.platform.prearrival_config import PrearrivalConfig
from hospitality.platform.staff_confirm import ConfirmationProof
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_prearrival_form
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

# Коды каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_PREARRIVAL_FORM_DISABLED = "ERR-PREARRIVAL-010"
ERR_PREARRIVAL_FORM_CLOSED = "ERR-PREARRIVAL-011"
ERR_PREARRIVAL_FORM_CHANGED = "ERR-PREARRIVAL-012"

# Канал записи о согласии (`consent_records`), данного кнопкой «Отправить» (§3).
CONSENT_CHANNEL = "prearrival"


def form_closed() -> AppError:
    """Ответов уже нет: анкету закрыл коллега или вышел её срок."""
    return AppError(
        code=ERR_PREARRIVAL_FORM_CLOSED,
        message="The pre-arrival form has no answers any more",
        status_code=409,
    )


def form_changed() -> AppError:
    """В базе не то, что видел сотрудник: гость отправил анкету заново."""
    return AppError(
        code=ERR_PREARRIVAL_FORM_CHANGED,
        message="The guest has sent the pre-arrival form again since it was shown",
        status_code=409,
    )


async def form_config() -> TenantConfig:
    """Конфиг отеля с анкетой; анкета выключена — ERR-PREARRIVAL-010."""
    config = await _links_config()
    if not config.prearrival.form_enabled:
        raise AppError(
            code=ERR_PREARRIVAL_FORM_DISABLED,
            message="The pre-arrival form is not enabled for this hotel",
            status_code=404,
        )
    return config


def offered_form(config: PrearrivalConfig) -> PrearrivalForm | None:
    """Анкета, как её включил отель; None — анкеты у отеля нет."""
    if not config.form_enabled:
        return None
    fields = [PrearrivalField.ARRIVAL_TIME]
    if config.request_options:
        fields.append(PrearrivalField.REQUESTS)
    if config.document_fields:
        fields.extend(DOCUMENT_FIELDS)
    return PrearrivalForm(
        fields=tuple(fields),
        request_options=tuple(
            PrearrivalRequestOption(key=_option_key(text), text=text)
            for text in config.request_options
        ),
    )


async def submit_pre_registration(data: PreRegistrationSubmit) -> PreRegistrationResult:
    """Принять анкету по ссылке заезда (внутри `tenant_context`); шаги — в докстринге модуля."""
    config = await form_config()
    form = offered_form(config.prearrival)
    assert form is not None  # `form_config` уже отказал
    token_hash = hash_arrival_token(data.token)
    async with session_scope() as session:
        invite_id, refusal = await _open_invite(session, token_hash, config)
    if invite_id is None:
        return refusal
    requests = _chosen_requests(data.answers, form)
    if requests is None:
        return _refuse(invite_id, PreRegistrationResult.NOT_OFFERED)
    content = StoredAnswers(
        arrival_time=data.answers.arrival_time, requests=requests, document=data.answers.document
    ).model_dump_json()
    ciphertext = encrypt_field(content, payload_aad(invite_id))
    now = utc_now()
    await guests_api.record_consent_evidence(
        channel=CONSENT_CHANNEL, consent_version=data.consent_version, consent_at=now
    )
    async with session_scope() as session:
        locked_id, refusal = await _open_invite(session, token_hash, config, lock=True)
        if locked_id is None:
            return _refuse(invite_id, refusal)
        row = await session.get(PreRegistration, invite_id, with_for_update=True)
        if row is None:
            row = PreRegistration(invite_id=invite_id, submissions=0)
            session.add(row)
        row.state = PreRegistrationState.SUBMITTED
        row.payload_ciphertext = ciphertext
        row.content_sha256 = hashlib.sha256(content.encode()).hexdigest()
        row.submissions += 1
        row.consent_version = data.consent_version
        row.submitted_at = now
        row.reviewed_at = None
        row.closed_at = None
        submissions = row.submissions
    record_prearrival_form(PreRegistrationState.SUBMITTED.value)
    logger.info("pre_registration_submitted", invite_id=str(invite_id), submissions=submissions)
    return PreRegistrationResult.ACCEPTED


async def transfer_pre_registration(
    invite_id: uuid.UUID,
    *,
    shown_sha256: str,
    actor_user_id: uuid.UUID,
    proof: ConfirmationProof,
) -> None:
    """«Сверено с документом и внесено в Opera»: ответы стёрты, квитанция — с доказательством.

    `shown_sha256` — хэш того, что сотрудник видел и подтвердил: гость успел отправить
    анкету заново — ERR-PREARRIVAL-012, её показывают и подтверждают ещё раз.
    """
    await _settle(
        invite_id,
        outcome=PreRegistrationOutcome.TRANSFERRED,
        shown_sha256=shown_sha256,
        actor_user_id=actor_user_id,
        proof=proof,
    )


async def discard_pre_registration(
    invite_id: uuid.UUID, *, shown_sha256: str, actor_user_id: uuid.UUID
) -> None:
    """«Не совпадает с документом — удалить»: ответы стёрты, квитанция называет сотрудника."""
    await _settle(
        invite_id,
        outcome=PreRegistrationOutcome.DISCARDED,
        shown_sha256=shown_sha256,
        actor_user_id=actor_user_id,
    )


def close_form(
    session: AsyncSession,
    form: PreRegistration,
    *,
    outcome: PreRegistrationOutcome,
    now: datetime,
    expired_because: FormExpiry | None = None,
    actor_user_id: uuid.UUID | None = None,
    proof: ConfirmationProof | None = None,
) -> None:
    """Стереть ответы и записать квитанцию — одной транзакцией вызывающего."""
    receipt_id = uuid.uuid4()
    form.state = PreRegistrationState(outcome.value)
    form.payload_ciphertext = None
    form.closed_at = now
    session.add(
        PreRegistrationReceipt(
            id=receipt_id,
            invite_id=form.invite_id,
            outcome=outcome,
            expired_because=expired_because,
            content_sha256=form.content_sha256,
            actor_user_id=actor_user_id,
            proof_ciphertext=(
                encrypt_field(
                    proof.model_dump_json(),
                    field_aad(
                        current_tenant_id(),
                        PreRegistrationReceipt.__tablename__,
                        receipt_id,
                        "proof_ciphertext",
                    ),
                )
                if proof is not None
                else None
            ),
            created_at=now,
        )
    )


async def _settle(
    invite_id: uuid.UUID,
    *,
    outcome: PreRegistrationOutcome,
    shown_sha256: str,
    actor_user_id: uuid.UUID,
    proof: ConfirmationProof | None = None,
) -> None:
    async with session_scope() as session:
        # Сначала приглашение, как приём (докстринг модуля).
        await session.execute(
            select(ArrivalInvite.id)
            .where(ArrivalInvite.id == invite_id)
            .with_for_update(key_share=True)
        )
        form = await session.get(PreRegistration, invite_id, with_for_update=True)
        if form is None or form.state is not PreRegistrationState.SUBMITTED:
            raise form_closed()
        if form.content_sha256 != shown_sha256:
            raise form_changed()
        close_form(
            session,
            form,
            outcome=outcome,
            now=utc_now(),
            actor_user_id=actor_user_id,
            proof=proof,
        )
    record_prearrival_form(outcome.value)
    logger.info(
        "pre_registration_closed",
        invite_id=str(invite_id),
        outcome=outcome.value,
        actor_user_id=str(actor_user_id),
    )


async def _open_invite(
    session: AsyncSession, token_hash: str, config: TenantConfig, *, lock: bool = False
) -> tuple[uuid.UUID | None, PreRegistrationResult]:
    """Приглашение, по чьей ссылке анкету ещё принимают; иначе — None и причина отказа.

    `lock` держит приглашение до конца транзакции: сверка заездов не погасит его посреди
    записи, и две отправки разом не заведут по строке.
    """
    statement = (
        select(ArrivalLink, ArrivalInvite)
        .join(ArrivalInvite, ArrivalInvite.id == ArrivalLink.invite_id)
        .where(ArrivalLink.token_hash == token_hash)
    )
    if lock:
        statement = statement.with_for_update(of=ArrivalInvite, key_share=True)
    row = (await session.execute(statement)).first()
    if row is None:
        return None, PreRegistrationResult.EXPIRED
    link, invite = row
    if link.revoked_at is not None or invite.state != InviteState.EXPECTED:
        return None, PreRegistrationResult.EXPIRED
    if link.locked_at is not None:
        return None, PreRegistrationResult.LOCKED
    if utc_now().astimezone(config.tzinfo).date() >= invite.arrival_date:
        return None, PreRegistrationResult.DAY_HAS_COME
    return invite.id, PreRegistrationResult.ACCEPTED


def _chosen_requests(
    answers: PrearrivalAnswers, form: PrearrivalForm
) -> tuple[LocalizedText, ...] | None:
    """Тексты выбранных галочек в порядке отеля; None — прислано то, чего отель не включал."""
    if answers.document is not None and PrearrivalField.LAST_NAME not in form.fields:
        return None
    if not set(answers.requests) <= {option.key for option in form.request_options}:
        return None
    return tuple(o.text for o in form.request_options if o.key in answers.requests)


def _option_key(text: LocalizedText) -> str:
    canonical = json.dumps(text.as_json(), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode()).hexdigest()[:12]


def payload_aad(invite_id: uuid.UUID) -> str:
    return field_aad(
        current_tenant_id(), PreRegistration.__tablename__, invite_id, "payload_ciphertext"
    )


def _refuse(invite_id: uuid.UUID, result: PreRegistrationResult) -> PreRegistrationResult:
    logger.info("pre_registration_refused", invite_id=str(invite_id), result=result.value)
    return result
