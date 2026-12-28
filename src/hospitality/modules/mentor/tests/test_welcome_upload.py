"""Загрузка курса Welcome-тренинга и правка людей (spec 0118 §3, §9): живой Postgres, песочница
и Fake-хранилище."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any, Protocol

import pytest
from pydantic import ValidationError
from sqlalchemy import text

from hospitality.modules.mentor import welcome_upload
from hospitality.modules.mentor.api import (
    ERR_MENTOR_WELCOME_ARCHIVE,
    ERR_MENTOR_WELCOME_CHANGED,
    ERR_MENTOR_WELCOME_MISSING,
    ERR_MENTOR_WELCOME_UNAVAILABLE,
    WelcomePerson,
    WelcomePersonEdit,
    clear_welcome_person,
    edit_welcome_person,
    get_welcome_course,
    list_welcome_people,
    read_welcome_photo,
    read_welcome_step,
    replace_welcome_course,
    set_welcome_newcomers_since,
)
from hospitality.modules.mentor.tests.conftest import make_user
from hospitality.modules.mentor.tests.welcome_data import (
    COURSE,
    LOBBY,
    PHOTOS,
    SERVICES,
    archive,
    newcomer,
    photo,
    upload,
)
from hospitality.platform.files import FilePurpose, store_upload
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

Tenants = tuple[uuid.UUID, uuid.UUID]
TABLES = ("courses", "images", "people", "learners", "steps", "attempts", "tasks")


class FakeFileStorageAdapter(Protocol):
    """Fake-адаптер хранилища из фикстуры `fake_file_storage` — модуль не импортирует
    `integrations` и в тестах (контракт import-linter)."""

    def keys(self) -> list[str]: ...


async def _refused(files: dict[str, bytes | str]) -> str:
    with pytest.raises(AppError) as raised:
        await replace_welcome_course(
            archive(files), service_names=SERVICES, uploaded_by_user_id=await make_user("М")
        )
    assert (raised.value.code, raised.value.status_code) == (ERR_MENTOR_WELCOME_ARCHIVE, 422)
    return raised.value.message


async def _person(position: str = "Управляющий") -> WelcomePerson:
    return next(p for p in await list_welcome_people() if p.position == position)


async def test_upload_stores_course_photos_and_people(
    two_tenants: Tenants, fake_file_storage: FakeFileStorageAdapter
) -> None:
    tenant_a, tenant_b = two_tenants
    with tenant_context(tenant_a):
        result = await replace_welcome_course(
            archive({"курс/course.md": COURSE, "курс/читать.docx": "x", **PHOTOS}),
            service_names=SERVICES,
            uploaded_by_user_id=await make_user("Менеджер"),
        )
        assert (result.edition, result.step_count, result.question_count) == (1, 3, 3)
        assert (result.task_count, result.kept_positions) == (2, ())
        assert result.unused_files == ("курс/читать.docx",)
        stored = await get_welcome_course()
        assert stored is not None and stored.course.title == "Добро пожаловать в «Пример»"
        manager, senior = await list_welcome_people()
        assert (manager.full_name, manager.edited) == ("Анна Примерова", False)
        assert (senior.full_name, senior.photo_file_id) == ("Борис Образцов", None)
        assert manager.photo_file_id is not None
        portrait = await read_welcome_photo(manager.photo_file_id)
        assert (portrait.meta.purpose, portrait.meta.content_type) == (
            FilePurpose.WELCOME_PHOTO,
            "image/webp",
        )
        # Имя файла у менеджера бывает фамилией — в узел оно не уходит.
        assert portrait.meta.original_name == "photo.webp"
    assert len(fake_file_storage.keys()) == 3
    with tenant_context(tenant_b):
        assert await get_welcome_course() is None
        with pytest.raises(AppError) as raised:
            await read_welcome_photo(manager.photo_file_id)
        assert raised.value.code == ERR_MENTOR_WELCOME_UNAVAILABLE
        with pytest.raises(AppError) as raised:
            await list_welcome_people()
        assert raised.value.code == ERR_MENTOR_WELCOME_MISSING


async def test_same_photos_are_not_encoded_again_and_replaced_ones_are_deleted(
    two_tenants: Tenants, fake_file_storage: FakeFileStorageAdapter
) -> None:
    with tenant_context(two_tenants[0]):
        await upload()
        await set_welcome_newcomers_since(datetime(2026, 12, 1, tzinfo=UTC))
        before = set(fake_file_storage.keys())
        assert (await upload(COURSE.replace("Короткий текст.", "Новый текст."))).edition == 2
        assert set(fake_file_storage.keys()) == before
        # Сменилось одно фото и ушло место с другим: два прежних файла удалены.
        text_without_place = COURSE.replace(" | canteen.png", "")
        await upload(text_without_place, {**PHOTOS, "lobby.png": photo((1, 2, 3))})
        after = set(fake_file_storage.keys())
        assert (len(after), len(after & before)) == (2, 1)
        stored = await get_welcome_course()
        assert stored is not None and stored.edition == 3
        assert stored.show_to_joined_since is not None  # настройка загрузку переживает


async def test_refused_archive_leaves_the_course_and_no_files(
    two_tenants: Tenants, fake_file_storage: FakeFileStorageAdapter
) -> None:
    with tenant_context(two_tenants[0]):
        await upload()
        before = set(fake_file_storage.keys())
        bad = {**PHOTOS, "lobby.png": photo((9, 9, 9)), "canteen.png": b"not an image"}
        cases: list[tuple[dict[str, bytes | str], str]] = [
            ({"course.md": COURSE, "lobby.png": LOBBY}, "строка 32: фото anna.png в архиве нет"),
            ({"course.md": COURSE, **bad}, "Файл course.md, строка 35: фото canteen.png: Такой"),
            ({"course.md": COURSE.replace("Ключ: hall\n", "")}, "строка 28: нет строки «Ключ"),
            ({"course.md": COURSE.encode("cp1251", "replace")}, "не в кодировке UTF-8"),
            ({"course.md": COURSE, "a/x.png": LOBBY, "b/X.png": LOBBY}, "два фото с именем"),
            ({"lobby.png": LOBBY}, "нет файла курса .md"),
        ]
        for files, message in cases:
            assert message in await _refused(files)
        with pytest.raises(AppError, match="Нужен обычный zip"):
            await replace_welcome_course(
                b"rar", service_names=SERVICES, uploaded_by_user_id=uuid.uuid4()
            )
        assert set(fake_file_storage.keys()) == before
        stored = await get_welcome_course()
        assert stored is not None and stored.edition == 1


@pytest.mark.parametrize("first_upload", [True, False])
async def test_second_of_two_simultaneous_uploads_is_refused(
    two_tenants: Tenants,
    fake_file_storage: FakeFileStorageAdapter,
    monkeypatch: pytest.MonkeyPatch,
    first_upload: bool,
) -> None:
    original = welcome_upload._store_portraits
    winner = COURSE.replace("Короткий текст.", "Победил другой менеджер.")

    async def while_other_manager_uploads(*args: Any, **kwargs: Any) -> Any:
        monkeypatch.setattr(welcome_upload, "_store_portraits", original)
        await upload(winner)
        return await original(*args, **kwargs)

    with tenant_context(two_tenants[0]):
        if not first_upload:
            await upload()
        monkeypatch.setattr(welcome_upload, "_store_portraits", while_other_manager_uploads)
        with pytest.raises(AppError) as raised:
            await upload(photos={**PHOTOS, "lobby.png": photo((7, 7, 7))})
        assert raised.value.code == ERR_MENTOR_WELCOME_CHANGED
        stored = await get_welcome_course()
        assert stored is not None
        assert stored.course.steps[0].cards[0].ru.blocks[0].text == "Победил другой менеджер."
        assert len(fake_file_storage.keys()) == 3  # фото проигравшей загрузки удалены


async def test_cabinet_edit_outlives_the_next_upload(
    two_tenants: Tenants, fake_file_storage: FakeFileStorageAdapter
) -> None:
    """Человека сменили или убрали в кабинете — старый архив его не возвращает (§9)."""
    with tenant_context(two_tenants[0]):
        editor = await make_user("Менеджер")
        await upload()
        manager, senior = await _person(), await _person("Старший смены")
        edited = await edit_welcome_person(
            manager.id,
            WelcomePersonEdit(full_name="  Вера Новая "),
            photo=photo((3, 3, 3)),
            edited_by_user_id=editor,
        )
        assert (edited.full_name, edited.edited) == ("Вера Новая", True)
        assert edited.photo_file_id not in (None, manager.photo_file_id)
        await clear_welcome_person(senior.id, edited_by_user_id=editor)
        assert len(fake_file_storage.keys()) == 3  # прежнее фото управляющей удалено

        result = await upload()
        assert result.kept_positions == ("Управляющий", "Старший смены")
        assert result.lost_positions == ()
        assert (await _person()).photo_file_id == edited.photo_file_id
        assert (await _person("Старший смены")).full_name is None
        # Должность и «с чем обращаться» новичок видит и без имени.
        step = await read_welcome_step(await newcomer("hall"), "hall")
        assert [(p.position, p.topics, p.full_name) for p in step.cards[0].people] == [
            ("Управляющий", "График", "Вера Новая"),
            ("Старший смены", "Замены", None),
        ]
        assert len(fake_file_storage.keys()) == 3
        # Место ушло из курса — уходит и человек с фото, даже правленый.
        gone = COURSE.replace("- Управляющий | Анна Примерова | График | anna.png\n", "")
        result = await upload(gone)
        assert (result.kept_positions, result.lost_positions) == (
            ("Старший смены",),
            ("Управляющий",),
        )
        assert [p.position for p in await list_welcome_people()] == ["Старший смены"]
        assert len(fake_file_storage.keys()) == 2


async def test_old_photo_does_not_stay_under_a_new_name(
    two_tenants: Tenants, fake_file_storage: FakeFileStorageAdapter
) -> None:
    with tenant_context(two_tenants[0]):
        editor = await make_user("Менеджер")
        await upload()
        manager = await _person()
        same = WelcomePersonEdit(full_name="Анна Примерова")
        kept = await edit_welcome_person(manager.id, same, edited_by_user_id=editor)
        assert kept.photo_file_id == manager.photo_file_id
        renamed = await edit_welcome_person(
            manager.id, WelcomePersonEdit(full_name="Вера Новая"), edited_by_user_id=editor
        )
        assert renamed.photo_file_id is None
        assert len(fake_file_storage.keys()) == 2
        with_photo = await edit_welcome_person(
            manager.id,
            WelcomePersonEdit(full_name="Вера Новая"),
            photo=LOBBY,
            edited_by_user_id=editor,
        )
        assert with_photo.photo_file_id is not None
        dropped = await edit_welcome_person(
            manager.id,
            WelcomePersonEdit(full_name="Вера Новая", drop_photo=True),
            edited_by_user_id=editor,
        )
        assert dropped.photo_file_id is None
        assert len(fake_file_storage.keys()) == 2
        with pytest.raises(AppError) as raised:
            await clear_welcome_person(uuid.uuid4(), edited_by_user_id=editor)
        assert (raised.value.code, raised.value.status_code) == (
            ERR_MENTOR_WELCOME_UNAVAILABLE,
            404,
        )
    for name in ("", "   ", "x" * 121, "Анна\nПримерова"):
        with pytest.raises(ValidationError):
            WelcomePersonEdit(full_name=name)


async def test_photo_door_gives_only_photos_of_the_course(
    two_tenants: Tenants, fake_file_storage: FakeFileStorageAdapter
) -> None:
    """По id чужого файла узла — документа гостя — эта дверь его не отдаёт."""
    with tenant_context(two_tenants[0]):
        await upload()
        foreign = await store_upload(FilePurpose.GUEST_DOCUMENT, LOBBY, "a.png")
        with pytest.raises(AppError) as raised:
            await read_welcome_photo(foreign.id)
        assert raised.value.status_code == 404
        step = await read_welcome_step(await newcomer(), "hotel")
        file_id = step.cards[0].photo_file_id
        assert file_id is not None
        assert (await read_welcome_photo(file_id)).meta.purpose == FilePurpose.WELCOME_PHOTO


async def test_rls_hides_every_table_of_another_hotel(
    two_tenants: Tenants, fake_file_storage: FakeFileStorageAdapter
) -> None:
    tenant_a, tenant_b = two_tenants
    user = await make_user("Новичок")
    with tenant_context(tenant_a):
        await upload()
        async with session_scope() as session:
            for statement in (
                "INSERT INTO mentor_welcome_learners (id, tenant_id, user_id)"
                " VALUES (gen_random_uuid(), :tenant, :user)",
                "INSERT INTO mentor_welcome_steps (id, tenant_id, user_id, step_key, card,"
                " step_digest) VALUES (gen_random_uuid(), :tenant, :user, 'hotel', 0, 'x')",
                "INSERT INTO mentor_welcome_attempts (id, tenant_id, user_id, questions_digest,"
                " pass_percent, choices, started_at)"
                " VALUES (gen_random_uuid(), :tenant, :user, 'x', 80, '[]', now())",
                "INSERT INTO mentor_welcome_tasks (id, tenant_id, user_id, task_key, done_at)"
                " VALUES (gen_random_uuid(), :tenant, :user, 'uniform', now())",
            ):
                await session.execute(text(statement), {"tenant": tenant_a, "user": user})
    for tenant, visible in ((tenant_b, False), (tenant_a, True)):
        with tenant_context(tenant):
            async with session_scope() as session:
                for table in TABLES:
                    name = f"mentor_welcome_{table}"
                    count = await session.scalar(text(f"SELECT count(*) FROM {name}"))  # noqa: S608
                    assert (count > 0) is visible, name
                    if not visible:
                        await session.execute(text(f"DELETE FROM {name}"))  # noqa: S608
