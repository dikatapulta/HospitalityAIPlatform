"""Карточка дела о жалобе в очереди службы жалоб (spec 0119 §2–§4).

Дело живёт в модуле `feedback`, очередь, лестница и сигнал — здесь: на каждое дело
заведена заявка `origin = complaint`. Она нейтральная — «Жалоба №14 — откройте дело» или
«…— гость просит подойти» и номер комнаты: её видят ресепшен, чат службы и экран телефона,
поэтому слов гостя, причины и места в аргументах нет вовсе — утечь нечему.

Двигает карточку только дело. Действия очереди (взять, закрыть, передать, направить,
вернуть) по ней отвечают ERR-REQUESTS-013 в самом домене (`service.ensure_not_complaint`):
кабинет и чат службы зовут одни и те же функции. Отдельный файл — довод `payment.py`.
"""

from __future__ import annotations

import uuid
from typing import Final

from sqlalchemy.exc import IntegrityError

from hospitality.modules.requests.events import RequestInitiator
from hospitality.modules.requests.models import (
    CancelReason,
    RequestStatus,
    ServiceRequest,
    ServiceRequestOrigin,
)
from hospitality.modules.requests.schemas import (
    ActingUser,
    ServiceRequestCreate,
    ServiceRequestRead,
)
from hospitality.modules.requests.service import (
    _DAILY_NUMBER_CONSTRAINT,
    _MAX_DAILY_NUMBER_ATTEMPTS,
    _OPEN_STATUSES,
    _apply_status_change,
    _get_request_or_raise,
    _insert_request,
    log_request_created,
    log_status_changed,
)
from hospitality.shared.db import session_scope
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

# Текст персоналу (spec 0119 §3): номер — дела, а не дневной `#N` заявки.
_CARD_SUMMARY: Final = "Жалоба №{number} — откройте дело"
# Гость ждёт человека, а карточку слышат и те, кому дело закрыто: им — что сделать.
_CARD_SUMMARY_WANTS_PERSON: Final = "Жалоба №{number} — гость просит подойти"


async def open_complaint_card(
    card_id: uuid.UUID,
    *,
    category_id: uuid.UUID,
    complaint_number: int,
    room_number: str | None,
    is_urgent: bool,
    guest_wants_person: bool = False,
    acting_user: ActingUser | None = None,
    replaces: uuid.UUID | None = None,
) -> ServiceRequestRead:
    """Завести карточку дела; `card_id` выбирает дело заранее (Р-3 spec 0038).

    Идемпотентна по `card_id` (P-8): карточка уже есть — она и возвращается. `replaces` —
    прежняя карточка того же дела: ещё открытая отменяется как дубль той же транзакцией,
    поэтому у дела в очереди всегда одна карточка. Так дело становится срочным: срочность
    ставится только при создании заявки. `guest_wants_person` — текст карточки говорит, что
    гость просит подойти. `acting_user` — сотрудник, записавший жалобу:
    строка журнала «Создана вручную», как у формы кабинета.
    """
    summary = _CARD_SUMMARY_WANTS_PERSON if guest_wants_person else _CARD_SUMMARY
    for attempt in range(_MAX_DAILY_NUMBER_ATTEMPTS):
        try:
            async with session_scope() as session:
                existing = await session.get(ServiceRequest, card_id)
                if existing is not None:
                    return ServiceRequestRead.model_validate(existing)
                replaced: tuple[ServiceRequest, RequestStatus] | None = None
                if replaces is not None:
                    previous = await _get_request_or_raise(session, replaces, for_update=True)
                    if previous.status in _OPEN_STATUSES:
                        replaced = await _apply_status_change(
                            session,
                            replaces,
                            RequestStatus.CANCELLED,
                            cancel_reason=CancelReason.DUPLICATE,
                            from_complaint=True,
                        )
                card, category = await _insert_request(
                    session,
                    ServiceRequestCreate(
                        category_id=category_id,
                        origin=ServiceRequestOrigin.COMPLAINT,
                        summary=summary.replace("{number}", str(complaint_number)),
                        room_number=room_number,
                        is_urgent=is_urgent,
                    ),
                    request_id=card_id,
                    acting_user=acting_user,
                )
        except IntegrityError as error:
            if (
                _DAILY_NUMBER_CONSTRAINT not in str(error)
                or attempt == _MAX_DAILY_NUMBER_ATTEMPTS - 1
            ):
                raise
            logger.info("daily_number_collision_retry", attempt=attempt + 1)
            continue
        if replaced is not None:
            log_status_changed(*replaced)
        log_request_created(card, category)
        return ServiceRequestRead.model_validate(card)
    raise AssertionError("unreachable: цикл выше либо возвращает, либо пробрасывает")


async def move_complaint_card(
    card_id: uuid.UUID,
    new_status: RequestStatus,
    *,
    acting_user: ActingUser,
    cancel_reason: CancelReason | None = None,
    resolution_note: str | None = None,
) -> ServiceRequestRead:
    """Перевести карточку дела: та же карта переходов, событие и строка журнала, что у
    `change_request_status`. Не карточка жалобы — `ValueError`: обходом запрета очереди
    эта функция не служит. Право и порядок записи — у дела (`modules/feedback`)."""
    async with session_scope() as session:
        card = await _get_request_or_raise(session, card_id, for_update=True)
        if card.origin is not ServiceRequestOrigin.COMPLAINT:
            raise ValueError(f"request {card_id} is not a complaint card")
        moved, old_status = await _apply_status_change(
            session,
            card_id,
            new_status,
            resolution_note=resolution_note,
            cancel_reason=cancel_reason,
            initiator=RequestInitiator.STAFF,
            acting_user=acting_user,
            from_complaint=True,
        )
    log_status_changed(moved, old_status, RequestInitiator.STAFF)
    return ServiceRequestRead.model_validate(moved)
