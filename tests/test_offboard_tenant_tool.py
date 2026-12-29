"""Команда оффбординга `tools/offboard_tenant` (spec 0113 §2, §5): сухой прогон, отказ на чужом
коде, удаление, черновик подтверждения и выгрузка — на двух выдуманных отелях.

Засев трогает таблицы, где удаление могло бы сорваться: пары с `ON DELETE RESTRICT` между
тенантными таблицами (позиции заказа в номер → раздел меню, назначение графика → график) и
строку с внешним ключом на учётку без каскада (`department_owners`): каскад от `tenants` обязан
унести их раньше, чем удаляется учётка. Соседний отель после удаления — до строки прежний.
"""

# ruff: noqa: F811

from __future__ import annotations

import io
import uuid
import zipfile
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text, update

from hospitality.app import create_app
from hospitality.integrations.file_storage import FakeFileStorageAdapter
from hospitality.modules.guests.api import StayCheckIn, check_in
from hospitality.modules.requests import api as requests_api
from hospitality.platform import tenant_offboarding
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import StaffRole, Tenant, TenantMembership, User
from hospitality.platform.tenant_offboarding import (
    OffboardingIncompleteError,
    count_hotel_data,
    find_hotel,
)
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.ports.file_storage import build_storage_key, set_file_storage
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal.tests.conftest import _fake_rate_limit  # noqa: F401
from hospitality.tools import offboard_tenant
from hospitality.tools.offboard_export import (
    README,
    REQUESTS_FILE,
    STATS_FILE,
    TIMESHEET_FOLDER,
    build_export,
)
from hospitality.tools.offboard_tenant import (
    CODE_MISMATCH,
    OffboardCommandError,
    build_parser,
    run,
)
from tests.conftest import fake_accounting, fake_file_storage  # noqa: F401
from tests.test_staff_auth import create_staff_user, unique_login

LEAVING, STAYING = "offboard-leaving", "offboard-staying"
WORK_DAY = date(2026, 11, 2)


@dataclass(frozen=True)
class Seeded:
    tenant_id: uuid.UUID
    own_user: uuid.UUID
    file_key: str
    orphan_key: str


async def _hotel(slug: str, storage: FakeFileStorageAdapter) -> Seeded:
    async with platform_session_scope() as session:
        tenant = Tenant(slug=slug, name=f"Отель {slug}")
        session.add(tenant)
        await session.flush()
        await store_tenant_config(
            session,
            tenant.id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
            ),
        )
        tenant_id = tenant.id
    own = await create_staff_user(unique_login(), tenant_id=tenant_id, role=StaffRole.MANAGER)
    ids = {name: uuid.uuid4() for name in ("section", "item", "schedule", "employee", "dept")}
    file_id = uuid.uuid4()
    file_key = build_storage_key(tenant_id, "request_photo", file_id, "webp")
    orphan_key = build_storage_key(tenant_id, "guest_document", uuid.uuid4(), "pdf")
    with tenant_context(tenant_id):
        stay = await check_in(
            StayCheckIn(room_number="101", check_out_at=utc_now() + timedelta(days=2))
        )
        category = await requests_api.create_category(
            requests_api.RequestCategoryCreate(key="housekeeping", name="Хаускипинг")
        )
        await requests_api.create_request(
            requests_api.ServiceRequestCreate(
                category_id=category.id,
                origin=requests_api.ServiceRequestOrigin.GUEST_CHAT,
                summary="=полотенца",
                room_number="101",
            ),
            stay_id=stay.stay.id,
        )
        async with session_scope() as session:
            for statement in (
                "INSERT INTO room_service_sections (id, tenant_id, catalog, position, names, "
                "created_at, updated_at) VALUES (:section, :t, 'food', 1, '{}', now(), now())",
                "INSERT INTO room_service_items (id, tenant_id, section_id, position, names, "
                "price_minor, is_available, created_at, updated_at) "
                "VALUES (:item, :t, :section, 1, '{}', 100, true, now(), now())",
                "INSERT INTO timesheet_schedules (id, tenant_id, name, kind, accounting, "
                "period_months, days, holidays_off, created_at) "
                "VALUES (:schedule, :t, 'Пятидневка', 'weekly', 'daily', 1, '[]', true, now())",
                "INSERT INTO timesheet_employees (id, tenant_id, personnel_number, full_name, "
                "created_at, updated_at) VALUES (:employee, :t, '7', 'Работник', now(), now())",
                "INSERT INTO timesheet_schedule_assignments (id, tenant_id, employee_id, "
                "schedule_id, valid_from, assigned_at) "
                "VALUES (gen_random_uuid(), :t, :employee, :schedule, :day, now())",
                "INSERT INTO timesheet_days (id, tenant_id, employee_id, work_date, rest_day, "
                "scheduled_minutes, worked_minutes, night_minutes, holiday_minutes, "
                "over_schedule_minutes, overtime_minutes, needs_decision, deviations, "
                "calc_version, calculated_at) VALUES (gen_random_uuid(), :t, :employee, :day, "
                "false, 480, 480, 0, 0, 0, 0, false, '[]', 1, now())",
                "INSERT INTO departments (id, tenant_id, name, created_at) "
                "VALUES (:dept, :t, 'Кухня', now())",
                "INSERT INTO department_owners (id, tenant_id, department_id, user_id, "
                "created_at) VALUES (gen_random_uuid(), :t, :dept, :own, now())",
                "INSERT INTO uploaded_files (id, tenant_id, purpose, storage_key, content_type, "
                "size_bytes, sha256, original_name, created_at) VALUES (:file, :t, "
                "'request_photo', :key, 'image/webp', 4, 'x', 'photo.webp', now())",
            ):
                await session.execute(
                    text(statement),
                    {
                        **ids,
                        "t": tenant_id,
                        "own": own,
                        "day": WORK_DAY,
                        "file": file_id,
                        "key": file_key,
                    },
                )
    await storage.put(file_key, b"blob", "image/webp")
    await storage.put(orphan_key, b"orphan", "application/pdf")  # шифртекст без строки описи
    return Seeded(tenant_id=tenant_id, own_user=own, file_key=file_key, orphan_key=orphan_key)


@dataclass(frozen=True)
class Stand:
    leaving: Seeded
    staying: Seeded
    shared_user: uuid.UUID
    admin_user: uuid.UUID
    storage: FakeFileStorageAdapter


@pytest.fixture
async def stand(
    canonical_database: None, fake_file_storage: FakeFileStorageAdapter
) -> AsyncIterator[Stand]:
    leaving = await _hotel(LEAVING, fake_file_storage)
    staying = await _hotel(STAYING, fake_file_storage)
    shared = await create_staff_user(
        unique_login(), tenant_id=leaving.tenant_id, role=StaffRole.STAFF
    )
    admin = await create_staff_user(
        unique_login(), tenant_id=leaving.tenant_id, role=StaffRole.MANAGER
    )
    async with platform_session_scope() as session:
        session.add(
            TenantMembership(user_id=shared, tenant_id=staying.tenant_id, role_key=StaffRole.STAFF)
        )
        await session.execute(update(User).where(User.id == admin).values(is_platform_admin=True))
    yield Stand(leaving, staying, shared, admin, fake_file_storage)


async def _command(*argv: str, code: str = LEAVING) -> list[str]:
    return await run(
        build_parser().parse_args(["--tenant-slug", LEAVING, *argv]), ask=lambda _prompt: code
    )


async def test_dry_run_counts_by_table_and_touches_nothing(stand: Stand) -> None:
    before = await count_hotel_data(stand.leaving.tenant_id)
    lines = await _command("erase")
    assert before.accounts_to_delete == 1  # своя учётка; общая и суперадмин остаются
    assert before.accounts_kept == 2
    assert f"Строк данных: {before.total_rows}." in lines
    assert "  Заказы в номер — 2" in lines
    assert any("service_requests: 1" in line for line in lines)
    assert "  фото к заявкам — 1" in lines
    assert lines[-1].startswith("Сухой прогон: ничего не удалено.")
    assert await count_hotel_data(stand.leaving.tenant_id) == before


async def test_wrong_code_refuses_and_keeps_everything(stand: Stand, tmp_path: Path) -> None:
    before = await count_hotel_data(stand.leaving.tenant_id)
    with pytest.raises(OffboardCommandError, match=CODE_MISMATCH):
        await _command("erase", "--execute", "--out", str(tmp_path), code=STAYING)
    assert await count_hotel_data(stand.leaving.tenant_id) == before
    assert stand.leaving.orphan_key in set(stand.storage.keys())
    assert list(tmp_path.iterdir()) == []


async def test_execute_erases_the_hotel_and_only_it(stand: Stand, tmp_path: Path) -> None:
    staying_before = await count_hotel_data(stand.staying.tenant_id)
    app = create_app()
    set_file_storage(stand.storage)  # `create_app` кладёт свой адаптер — вернуть засеянный
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as client:
        assert (await client.get(f"/staff/{LEAVING}/login")).status_code == 200
        lines = await _command("erase", "--execute", "--out", str(tmp_path))
        assert (await client.get(f"/staff/{LEAVING}/login")).status_code == 404
        assert (await client.get(f"/staff/{STAYING}/login")).status_code == 200

    gone = await count_hotel_data(stand.leaving.tenant_id)
    assert (gone.total_rows, gone.total_files, gone.accounts_kept) == (0, 0, 0)
    assert await find_hotel(LEAVING) is None
    staying_after = await count_hotel_data(stand.staying.tenant_id)
    # Строки и файлы соседа — прежние; общая учётка теперь работает только у него.
    assert (staying_after.rows, staying_after.files) == (staying_before.rows, staying_before.files)
    assert staying_after.accounts_to_delete == staying_before.accounts_to_delete + 1
    keys = stand.storage.keys()
    assert stand.leaving.file_key not in keys and stand.leaving.orphan_key not in keys
    assert {stand.staying.file_key, stand.staying.orphan_key} <= set(keys)
    async with platform_session_scope() as session:
        users = set(await session.scalars(select(User.id)))
        shared_memberships = list(
            await session.scalars(
                select(TenantMembership.tenant_id).where(
                    TenantMembership.user_id == stand.shared_user
                )
            )
        )
    assert stand.leaving.own_user not in users
    assert {stand.shared_user, stand.admin_user, stand.staying.own_user} <= users
    assert shared_memberships == [stand.staying.tenant_id]

    (draft,) = tmp_path.iterdir()
    letter = draft.read_text()
    assert lines[1:] == [f"Черновик подтверждения: {draft}", "", letter]  # и в терминале — целиком
    assert f"Отель: Отель {LEAVING}" in letter
    assert f"Дата удаления: {utc_now():%d.%m.%Y}" in letter
    assert "- Заявки и оценки гостей — записей: 2" in letter
    assert "- Файлы — 1: фото к заявкам — 1" in letter
    # Среди двух — суперадмин: «работает в других отелях» было бы неправдой отелю.
    assert (
        "- Учётные записи работников Отеля — 1; ещё у 2 учётных записей, которыми пользуются "
        "и вне Отеля, удалён доступ к Отелю" in letter
    )
    assert "docs/runbooks/restore.md" in letter
    assert draft.stat().st_mode & 0o777 == 0o600


async def test_unwritten_draft_is_printed_whole(
    stand: Stand, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Отеля уже нет, повтор черновик не соберёт: файл не записался — текст весь в терминале."""

    def full_disk(path: Path, content: bytes) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(offboard_tenant, "_write", full_disk)
    lines = await _command("erase", "--execute", "--out", str(tmp_path))
    assert await find_hotel(LEAVING) is None
    assert lines[1].startswith("Черновик в файл не записан")
    assert "ПОДТВЕРЖДЕНИЕ УДАЛЕНИЯ ДАННЫХ" in lines[-1]
    assert "- Заявки и оценки гостей — записей: 2" in lines[-1]


async def test_repeat_after_erase_reports_unknown_hotel(stand: Stand, tmp_path: Path) -> None:
    await _command("erase", "--execute", "--out", str(tmp_path))
    with pytest.raises(OffboardCommandError, match="не найден"):
        await _command("erase")


async def test_export_is_one_zip_with_requests_stats_and_timesheets(
    stand: Stand, tmp_path: Path, fake_accounting: object
) -> None:
    lines = await _command("export", "--out", str(tmp_path))
    (archive,) = tmp_path.iterdir()
    assert lines[0] == f"Архив: {archive}"
    assert lines[1] == "Заявок: 1; месяцев статистики: 1; табелей: 1."
    with zipfile.ZipFile(io.BytesIO(archive.read_bytes())) as package:
        names = package.namelist()
        requests_csv = package.read(REQUESTS_FILE).decode("utf-8-sig").splitlines()
        stats_csv = package.read(STATS_FILE).decode("utf-8-sig").splitlines()
        readme = package.read(README).decode()
    assert names[:3] == [README, REQUESTS_FILE, STATS_FILE]
    assert any(name.startswith(f"{TIMESHEET_FOLDER}/") for name in names)
    assert names[-1] == "Контрольные суммы.txt"
    assert len(requests_csv) == 2
    assert '"Хаускипинг";"101";"\'=полотенца"' in requests_csv[1]  # формула погашена
    assert '"Новая";"чат гостя"' in requests_csv[1]
    month = f"{utc_now():%m.%Y}"
    assert stats_csv[1].startswith(f'"{month}";"Все службы";"1";"0";"0"')
    assert stats_csv[2].startswith(f'"{month}";"Хаускипинг";"1"')
    assert f"«Отель {LEAVING}»" in readme and "Asia/Almaty" in readme
    assert archive.stat().st_mode & 0o777 == 0o600
    # Выгрузка ничего не удаляет.
    assert await find_hotel(LEAVING) is not None


async def test_month_with_only_closing_and_rating_is_in_the_stats(stand: Stand) -> None:
    """Заявка от 31.10 закрыта 01.11 и оценена 01.12, новых нет — ноябрь и декабрь в статистике."""
    tenant_id = stand.leaving.tenant_id
    with tenant_context(tenant_id):
        async with session_scope() as session:
            request_id, category_id = (
                await session.execute(text("SELECT id, category_id FROM service_requests"))
            ).one()
            await session.execute(
                text(
                    "UPDATE service_requests SET service_day = '2026-10-31', status = 'done', "
                    "created_at = '2026-10-31T10:00Z', closed_at = '2026-11-01T10:00Z'"
                )
            )
            await session.execute(
                text(
                    "INSERT INTO request_feedback (id, tenant_id, request_id, category_id, "
                    "rating, created_at, updated_at) VALUES (gen_random_uuid(), :t, :r, :c, 'up', "
                    "'2026-12-01T10:00Z', now())"
                ),
                {"t": tenant_id, "r": request_id, "c": category_id},
            )
    hotel = await find_hotel(LEAVING)
    assert hotel is not None
    # 31.12 20:00 UTC — в Алматы уже январь: последний месяц считается по поясу отеля.
    exported = await build_export(hotel, now=datetime(2026, 12, 31, 20, tzinfo=UTC))
    assert exported.filename == f"{LEAVING}-выгрузка-2027-01-01.zip"
    with zipfile.ZipFile(io.BytesIO(exported.content)) as package:
        rows = package.read(STATS_FILE).decode("utf-8-sig").replace('"', "").splitlines()[1:]
    # Месяц, служба, создано, выполнено, отменено, просрочено, медианы, хороших, плохих.
    assert [row.split(";")[:5] + row.split(";")[8:] for row in rows] == [
        ["10.2026", "Все службы", "1", "0", "0", "0", "0"],
        ["10.2026", "Хаускипинг", "1", "0", "0", "0", "0"],
        ["11.2026", "Все службы", "0", "1", "0", "0", "0"],
        ["11.2026", "Хаускипинг", "0", "1", "0", "0", "0"],
        ["12.2026", "Все службы", "0", "0", "0", "1", "0"],
        ["12.2026", "Хаускипинг", "0", "0", "0", "1", "0"],
        ["01.2027", "Все службы", "0", "0", "0", "0", "0"],
    ]


async def test_leftover_after_erase_is_err_platform_014(
    stand: Stand, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Проверка §2.3 п. 4: осталась хоть строка — исключение с кодом и таблицей, не «готово»."""
    real = tenant_offboarding.count_hotel_data
    calls: list[uuid.UUID] = []

    async def leaky(tenant_id: uuid.UUID) -> tenant_offboarding.HotelData:
        data = await real(tenant_id)
        calls.append(tenant_id)
        if len(calls) == 1:
            return data
        return replace(data, rows={**data.rows, "messages": 1})

    monkeypatch.setattr(tenant_offboarding, "count_hotel_data", leaky)
    with pytest.raises(OffboardingIncompleteError, match=r"ERR-PLATFORM-014.*messages: 1"):
        await _command("erase", "--execute", "--out", str(tmp_path))
    assert list(tmp_path.iterdir()) == []  # черновика «всё удалено» нет
