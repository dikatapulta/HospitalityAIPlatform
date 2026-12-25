"""Отчёт заездов Opera — третий файл адаптера (spec 0101 §3, §7; #1551).

Разбор: белый список колонок, отказ файлу целиком, почта и язык — значения, а не повод
для отказа. Маршрут `opera-arrivals`: тот же токен и путь проверок, что у снимка; почта
при выключенных письмах не ложится в базу, при включённых — только шифртекстом; шаг
воркера стирает её. Канон HTTP-теста — `test_pms_opera_report.py` (его отель и клиент).
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import date, timedelta

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from structlog.testing import capture_logs

from hospitality.integrations.pms import (
    OperaReportPmsAdapter,
    issue_upload_token,
    purge_arrival_contacts,
)
from hospitality.integrations.pms.opera_report import adapter as adapter_module
from hospitality.integrations.pms.opera_report.arrival_models import PmsArrivalReport
from hospitality.integrations.pms.opera_report.arrivals import parse_arrivals
from hospitality.integrations.pms.opera_report.parse import ReportRejectedError
from hospitality.platform.config import load_tenant_config, store_tenant_config
from hospitality.platform.prearrival_config import PrearrivalConfig, PrearrivalMessages
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.ports.pms import PmsArrivalRow, PmsArrivals
from hospitality.shared.tenancy import tenant_context
from tests.conftest import (  # noqa: F401  (реимпорт общих фикстур для pytest)
    TEST_FILE_ENCRYPTION_KEY,
    canonical_database,
    migrated_database_name,
)
from tests.test_pms_opera_report import (  # noqa: F401  (фикстуры для pytest)
    add_hotel,
    client,
    error_code,
    hotel,
    limits,
)

URL = "/integrations/pms/{slug}/opera-arrivals"
HEADER = "confirmation_no,arrival,email,lang"
EMAIL = "guest@example.com"


def arrivals_file(*lines: str, header: str = HEADER) -> bytes:
    return ("\n".join([header, *lines]) + "\n").encode()


GOOD = arrivals_file(f"123456,2026-12-24,{EMAIL},RU", "654321,25.12.2026,,")


async def upload(client: AsyncClient, token: str, body: bytes = GOOD) -> Response:
    return await client.post(
        URL.format(slug="hotel-opera"), content=body, headers={"Authorization": f"Bearer {token}"}
    )


async def stored(tenant_id: uuid.UUID) -> PmsArrivalReport | None:
    with tenant_context(tenant_id):
        async with session_scope() as session:
            return (await session.scalars(select(PmsArrivalReport))).one_or_none()


async def fetched(tenant_id: uuid.UUID) -> PmsArrivals | None:
    return await OperaReportPmsAdapter(max_guests=20).fetch_arrivals(tenant_id)


async def contacts(tenant_id: uuid.UUID) -> dict[str, tuple[str | None, str | None]]:
    """Почта и язык по броням — чтением, которое зовёт только письмо (#1553)."""
    report = await OperaReportPmsAdapter(max_guests=20).fetch_arrival_contacts(tenant_id)
    assert report is not None
    return {row.booking_ref: (row.email, row.lang) for row in report.rows}


async def switch_messages(tenant_id: uuid.UUID, messages: PrearrivalMessages) -> None:
    async with platform_session_scope() as session:
        config = await load_tenant_config(session, tenant_id)
        prearrival = PrearrivalConfig(
            links_enabled=messages != "off", messages=messages, mailbox="reception@hotel.example"
        )
        await store_tenant_config(
            session, tenant_id, config.model_copy(update={"prearrival": prearrival})
        )


@pytest.fixture
def field_key(client: AsyncClient) -> Iterator[None]:
    """Ключ шифрования полей — тестовый; своим `MonkeyPatch.context()` (канон conftest)."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("FILE_ENCRYPTION_KEY", TEST_FILE_ENCRYPTION_KEY)
        get_settings.cache_clear()
        try:
            yield
        finally:
            get_settings.cache_clear()


# --- Разбор ------------------------------------------------------------------


def test_columns_in_any_order_and_values_are_cleaned() -> None:
    rows = parse_arrivals(
        arrivals_file(
            f"RU,{EMAIL},2026-12-24,123456",
            "kk,ivan@mail,25.12.2026,654321",  # не адрес — строка без почты, файл принят
            "rus,a@b.kz; c@d.kz,25.12.2026,777777",
            header="lang,email,arrival,confirmation_no",
        )
    )

    assert rows == (
        PmsArrivalRow(booking_ref="123456", arrival=date(2026, 12, 24), email=EMAIL, lang="ru"),
        PmsArrivalRow(booking_ref="654321", arrival=date(2026, 12, 25), lang="kk"),
        PmsArrivalRow(booking_ref="777777", arrival=date(2026, 12, 25)),
    )


def test_only_required_columns_and_header_alone_are_a_report() -> None:
    assert parse_arrivals(arrivals_file("2026-12-24,123456", header="arrival,confirmation_no")) == (
        PmsArrivalRow(booking_ref="123456", arrival=date(2026, 12, 24)),
    )
    assert parse_arrivals(arrivals_file(header="confirmation_no;arrival")) == ()


@pytest.mark.parametrize(
    ("body", "reason", "line"),
    [
        (arrivals_file("1,2026-12-24,,,Ivanov", header=f"{HEADER},name"), "arrival_columns", 1),
        (arrivals_file("1,101", header="confirmation_no,room"), "arrival_columns", 1),
        (arrivals_file("2026-12-24,", header="arrival,email"), "arrival_columns", 1),
        (
            arrivals_file("1,2026-12-24,2026-12-24", header="confirmation_no,arrival,arrival"),
            "header",
            1,
        ),
        (arrivals_file(",2026-12-24,,"), "empty_cell", 2),
        (arrivals_file("1,24/12/2026,,"), "date", 2),
        (arrivals_file(f"{'9' * 65},2026-12-24,,"), "booking_ref", 2),
        (arrivals_file("1,2026-12-24,,", "1,2026-12-25,,"), "duplicate_booking", 3),
        (arrivals_file("1,2026-12-24"), "row_shape", 2),
    ],
)
def test_file_off_contract_is_rejected_whole(body: bytes, reason: str, line: int) -> None:
    with pytest.raises(ReportRejectedError) as rejected:
        parse_arrivals(body)
    assert (rejected.value.reason, rejected.value.line) == (reason, line)
    assert "Ivanov" not in str(rejected.value)


# --- Маршрут и хранение ------------------------------------------------------


async def test_letters_off_store_no_email(
    client: AsyncClient, hotel: tuple[uuid.UUID, str]
) -> None:
    tenant_id, token = hotel

    response = await upload(client, token)

    assert response.status_code == 200
    assert response.json() == {"accepted": True, "rows": 2, "emails": 1}
    row = await stored(tenant_id)
    assert row is not None and row.contacts_ciphertext is None
    assert EMAIL not in str(row.rows)
    report = await fetched(tenant_id)
    assert report is not None
    assert {(r.booking_ref, r.arrival, r.email, r.lang) for r in report.rows} == {
        ("123456", date(2026, 12, 24), None, None),
        ("654321", date(2026, 12, 25), None, None),
    }
    assert await contacts(tenant_id) == {"123456": (None, None), "654321": (None, None)}


async def test_letters_on_store_email_as_ciphertext(
    client: AsyncClient, hotel: tuple[uuid.UUID, str], field_key: None
) -> None:
    tenant_id, token = hotel
    await switch_messages(tenant_id, "dry_run")

    assert (await upload(client, token)).json() == {"accepted": True, "rows": 2, "emails": 1}

    row = await stored(tenant_id)
    assert row is not None and row.contacts_ciphertext is not None
    assert EMAIL.encode() not in row.contacts_ciphertext
    assert await contacts(tenant_id) == {"123456": (EMAIL, "ru"), "654321": (None, None)}


async def test_email_is_not_stored_earlier_than_three_days_before(
    client: AsyncClient, hotel: tuple[uuid.UUID, str], field_key: None
) -> None:
    """Обещание политики гостя: отчёт на месяц вперёд не приносит адресов раньше срока."""
    tenant_id, token = hotel
    await switch_messages(tenant_id, "auto")
    day = utc_now().date()
    near, far = day + timedelta(days=3), day + timedelta(days=4)

    await upload(client, token, arrivals_file(f"1,{near},{EMAIL},ru", f"2,{far},{EMAIL},ru"))

    assert await contacts(tenant_id) == {"1": (EMAIL, "ru"), "2": (None, None)}


async def test_minutely_read_does_not_open_emails(
    client: AsyncClient,
    hotel: tuple[uuid.UUID, str],
    field_key: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сверка раз в минуту почту не расшифровывает (#1553); чужой ключ — строки без почты."""
    tenant_id, token = hotel
    await switch_messages(tenant_id, "dry_run")
    await upload(client, token)

    monkeypatch.setenv("FILE_ENCRYPTION_KEY", "")
    get_settings.cache_clear()
    with capture_logs() as logs:
        report = await fetched(tenant_id)
        assert report is not None and {row.email for row in report.rows} == {None}
        assert logs == []
        assert await contacts(tenant_id) == {"123456": (None, None), "654321": (None, None)}
    assert "pms_arrival_contacts_unreadable" in {entry["event"] for entry in logs}


async def test_same_file_within_a_minute_is_a_repeat(
    client: AsyncClient, hotel: tuple[uuid.UUID, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_id, token = hotel
    await upload(client, token)
    first = await fetched(tenant_id)

    assert (await upload(client, token)).json() == {"accepted": False, "duplicate": True}
    assert await fetched(tenant_id) == first

    later = utc_now() + timedelta(seconds=61)
    monkeypatch.setattr(adapter_module, "utc_now", lambda: later)
    assert (await upload(client, token)).json()["accepted"] is True
    second = await fetched(tenant_id)
    assert first is not None and second is not None and second.source_id != first.source_id


async def test_rejected_file_leaves_report_and_snapshot_alone(
    client: AsyncClient, hotel: tuple[uuid.UUID, str]
) -> None:
    tenant_id, token = hotel
    await upload(client, token)
    before = await fetched(tenant_id)

    response = await upload(
        client, token, arrivals_file("1,2026-12-24,,,+7700", header=f"{HEADER},phone")
    )

    assert (response.status_code, error_code(response)) == (400, "ERR-PMS-001")
    assert "arrivals report unchanged" in response.json()["error"]["message"]
    assert "+7700" not in response.text
    assert await fetched(tenant_id) == before
    snapshot = await OperaReportPmsAdapter(max_guests=20).fetch_snapshot(tenant_id)
    assert snapshot is None  # снимок «в доме» отчёт заездов не трогает


async def test_wrong_token_and_hotel_without_opera(
    client: AsyncClient, hotel: tuple[uuid.UUID, str]
) -> None:
    tenant_id, _ = hotel
    manual = await add_hotel("hotel-manual", pms_source="manual")
    manual_token = await issue_upload_token(manual)

    unauthorized = await upload(client, "not-the-token")
    disabled = await client.post(
        URL.format(slug="hotel-manual"),
        content=GOOD,
        headers={"Authorization": f"Bearer {manual_token}"},
    )

    assert (unauthorized.status_code, error_code(unauthorized)) == (401, "ERR-PMS-002")
    assert (disabled.status_code, error_code(disabled)) == (409, "ERR-PMS-005")
    assert await fetched(tenant_id) is None
    assert await fetched(manual) is None


async def test_tenants_do_not_see_each_others_arrivals(
    client: AsyncClient, hotel: tuple[uuid.UUID, str]
) -> None:
    tenant_id, token = hotel
    other = await add_hotel("hotel-other")
    await upload(client, token)

    assert await stored(other) is None
    assert await fetched(other) is None
    assert await fetched(tenant_id) is not None


# --- Стирание почты (шаг воркера) --------------------------------------------


async def test_purge_erases_email_when_letters_off_or_file_stale(
    client: AsyncClient, hotel: tuple[uuid.UUID, str], field_key: None
) -> None:
    tenant_id, token = hotel
    await switch_messages(tenant_id, "auto")
    await upload(client, token)

    assert await purge_arrival_contacts() == 0  # письма включены, файл свежий — почта нужна
    assert await purge_arrival_contacts(now=utc_now() + timedelta(days=1, minutes=1)) == 1
    row = await stored(tenant_id)
    assert row is not None and row.contacts_ciphertext is None
    assert [r["booking_ref"] for r in row.rows] == ["123456", "654321"]  # брони остаются

    await upload(client, token, GOOD.replace(b"654321", b"654322"))
    await switch_messages(tenant_id, "off")
    assert await purge_arrival_contacts() == 1
    assert await contacts(tenant_id) == {"123456": (None, None), "654322": (None, None)}
