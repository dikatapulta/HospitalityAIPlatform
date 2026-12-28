"""Загрузка курса Welcome-тренинга архивом (spec 0118 §3, §9).

Порядок «фото, потом курс»: фото ложатся в узел файлов по одному (песочница узла держит два
файла разом, и вторая очередь — гостю), затем одна транзакция меняет курс, фото и людей.
Упало что угодно до неё — новые фото удаляются, прежний курс цел; заменённые и ненужные
фото удаляются после неё. Две загрузки разом различает номер редакции: вторая —
ERR-MENTOR-014. Прогресс сотрудников загрузка не трогает (§6).
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Final, NoReturn

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.mentor.welcome_cards import (
    PersonSeed,
    PhotoRef,
    WelcomeMarkupError,
)
from hospitality.modules.mentor.welcome_course import questions_of
from hospitality.modules.mentor.welcome_markup import ParsedWelcome, parse_welcome
from hospitality.modules.mentor.welcome_models import (
    MentorWelcomeCourse,
    MentorWelcomeImage,
    MentorWelcomePerson,
)
from hospitality.modules.mentor.welcome_schemas import WelcomeUpload
from hospitality.modules.mentor.welcome_store import (
    ERR_MENTOR_WELCOME_ARCHIVE,
    ERR_MENTOR_WELCOME_CHANGED,
    course_row,
)
from hospitality.platform.file_archive import ARCHIVE_MAX_BYTES, ArchiveError, ArchiveProblem
from hospitality.platform.file_sandbox import SandboxFailedError, unpack_archive_isolated
from hospitality.platform.files import (
    ERR_FILE_NOT_FOUND,
    ERR_FILE_STORAGE,
    ERR_FILE_TOO_LARGE,
    ERR_FILE_TYPE,
    FilePurpose,
    delete_file,
    store_upload,
)
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

_PHOTO_SUFFIXES: Final = frozenset({".jpg", ".jpeg", ".png", ".webp"})
# Имя файла у загрузившего бывает фамилией человека на фото — в узел уходит нейтральное.
_NEUTRAL_NAME: Final = "photo"
_ARCHIVE_TEXTS: Final = {
    ArchiveProblem.FORMAT: "Архив не открылся. Нужен обычный zip без пароля.",
    ArchiveProblem.SIZE: (
        f"Архив больше {ARCHIVE_MAX_BYTES // 1024 // 1024} МБ или в нём слишком много файлов. "
        "Уменьшите фото — хватит 1600 точек по длинной стороне."
    ),
}

type _Slot = tuple[str, str]  # ключ шага и должность


@dataclass(frozen=True)
class _Picture:
    data: bytes
    sha256: str


@dataclass(frozen=True)
class _Before:
    """Что уже лежит у отеля — чтобы не кодировать те же фото заново."""

    edition: int = 0
    images: Mapping[tuple[str, str], uuid.UUID] = field(default_factory=dict)  # (имя, сумма)
    # Люди, чьё фото не нужно: его сумма та же или место правили в кабинете (сумма `None`).
    people: Mapping[_Slot, str | None] = field(default_factory=dict)


@dataclass(frozen=True)
class _PeopleWritten:
    kept: list[str]  # должности, оставленные как в кабинете
    lost: list[str]  # должности, чья правка ушла вместе с местом
    orphans: list[uuid.UUID]  # файлы фото, которые больше не нужны


async def replace_welcome_course(
    archive: bytes, *, service_names: Mapping[str, str], uploaded_by_user_id: uuid.UUID | None
) -> WelcomeUpload:
    """Заменить курс отеля архивом; `service_names` — службы отеля, ключ → название;
    `uploaded_by_user_id` пуст у сида демо-отеля.

    Архив или разметка негодны — ERR-MENTOR-011 с файлом и строкой, прежний курс работает.
    Пока шла эта загрузка, курс заменил другой менеджер — ERR-MENTOR-014.
    """
    texts, pictures, others = _sort_files(await _unpack(archive))
    try:
        parsed = parse_welcome(texts, service_names=service_names)
        for ref in parsed.photos:
            if ref.name not in pictures:
                ref.line.fail(f"фото {ref.name} в архиве нет")
    except WelcomeMarkupError as error:
        _refuse_markup(error)
    before = await _load_before()
    added: list[uuid.UUID] = []
    try:
        images = await _store_images(parsed, pictures, before, added, uploaded_by_user_id)
        portraits = await _store_portraits(parsed, pictures, before, added, uploaded_by_user_id)
        async with session_scope() as session:
            edition = await _write_course(session, parsed, before, uploaded_by_user_id)
            replaced = await _write_images(session, images)
            people = await _write_people(session, parsed, pictures, portraits)
    except WelcomeMarkupError as error:
        await delete_quietly(added)
        _refuse_markup(error)
    except BaseException:
        await delete_quietly(added)
        raise
    await delete_quietly([*replaced, *people.orphans])
    course = parsed.course
    named = {ref.name for ref in parsed.photos}
    unused = [name for name in pictures if name not in named]
    logger.info(
        "mentor_welcome_course_replaced",
        edition=edition,
        steps=len(course.steps),
        photos=len(named),
        photos_encoded=len(added),
        people_kept=len(people.kept),
        people_edits_lost=len(people.lost),
        uploaded_by_user_id=None if uploaded_by_user_id is None else str(uploaded_by_user_id),
    )
    return WelcomeUpload(
        edition=edition,
        title=course.title,
        step_count=len(course.steps),
        question_count=len(questions_of(course.steps)),
        task_count=len(course.tasks),
        kept_positions=tuple(people.kept),
        lost_positions=tuple(people.lost),
        unused_files=(*unused, *others),
    )


async def delete_quietly(file_ids: Iterable[uuid.UUID]) -> None:
    """Удалить файлы фото; не вышло — WARNING, а не исключение поверх сделанного (канон
    `memos.attachments.delete_file_quietly`)."""
    for file_id in file_ids:
        try:
            await delete_file(file_id)
        except Exception as exc:
            if isinstance(exc, AppError) and exc.code == ERR_FILE_NOT_FOUND:
                continue
            logger.warning(
                "mentor_welcome_photo_cleanup_failed", file_id=str(file_id), exc_info=True
            )


async def _unpack(archive: bytes) -> list[tuple[str, bytes]]:
    try:
        return await unpack_archive_isolated(archive)
    except ArchiveError as exc:
        logger.warning(
            "mentor_welcome_archive_refused",
            error_code=ERR_MENTOR_WELCOME_ARCHIVE,
            problem=exc.problem.value,
        )
        raise _archive_error(_ARCHIVE_TEXTS[exc.problem]) from exc
    except SandboxFailedError as exc:
        logger.warning(
            "mentor_welcome_sandbox_failed", error_code=ERR_FILE_STORAGE, detail=str(exc)
        )
        raise AppError(
            code=ERR_FILE_STORAGE,
            message="Не удалось прочитать архив. Попробуйте ещё раз чуть позже.",
            status_code=503,
        ) from exc


def _sort_files(
    files: Sequence[tuple[str, bytes]],
) -> tuple[list[tuple[str, str]], dict[str, _Picture], list[str]]:
    """Тексты курса, фото по имени в нижнем регистре и всё остальное."""
    texts: list[tuple[str, str]] = []
    pictures: dict[str, _Picture] = {}
    others: list[str] = []
    for path, data in files:
        file = PurePosixPath(path)
        suffix = file.suffix.lower()
        if suffix == ".md":
            try:
                texts.append((path, data.decode("utf-8")))
            except UnicodeDecodeError as exc:
                raise _archive_error(
                    f"Файл {path}: текст не в кодировке UTF-8. Пересохраните его в UTF-8."
                ) from exc
        elif suffix in _PHOTO_SUFFIXES:
            name = file.name.casefold()
            if name in pictures:
                raise _archive_error(f"В архиве два фото с именем {file.name}. Переименуйте одно.")
            pictures[name] = _Picture(data, hashlib.sha256(data).hexdigest())
        else:
            others.append(path)
    return texts, pictures, others


def _archive_error(message: str) -> AppError:
    # Текст — менеджеру на экран: файл и строку одной надписью на код не назвать.
    return AppError(code=ERR_MENTOR_WELCOME_ARCHIVE, message=message, status_code=422)


def _refuse_markup(error: WelcomeMarkupError) -> NoReturn:
    # WARNING, а не ERROR: ошибка в файле менеджера, а не сбой (как `service._parse`).
    logger.warning(
        "mentor_welcome_markup_error",
        error_code=ERR_MENTOR_WELCOME_ARCHIVE,
        file_name=error.file_name,
        line=error.line,
    )
    raise _archive_error(str(error)) from error


async def _load_before() -> _Before:
    async with session_scope() as session:
        row = await course_row(session)
        if row is None:
            return _Before()
        images = await session.scalars(select(MentorWelcomeImage))
        people = await session.scalars(select(MentorWelcomePerson))
        return _Before(
            edition=row.edition,
            images={(image.name, image.source_sha256): image.file_id for image in images},
            people={
                (person.step_key, person.position): person.photo_source_sha256
                if person.edited_at is None
                else None
                for person in people
                if person.edited_at is not None or person.photo_file_id is not None
            },
        )


async def _store_images(
    parsed: ParsedWelcome,
    pictures: Mapping[str, _Picture],
    before: _Before,
    added: list[uuid.UUID],
    user_id: uuid.UUID | None,
) -> dict[str, tuple[str, uuid.UUID]]:
    """Имя фото курса → сумма и файл: прежний, если фото то же, иначе новый."""
    lines = {ref.name: ref for ref in reversed(parsed.photos)}
    result: dict[str, tuple[str, uuid.UUID]] = {}
    for name in parsed.course.image_names:
        picture = pictures[name]
        file_id = before.images.get((name, picture.sha256))
        if file_id is None:
            file_id = await _store(lines[name], picture, added, user_id)
        result[name] = (picture.sha256, file_id)
    return result


async def _store_portraits(
    parsed: ParsedWelcome,
    pictures: Mapping[str, _Picture],
    before: _Before,
    added: list[uuid.UUID],
    user_id: uuid.UUID | None,
) -> dict[_Slot, uuid.UUID]:
    """Новые фото людей: у каждого места свой файл — удаление одного не трогает другого."""
    result: dict[_Slot, uuid.UUID] = {}
    for person in parsed.people:
        slot = (person.step_key, person.position)
        if person.photo is None:
            continue
        picture = pictures[person.photo]
        if slot in before.people and before.people[slot] in (None, picture.sha256):
            continue
        ref = PhotoRef(person.photo, person.line)
        result[slot] = await _store(ref, picture, added, user_id)
    return result


async def _store(
    ref: PhotoRef, picture: _Picture, added: list[uuid.UUID], user_id: uuid.UUID | None
) -> uuid.UUID:
    """Фото в узел файлов; не картинка или велико — ошибка со строкой курса, где оно названо."""
    try:
        stored = await store_upload(
            FilePurpose.WELCOME_PHOTO, picture.data, _NEUTRAL_NAME, uploaded_by_user_id=user_id
        )
    except AppError as exc:
        if exc.code not in (ERR_FILE_TOO_LARGE, ERR_FILE_TYPE):
            raise
        ref.line.fail(f"фото {ref.name}: {exc.message}")
    added.append(stored.id)
    return stored.id


async def _write_course(
    session: AsyncSession, parsed: ParsedWelcome, before: _Before, user_id: uuid.UUID | None
) -> int:
    """Строка курса под блокировкой; редакция уже не та, что в начале загрузки, — отказ."""
    row = await course_row(session, lock=True)
    edition = before.edition + 1
    values = {
        "edition": edition,
        "document": parsed.course.model_dump(mode="json"),
        "uploaded_by_user_id": user_id,
        "uploaded_at": utc_now(),
    }
    if row is None:
        created = await session.scalar(
            insert(MentorWelcomeCourse)
            .values(id=uuid.uuid4(), **values)
            .on_conflict_do_nothing(index_elements=["tenant_id"])
            .returning(MentorWelcomeCourse.id)
        )
        if created is None:
            raise _changed()
    elif row.edition != before.edition:
        raise _changed()
    else:
        for name, value in values.items():
            setattr(row, name, value)
    return edition


def _changed() -> AppError:
    logger.warning("mentor_welcome_upload_conflict", error_code=ERR_MENTOR_WELCOME_CHANGED)
    return AppError(
        code=ERR_MENTOR_WELCOME_CHANGED,
        message="Welcome course was replaced while this upload was running",
        status_code=409,
    )


async def _write_images(
    session: AsyncSession, images: Mapping[str, tuple[str, uuid.UUID]]
) -> list[uuid.UUID]:
    """Фото курса по именам; вернуть файлы, которые больше не нужны."""
    orphans: list[uuid.UUID] = []
    rows = {row.name: row for row in await session.scalars(select(MentorWelcomeImage))}
    for name, row in rows.items():
        if name not in images:
            orphans.append(row.file_id)
            await session.delete(row)
    for name, (sha256, file_id) in images.items():
        existing = rows.get(name)
        if existing is None:
            session.add(MentorWelcomeImage(name=name, source_sha256=sha256, file_id=file_id))
        elif existing.file_id != file_id:
            orphans.append(existing.file_id)
            existing.source_sha256, existing.file_id = sha256, file_id
    return orphans


async def _write_people(
    session: AsyncSession,
    parsed: ParsedWelcome,
    pictures: Mapping[str, _Picture],
    portraits: Mapping[_Slot, uuid.UUID],
) -> _PeopleWritten:
    """Люди по местам курса; место узнаётся по шагу и должности буква в букву."""
    kept: list[str] = []
    lost: list[str] = []
    orphans: list[uuid.UUID] = []
    rows = {
        (row.step_key, row.position): row
        for row in await session.scalars(select(MentorWelcomePerson))
    }
    seeds = {(seed.step_key, seed.position): seed for seed in parsed.people}
    for slot, row in rows.items():
        if slot not in seeds:
            if row.photo_file_id is not None:
                orphans.append(row.photo_file_id)
            if row.edited_at is not None:
                lost.append(row.position)
            await session.delete(row)
    for slot, seed in seeds.items():
        existing = rows.get(slot)
        portrait = portraits.get(slot)
        if existing is not None and existing.edited_at is not None:
            kept.append(seed.position)
            if portrait is not None:  # место поправили, пока шла загрузка
                orphans.append(portrait)
            continue
        if existing is None:
            existing = MentorWelcomePerson(step_key=seed.step_key, position=seed.position)
            session.add(existing)
        orphans += _fill_person(existing, seed, pictures, portrait)
    return _PeopleWritten(kept=kept, lost=lost, orphans=orphans)


def _fill_person(
    row: MentorWelcomePerson,
    seed: PersonSeed,
    pictures: Mapping[str, _Picture],
    portrait: uuid.UUID | None,
) -> list[uuid.UUID]:
    """Имя и фото из архива; вернуть прежнее фото, если его сменили или убрали."""
    row.full_name = seed.full_name
    previous = row.photo_file_id
    if seed.photo is None:
        row.photo_file_id = row.photo_source_sha256 = None
    elif portrait is not None:
        row.photo_file_id, row.photo_source_sha256 = portrait, pictures[seed.photo].sha256
    else:
        return []  # фото то же — файл прежний
    return [] if previous is None else [previous]
