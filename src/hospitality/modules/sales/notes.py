"""История общения (spec 0098 §7, Н-4): «Записать» звонок, встречу или показ — строка ленты запроса.

Записывает ведущий отдел запроса (`work`), и у закрытого запроса тоже: «как прошла группа»
пишут после выезда. «С кем» — контакт одного из клиентов сделки или словами; «о чём» и «что
обещали» — шифртекст с AAD строки (`platform/field_encryption`), как «Что помнить». Обещание со
сроком — ручная задача записавшему той же транзакцией (§8): срок считается как у «Поставить
задачу» (`tasks.task_due`), в прошлом — ERR-SALES-007. Время звонка в будущем — 422: будущее
ставят задачей. В обезличенную ленту запись не ложится (002): проход её больше не обезличит.

Сроки и стирание: тексты уходят с лентой запроса (`scrub.scrub_inquiries`) и по запросу
субъекта (`erasure.py`) — записи с его контактом и те, где он назван в тексте: текст шифрован,
поиск идёт по расшифрованному в памяти, как у суперадмина в выдаче.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Collection, Sequence
from datetime import datetime, time, timedelta
from typing import Any, Final, cast

from pydantic import BaseModel
from sqlalchemy import ColumnElement, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    ERR_SALES_DUE_DATE_PAST,
    acting,
    load_inquiry,
    sales_config,
)
from hospitality.modules.sales.client_models import SalesContact
from hospitality.modules.sales.mail_feed import require_live_feed
from hospitality.modules.sales.models import SalesInquiry
from hospitality.modules.sales.schemas import SalesActor
from hospitality.modules.sales.task_models import SalesTask, TaskRule
from hospitality.modules.sales.tasks import task_due
from hospitality.modules.sales.timeline_models import NOTES_TABLE, SalesNote
from hospitality.modules.sales.timeline_schemas import NoteCreate, NoteRead
from hospitality.platform.config import TenantConfig
from hospitality.platform.field_encryption import decrypt_field, encrypt_field, field_aad
from hospitality.platform.sales_access import SalesPermission
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

_TEXT_COLUMNS: Final = ("with_whom_ciphertext", "about_ciphertext", "promise_ciphertext")
# Часы устройства менеджера и сервера расходятся — «только что» не должно стать «в будущем».
_CLOCK_SLACK: Final = timedelta(minutes=5)
_NOON: Final = time(12, 0)
_NOT_DIGIT: Final = re.compile(r"\D")
_PHONE_TAIL: Final = 10


def _invalid(message: str) -> AppError:
    return AppError(code=VALIDATION_ERROR_CODE, message=message, status_code=422)


def _aad(note_id: uuid.UUID, column: str) -> str:
    return field_aad(current_tenant_id(), NOTES_TABLE, note_id, column)


def _seal(note_id: uuid.UUID, column: str, value: str | None) -> bytes | None:
    return encrypt_field(value, _aad(note_id, column)) if value else None


def _open(row: SalesNote, column: str) -> str | None:
    blob: bytes | None = getattr(row, column)
    return decrypt_field(blob, _aad(row.id, column)) if blob is not None else None


def note_read(row: SalesNote) -> NoteRead:
    return NoteRead(
        id=row.id,
        kind=row.kind,
        happened_at=row.happened_at,
        contact_id=row.contact_id,
        with_whom=_open(row, "with_whom_ciphertext"),
        about=_open(row, "about_ciphertext"),
        promise=_open(row, "promise_ciphertext"),
        promise_task_id=row.promise_task_id,
        created_by_user_id=row.created_by_user_id,
        on_behalf_of_user_id=row.on_behalf_of_user_id,
        anonymized=row.anonymized_at is not None,
    )


def _happened_at(data: NoteCreate, config: TenantConfig, now: datetime) -> datetime:
    """Без времени: сегодня — сейчас, прошлый день — полдень по поясу отеля."""
    if data.happened_time is not None:
        return datetime.combine(data.happened_on, data.happened_time, tzinfo=config.tzinfo)
    if data.happened_on == now.astimezone(config.tzinfo).date():
        return now
    return datetime.combine(data.happened_on, _NOON, tzinfo=config.tzinfo)


async def _check_contact(
    session: AsyncSession, inquiry: SalesInquiry, contact_id: uuid.UUID
) -> None:
    """Контакт — человек одного из клиентов сделки: заказчика, плательщика или получателя."""
    contact = await session.get(SalesContact, contact_id)
    parties = {inquiry.client_id, inquiry.payer_client_id, inquiry.recipient_client_id}
    if contact is None or contact.client_id not in parties:
        raise _invalid("Contact is not a person of this inquiry's clients")


async def record_note(actor: SalesActor, inquiry_id: uuid.UUID, data: NoteCreate) -> NoteRead:
    """«Записать»: строка ленты и, когда у обещания есть срок, задача записавшему."""
    config = await sales_config(actor)
    now = utc_now()
    happened_at = _happened_at(data, config, now)
    if happened_at > now + _CLOCK_SLACK:
        raise _invalid("A note is about what happened; plan the future with a task")
    due_at = None
    if data.promise and data.promise_due_on is not None:
        due_at = task_due(data.promise_due_on, data.promise_due_time, config, now)
        if due_at < now:
            raise AppError(code=ERR_SALES_DUE_DATE_PAST, message="Due in the past", status_code=422)
    async with session_scope() as session:
        inquiry = await load_inquiry(session, actor, inquiry_id, edit=True)
        require_live_feed(inquiry)
        if data.contact_id is not None:
            await _check_contact(session, inquiry, data.contact_id)
        behalf = actor.on_behalf_of(SalesPermission.WORK, inquiry.department)
        task_id = None
        if due_at is not None:
            task = SalesTask(
                rule=TaskRule.MANUAL,
                department=inquiry.department,
                inquiry_id=inquiry.id,
                assignee_user_id=actor.user_id,
                text=data.promise,
                due_at=due_at,
                created_by_user_id=actor.user_id,
                on_behalf_of_user_id=behalf,
            )
            session.add(task)
            await session.flush()
            task_id = task.id
        note_id = uuid.uuid4()
        row = SalesNote(
            id=note_id,
            inquiry_id=inquiry.id,
            kind=data.kind,
            happened_at=happened_at,
            contact_id=data.contact_id,
            with_whom_ciphertext=_seal(note_id, "with_whom_ciphertext", data.with_whom),
            about_ciphertext=_seal(note_id, "about_ciphertext", data.about),
            promise_ciphertext=_seal(note_id, "promise_ciphertext", data.promise),
            promise_task_id=task_id,
            created_by_user_id=actor.user_id,
            on_behalf_of_user_id=behalf,
        )
        session.add(row)
        await session.flush()
        read = note_read(row)
        department = inquiry.department
    logger.info(
        "sales.note_recorded",
        note_id=str(note_id),
        inquiry_id=str(inquiry_id),
        kind=data.kind.value,
        promise_task_id=str(task_id) if task_id else None,
        **acting(actor, department),
    )
    return read


async def notes_of(session: AsyncSession, inquiry_id: uuid.UUID) -> list[NoteRead]:
    rows = await session.scalars(
        select(SalesNote)
        .where(SalesNote.inquiry_id == inquiry_id)
        .order_by(SalesNote.happened_at, SalesNote.id)
    )
    return [note_read(row) for row in rows]


async def scrub_notes(session: AsyncSession, *conditions: ColumnElement[bool]) -> int:
    """Тексты записей и ссылка на контакт — NULL; вид, время и автор остаются ленте и отчёту.
    Повтор ничего не меняет (P-8). Вернуть число обезличенных записей."""
    if not conditions:
        return 0
    result = await session.execute(
        update(SalesNote)
        .where(SalesNote.anonymized_at.is_(None), or_(*conditions))
        .values(
            contact_id=None,
            with_whom_ciphertext=None,
            about_ciphertext=None,
            promise_ciphertext=None,
            anonymized_at=utc_now(),
        )
    )
    return cast("CursorResult[Any]", result).rowcount or 0


class FoundNote(BaseModel):
    """Запись общения, где человек — контакт или назван в тексте; выдача суперадмину."""

    id: uuid.UUID
    inquiry_id: uuid.UUID
    happened_at: datetime
    with_whom: str | None


def _clean(value: str | None) -> str:
    return " ".join((value or "").split()).lower()


def _needles(
    email: str | None, phone: str | None, name: str | None, iin: str | None
) -> tuple[list[str], list[str]]:
    """Что искать в тексте (почта, имя целиком — без регистра) и в его цифрах (телефон по
    последним цифрам, ИИН) — как в тексте ручной задачи (`erasure._task_filter`)."""
    words = [value for value in (_clean(email), _clean(name)) if value]
    digits = []
    if phone:
        digits.append(_NOT_DIGIT.sub("", phone)[-_PHONE_TAIL:])
    if iin:
        digits.append(iin)
    return words, digits


async def find_notes(
    session: AsyncSession,
    contact_ids: Collection[uuid.UUID],
    *,
    email: str | None,
    phone: str | None,
    name: str | None,
    iin: str | None,
) -> list[FoundNote]:
    """Не обезличенные записи с контактом человека или с ним в тексте."""
    words, digits = _needles(email, phone, name, iin)
    rows: Sequence[SalesNote] = list(
        await session.scalars(
            select(SalesNote)
            .where(SalesNote.anonymized_at.is_(None))
            .order_by(SalesNote.happened_at, SalesNote.id)
        )
    )
    found = []
    for row in rows:
        texts = [_open(row, column) or "" for column in _TEXT_COLUMNS]
        text = _clean(" ".join(texts))
        numbers = _NOT_DIGIT.sub("", " ".join(texts))
        if (
            row.contact_id in contact_ids
            or any(word in text for word in words)
            or any(number in numbers for number in digits)
        ):
            found.append(
                FoundNote(
                    id=row.id,
                    inquiry_id=row.inquiry_id,
                    happened_at=row.happened_at,
                    with_whom=texts[0] or None,
                )
            )
    return found
