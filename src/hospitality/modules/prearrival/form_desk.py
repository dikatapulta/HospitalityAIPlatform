"""Анкеты до заезда у ресепшена: список, карточка, показ документа, «Просмотрено» (spec 0104 §5).

Единственное место, где ответы гостя читаются. Список и карточка несут время приезда и
пожелания, а о данных документа — только есть ли они: сами данные отдаёт `show_form_document`,
и каждый показ — строка журнала изменений той же транзакцией. Не записалась строка — не
показаны и данные. Кому это можно, решает кабинет: служба ресепшена, менеджер без неё — нет.

Ключа шифрования нет или он сменился — анкета остаётся в списке без ответов: страница
заселения из-за этого не падает. Показ документа тогда — ERR-FILES-005.

Закрывают анкету `transfer_pre_registration` и `discard_pre_registration` (`forms.py`);
«Просмотрено» — отметка у анкеты без документа: ответы нужны и следующей смене, поэтому она
их не стирает.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.prearrival.form_models import PreRegistration, PreRegistrationState
from hospitality.modules.prearrival.form_schemas import (
    ArrivalTime,
    ShownDocument,
    StoredAnswers,
    SubmittedForm,
)
from hospitality.modules.prearrival.forms import (
    form_changed,
    form_closed,
    form_config,
    payload_aad,
)
from hospitality.modules.prearrival.models import ArrivalInvite, InviteState
from hospitality.platform.field_encryption import ERR_FIELD_KEY, decrypt_field
from hospitality.platform.staff_actions import (
    StaffAction,
    StaffActionRecord,
    StaffActor,
    record_staff_action,
)
from hospitality.platform.staff_confirm import ConfirmationSubject
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

ACTION_TRANSFER: Final = "prearrival_transfer"

# Порядок строк дня: по времени приезда, «пока не знаю» и непрочитанные — в конце.
_TIME_ORDER: Final = {slot: position for position, slot in enumerate(ArrivalTime)}

_OPEN_FORMS: Final = (
    select(PreRegistration, ArrivalInvite)
    .join(ArrivalInvite, ArrivalInvite.id == PreRegistration.invite_id)
    .where(
        PreRegistration.state == PreRegistrationState.SUBMITTED,
        ArrivalInvite.state == InviteState.EXPECTED,
    )
)


async def list_submitted_forms() -> list[SubmittedForm]:
    """Отправленные анкеты на сегодня и завтра по поясу отеля, по времени приезда."""
    today = utc_now().astimezone((await form_config()).tzinfo).date()
    async with session_scope() as session:
        rows = await session.execute(
            _OPEN_FORMS.where(ArrivalInvite.arrival_date.in_([today, today + timedelta(days=1)]))
        )
        forms = [_submitted(form, invite) for form, invite in rows]
    return sorted(forms, key=_desk_order)


async def read_submitted_form(invite_id: uuid.UUID) -> SubmittedForm:
    """Анкета для карточки; ответов уже нет — ERR-PREARRIVAL-011."""
    await form_config()
    async with session_scope() as session:
        form, invite = await _open_form(session, invite_id)
        return _submitted(form, invite)


async def show_form_document(invite_id: uuid.UUID, *, actor: StaffActor) -> ShownDocument:
    """«Показать данные»: данные документа и строка журнала изменений одной транзакцией.

    Ответов уже нет — ERR-PREARRIVAL-011; гость отправил анкету заново без документа —
    ERR-PREARRIVAL-012."""
    await form_config()
    async with session_scope() as session:
        form, invite = await _open_form(session, invite_id)
        document = _answers(form).document
        if document is None:
            raise form_changed()
        record_staff_action(
            session,
            actor,
            StaffActionRecord(
                action=StaffAction.PREARRIVAL_DOCUMENT_SHOWN, booking_ref=invite.booking_ref
            ),
        )
        shown = ShownDocument(document=document, content_sha256=form.content_sha256)
    logger.info(
        "pre_registration_document_shown",
        invite_id=str(invite_id),
        actor_user_id=str(actor.user_id),
    )
    return shown


async def require_shown_form(invite_id: uuid.UUID, shown_sha256: str) -> None:
    """Перед окном подтверждения: анкета та же, что показана, — иначе ERR-PREARRIVAL-011 или -012.

    Последнее слово — у `transfer_pre_registration`: она сверяет хэш под замком."""
    await form_config()
    async with session_scope() as session:
        form, _ = await _open_form(session, invite_id)
        if form.content_sha256 != shown_sha256:
            raise form_changed()


async def mark_form_reviewed(
    invite_id: uuid.UUID, *, shown_sha256: str, actor_user_id: uuid.UUID
) -> None:
    """«Просмотрено»: отметка, ответы остаются до своего срока. Гость отправил анкету заново
    после показа — ERR-PREARRIVAL-012: новых ответов сотрудник ещё не видел."""
    await form_config()
    async with session_scope() as session:
        form, _ = await _open_form(session, invite_id, lock=True)
        if form.content_sha256 != shown_sha256:
            raise form_changed()
        if form.reviewed_at is None:
            form.reviewed_at = utc_now()
    logger.info(
        "pre_registration_reviewed", invite_id=str(invite_id), actor_user_id=str(actor_user_id)
    )


def transfer_subject(invite_id: uuid.UUID, shown_sha256: str) -> ConfirmationSubject:
    """Что подтверждает «Сверено с документом и внесено в Opera»: анкету с этими данными."""
    return ConfirmationSubject(
        tenant_id=current_tenant_id(),
        record_id=invite_id,
        action=ACTION_TRANSFER,
        content_sha256=shown_sha256,
    )


async def _open_form(
    session: AsyncSession, invite_id: uuid.UUID, *, lock: bool = False
) -> tuple[PreRegistration, ArrivalInvite]:
    statement = _OPEN_FORMS.where(PreRegistration.invite_id == invite_id)
    if lock:
        statement = statement.with_for_update(of=PreRegistration)
    row = (await session.execute(statement)).first()
    if row is None:
        raise form_closed()
    form, invite = row
    return form, invite


def _answers(form: PreRegistration) -> StoredAnswers:
    assert form.payload_ciphertext is not None  # CHECK: есть ровно у `submitted`
    return StoredAnswers.model_validate_json(
        decrypt_field(form.payload_ciphertext, payload_aad(form.invite_id))
    )


def _submitted(form: PreRegistration, invite: ArrivalInvite) -> SubmittedForm:
    try:
        answers = _answers(form)
    except AppError as error:
        if error.code != ERR_FIELD_KEY:
            raise
        answers = None  # WARNING с кодом уже написал `decrypt_field`
    has_document = answers is not None and answers.document is not None
    return SubmittedForm(
        invite_id=form.invite_id,
        booking_ref=invite.booking_ref,
        arrival_date=invite.arrival_date,
        submissions=form.submissions,
        submitted_at=form.submitted_at,
        reviewed_at=form.reviewed_at,
        arrival_time=answers.arrival_time if answers is not None else None,
        requests=answers.requests if answers is not None else (),
        has_document=has_document,
        review_sha256=None if answers is None or has_document else form.content_sha256,
    )


def _desk_order(form: SubmittedForm) -> tuple[date, int, str]:
    time_order = len(_TIME_ORDER) if form.arrival_time is None else _TIME_ORDER[form.arrival_time]
    return form.arrival_date, time_order, form.booking_ref
