"""Люди и фото курса Welcome-тренинга в кабинете (spec 0118 §9).

Имя и фото — персональные данные: менеджер меняет их и убирает человека сразу, без загрузки
архива; должность и «с чем обращаться» остаются — новичку нужны они. Правка сильнее архива:
`edited_at` не даёт следующей загрузке вернуть прежнего человека. Прежнее фото удаляется вслед
за правкой. Правка идёт под блокировкой строки курса — по очереди с загрузкой.
"""

from __future__ import annotations

import hashlib
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.mentor.welcome_models import (
    MentorWelcomeImage,
    MentorWelcomePerson,
)
from hospitality.modules.mentor.welcome_schemas import WelcomePerson, WelcomePersonEdit
from hospitality.modules.mentor.welcome_store import require_course, unavailable
from hospitality.modules.mentor.welcome_upload import delete_quietly
from hospitality.platform.files import FilePurpose, StoredFile, read_file, store_upload
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

_PORTRAIT_NAME = "photo"  # имя файла менеджера бывает фамилией — в узел уходит нейтральное


async def list_welcome_people() -> list[WelcomePerson]:
    """Люди всех карточек — по порядку курса."""
    async with session_scope() as session:
        _, course = await require_course(session)
        rows = {
            (row.step_key, row.position): row
            for row in await session.scalars(select(MentorWelcomePerson))
        }
    slots = [
        (step.key, slot.position)
        for step in course.steps
        for card in step.cards
        for slot in card.ru.people
    ]
    return [_read(rows[slot]) for slot in slots if slot in rows]


async def edit_welcome_person(
    person_id: uuid.UUID,
    edit: WelcomePersonEdit,
    *,
    photo: bytes | None = None,
    edited_by_user_id: uuid.UUID,
) -> WelcomePerson:
    """Вписать имя и, если прислано, фото. Прежнее фото остаётся, только когда имя то же.

    Негодное фото — ERR-FILES-001/002, ничего не меняется; места нет — ERR-MENTOR-013 (404).
    """
    async with session_scope() as session:
        await _person(session, person_id)  # места нет — отказ до песочницы
    stored = None
    if photo is not None:
        stored = await store_upload(
            FilePurpose.WELCOME_PHOTO, photo, _PORTRAIT_NAME, uploaded_by_user_id=edited_by_user_id
        )
    try:
        async with session_scope() as session:
            row = await _person(session, person_id, lock=True)
            previous = row.photo_file_id
            if stored is not None:
                row.photo_file_id = stored.id
                row.photo_source_sha256 = hashlib.sha256(photo or b"").hexdigest()
            elif edit.drop_photo or row.full_name != edit.full_name:
                row.photo_file_id = row.photo_source_sha256 = None
            row.full_name, row.edited_at = edit.full_name, utc_now()
            await session.flush()
            result = _read(row)
    except BaseException:
        if stored is not None:
            await delete_quietly([stored.id])
        raise
    if previous is not None and previous != result.photo_file_id:
        await delete_quietly([previous])
    logger.info(
        "mentor_welcome_person_edited",
        person_id=str(person_id),
        has_photo=result.photo_file_id is not None,
        edited_by_user_id=str(edited_by_user_id),
    )
    return result


async def clear_welcome_person(person_id: uuid.UUID, *, edited_by_user_id: uuid.UUID) -> None:
    """Убрать человека: имени и фото нет, должность остаётся. Повтор ничего не меняет."""
    async with session_scope() as session:
        row = await _person(session, person_id, lock=True)
        previous = row.photo_file_id
        row.full_name = row.photo_file_id = row.photo_source_sha256 = None
        row.edited_at = utc_now()
    if previous is not None:
        await delete_quietly([previous])
    logger.info(
        "mentor_welcome_person_cleared",
        person_id=str(person_id),
        edited_by_user_id=str(edited_by_user_id),
    )


async def read_welcome_photo(file_id: uuid.UUID) -> StoredFile:
    """Фото курса или человека для выдачи (`files.file_response`). Файл, который курс не
    показывает, — ERR-MENTOR-013 (404): по id чужого файла узла его здесь не получить."""
    async with session_scope() as session:
        image = await session.scalar(
            select(MentorWelcomeImage.id).where(MentorWelcomeImage.file_id == file_id)
        )
        person = await session.scalar(
            select(MentorWelcomePerson.id).where(MentorWelcomePerson.photo_file_id == file_id)
        )
    if image is None and person is None:
        raise unavailable("no_such_photo", status_code=404)
    return await read_file(file_id)


async def _person(
    session: AsyncSession, person_id: uuid.UUID, *, lock: bool = False
) -> MentorWelcomePerson:
    await require_course(session, lock=lock)
    row: MentorWelcomePerson | None = await session.scalar(
        select(MentorWelcomePerson).where(MentorWelcomePerson.id == person_id)
    )
    if row is None:
        raise unavailable("no_such_person", status_code=404)
    return row


def _read(row: MentorWelcomePerson) -> WelcomePerson:
    return WelcomePerson(
        id=row.id,
        step_key=row.step_key,
        position=row.position,
        full_name=row.full_name,
        photo_file_id=row.photo_file_id,
        edited=row.edited_at is not None,
    )
