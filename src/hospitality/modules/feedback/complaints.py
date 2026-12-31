"""Завести дело о жалобе или дописать в открытое (spec 0119 §4).

Две короткие транзакции. Первая пишет дело — под замком отеля: сквозной номер, повтор
отправки и «открытое дело этого диалога» решаются по одному разу. Вторая, под блокировкой
дела, заводит карточку (`complaint_card.settle_card`). Не вышла вторая — слова гостя уже
записаны, вызывающий получает ERR-COMPLAINT-006 и «передал» не говорит, а повтор того же
ключа дозаводит карточку.

У диалога одно открытое дело: отличить «о том же» от новой жалобы коду нечем, а лишнее
дело — лишний звонок и лишний вопрос гостю. Срочное сообщение — серьёзное или «позовите
человека» — в нём не прячется: карточка уже взята или не срочная — дело получает новую срочную
(взятая новое обращение не держит, spec 0039 §2.5). Стало тяжелее — берёт и причину нового.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any, Final

from sqlalchemy import func, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.feedback.complaint_access import (
    ERR_COMPLAINT_DISABLED,
    load_complaints_config,
)
from hospitality.modules.feedback.complaint_card import (
    demand_urgent_card,
    lock_complaint,
    settle_card,
)
from hospitality.modules.feedback.complaint_photos import add_photos_in
from hospitality.modules.feedback.complaint_read import read_complaint
from hospitality.modules.feedback.complaint_schemas import ComplaintCreate, ComplaintRead
from hospitality.modules.feedback.events import ComplaintOpened
from hospitality.modules.feedback.models import (
    Complaint,
    ComplaintCause,
    ComplaintRequest,
    ComplaintSeverity,
    ComplaintSource,
)
from hospitality.modules.feedback.severity import severity_of
from hospitality.modules.feedback.slots import feedback_slot
from hospitality.modules.requests import api as requests_api
from hospitality.platform.staff_services import RECEPTION_SERVICE_KEY
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.events import publish
from hospitality.shared.logging import get_logger
from hospitality.shared.pii import mask_payment_card_numbers
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

# Предел срочных карточек с формы без кода (spec 0119 §6).
MAX_URGENT_FORM_CARDS_PER_HOUR: Final = 5


@feedback_slot()
async def open_complaint(
    data: ComplaintCreate, *, acting_user: requests_api.ActingUser | None = None
) -> ComplaintRead:
    """Дело и карточка; повтор `client_key` — то же дело (P-8), второе сообщение диалога —
    дописка в открытое.

    `acting_user` — сотрудник, записавший со слов гостя (`source = staff`), и только он.
    Жалобы выключены — ERR-COMPLAINT-001 (404), но открытое дело дописывается и тогда.
    Карточка не завелась — ERR-COMPLAINT-006 (503): дело есть, людей ещё не позвали.
    """
    if (data.source is ComplaintSource.STAFF) != (acting_user is not None):
        raise ValueError("acting_user is required for source=staff and only for it")
    category = await _known_category(data.category_id)
    data = data.model_copy(
        update={
            "text": masked(data.text),
            "gist": masked(data.gist),
            "contact": masked(data.contact),
            "category_id": category.id if category is not None else None,
            "hides_conversation": (
                data.hides_conversation
                or data.cause is ComplaintCause.EMPLOYEE
                or (category is not None and category.key == RECEPTION_SERVICE_KEY)
            ),
        }
    )
    if data.source is not ComplaintSource.RATING and data.text is None and data.gist is None:
        raise ValueError("a complaint needs the guest's words")
    is_enabled = (await load_complaints_config()).enabled
    appended = False
    async with session_scope() as session:
        await _lock_hotel_complaints(session)
        row = await _case_of_key(session, data.client_key)
        if row is None:
            row = await _case_to_continue(session, data)
            appended = row is not None
            if row is None:
                if not is_enabled:
                    raise AppError(
                        code=ERR_COMPLAINT_DISABLED, message="Complaints are off", status_code=404
                    )
                row = await _insert(session, data, acting_user)
            else:
                await _append(row, data)
            await add_photos_in(session, row.id, data.photo_file_ids)
            if data.request_id is not None:
                await link_in(session, row.id, data.request_id)
            await publish(session, ComplaintOpened(complaint_id=row.id))
            _log_written(row, "complaint_appended" if appended else "complaint_opened")
        complaint_id = row.id
    await _call_staff(complaint_id, acting_user=acting_user, remind=appended)
    return await read_complaint(complaint_id)


def masked(value: str | None) -> str | None:
    """Текст без номеров карт (NG-3, spec 0031) — до записи; пустой — None."""
    if value is None or not value.strip():
        return None
    return mask_payment_card_numbers(value.strip())


async def link_in(session: AsyncSession, complaint_id: uuid.UUID, request_id: uuid.UUID) -> None:
    """Заявка при деле; повтор — без второй строки."""
    await session.execute(
        insert(ComplaintRequest)
        .values(
            id=uuid.uuid4(),
            tenant_id=current_tenant_id(),
            complaint_id=complaint_id,
            request_id=request_id,
            created_at=utc_now(),
        )
        .on_conflict_do_nothing(index_elements=["complaint_id", "request_id"])
    )


async def _call_staff(
    complaint_id: uuid.UUID, *, acting_user: requests_api.ActingUser | None, remind: bool
) -> None:
    """Карточка дела; гость дописал, а её уже взяли — напоминание: со второго звучит и
    менеджеру (spec 0070 §5)."""
    async with session_scope() as session:
        row = await lock_complaint(session, complaint_id)
        card = await settle_card(row, acting_user=acting_user)
    if remind and card.status is requests_api.RequestStatus.IN_PROGRESS:
        await requests_api.record_guest_reminder(card.id)


async def _lock_hotel_complaints(session: AsyncSession) -> None:
    """Один писатель новых дел на отель до конца транзакции — канон `payments._lock_reference`."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"complaints:{current_tenant_id()}"},
    )


async def _case_of_key(session: AsyncSession, client_key: str) -> Complaint | None:
    return (
        await session.scalars(
            select(Complaint).where(
                or_(
                    Complaint.client_key == client_key,
                    Complaint.appended_keys.contains([client_key]),
                )
            )
        )
    ).first()


async def _case_to_continue(session: AsyncSession, data: ComplaintCreate) -> Complaint | None:
    """Открытое дело, куда дописать: этого диалога или заведённое ключом `continues_key`."""
    query = select(Complaint).where(Complaint.closed_at.is_(None))
    if data.continues_key is not None:
        query = query.where(Complaint.client_key == data.continues_key)
    elif data.conversation_id is not None:
        query = query.where(Complaint.conversation_id == data.conversation_id)
    else:
        return None
    return (
        await session.scalars(query.order_by(Complaint.number.desc()).limit(1).with_for_update())
    ).first()


async def _insert(
    session: AsyncSession, data: ComplaintCreate, acting_user: requests_api.ActingUser | None
) -> Complaint:
    severity = severity_of(data.cause, (data.text, data.gist), raised=data.is_serious)
    fields: dict[str, Any] = data.model_dump(
        exclude={"continues_key", "is_serious", "photo_file_ids", "request_id"}
    )
    is_urgent = data.wants_person or severity is ComplaintSeverity.SERIOUS
    if is_urgent and data.source is ComplaintSource.QR_FORM:
        is_urgent = await _form_may_ring(session)
    row = Complaint(
        id=uuid.uuid4(),
        number=(await session.scalar(select(func.max(Complaint.number))) or 0) + 1,
        severity=severity,
        card_request_id=uuid.uuid4(),
        card_urgent=is_urgent,
        created_by_user_id=acting_user.user_id if acting_user is not None else None,
        created_by_display_name=acting_user.display_name if acting_user is not None else None,
        **fields,
    )
    session.add(row)
    await session.flush()
    return row


async def _form_may_ring(session: AsyncSession) -> bool:
    """Срочных карточек с формы — не больше `MAX_URGENT_FORM_CARDS_PER_HOUR` за час: форму
    заполняет кто угодно, и пачка «пожаров» не должна звонить менеджеру всю ночь. Сверх предела
    карточка обычная, а тяжесть дела — прежняя. Счёт точный: дела пишут под замком отеля."""
    recent = await session.scalar(
        select(func.count())
        .select_from(Complaint)
        .where(
            Complaint.source == ComplaintSource.QR_FORM,
            Complaint.card_urgent.is_(True),
            Complaint.created_at > utc_now() - timedelta(hours=1),
        )
    )
    if (recent or 0) < MAX_URGENT_FORM_CARDS_PER_HOUR:
        return True
    logger.warning("complaint_form_urgent_capped", limit=MAX_URGENT_FORM_CARDS_PER_HOUR)
    return False


async def _append(row: Complaint, data: ComplaintCreate) -> None:
    """Дописать слова гостя; сообщение срочное, а карточка сейчас не звонит — новая срочная."""
    row.appended_keys = [*row.appended_keys, data.client_key]
    row.text = _joined(row.text, data.text)
    row.gist = _joined(row.gist, data.gist)
    row.translation_ru = None  # перевод старых слов: подписчик `complaint.opened` сделает новый
    row.category_id = row.category_id or data.category_id
    row.room_number = row.room_number or data.room_number
    severity = severity_of(data.cause, (data.text, data.gist), raised=data.is_serious)
    is_serious = severity is ComplaintSeverity.SERIOUS
    if is_serious and row.severity is ComplaintSeverity.NORMAL:
        row.severity = ComplaintSeverity.SERIOUS
        if data.cause is not ComplaintCause.OTHER:
            row.cause = data.cause
        row.category_id = data.category_id or row.category_id
    row.wants_person = row.wants_person or data.wants_person
    row.hides_conversation = row.hides_conversation or data.hides_conversation
    if (is_serious or data.wants_person) and not await _is_ringing(row):
        demand_urgent_card(row)


async def _is_ringing(row: Complaint) -> bool:
    """Срочная и невзятая карточка уже зовёт службу жалоб, ресепшен и менеджера (или позовёт,
    как только заведётся). Взять её до конца транзакции нельзя: строка дела заблокирована."""
    if not row.card_urgent or not row.card_created:
        return row.card_urgent
    card = await requests_api.get_request(row.card_request_id)
    return card.status is requests_api.RequestStatus.NEW


def _joined(before: str | None, added: str | None) -> str | None:
    return "\n".join(part for part in (before, added) if part) or None


async def _known_category(
    category_id: uuid.UUID | None,
) -> requests_api.RequestCategoryRead | None:
    """Служба отеля или None: незнакомая не повод потерять жалобу."""
    if category_id is None:
        return None
    for category in await requests_api.list_categories():
        if category.id == category_id:
            return category
    logger.warning("complaint_unknown_category", category_id=str(category_id))
    return None


def _log_written(row: Complaint, event: str) -> None:
    """Без слов гостя, места и комнаты (spec 0119 §4)."""
    logger.info(
        event,
        complaint_id=str(row.id),
        source=row.source.value,
        cause=row.cause.value,
        severity=row.severity.value,
    )
