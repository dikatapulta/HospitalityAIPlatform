"""Маршруты приёма отчётов Opera для «Продаж» (spec 0100 §2): наличие по категориям и блоки.

Канон — `test_pms_opera_report.py`: `httpx.AsyncClient` поверх настоящего `create_app`
с `PMS_BACKEND=opera_report`. Путь проверок общий с файлами снимка (`router._accept`), здесь —
своё: раздел «Продажи» выключен — 409 и ничего не сохранено, счётчик частоты у файла свой,
файлы проживаний не трогаются. Разбор по причинам — `test_pms_opera_sales_parse.py`.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient, Response

from hospitality.app import create_app
from hospitality.integrations.pms import OperaReportPmsAdapter, issue_upload_token
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import Tenant
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.shared.metrics import pms_sales_report_uploads_total
from hospitality.shared.ports.pms import pms_or_none, set_pms
from tests.conftest import FakeRateLimitRedis

TYPES_URL = "/integrations/pms/{slug}/opera-availability-by-type"
BLOCKS_URL = "/integrations/pms/{slug}/opera-blocks"
PRODUCTION_URL = "/integrations/pms/{slug}/opera-production"
TYPES = b"date,room_type,free_rooms\n2027-04-10,STD,4\n2027-04-10,DBL,0\n"
BLOCKS = (
    b"block_code,arrival,departure,status,room_type,rooms,picked_up\n"
    b"ACME0410,2027-04-10,2027-04-13,DEF,STD,30,22\n"
)
PRODUCTION = (
    b"month,segment,source,company,room_nights,revenue\n"
    b"2027-04-01,GRP,TA,Agency,60,1200000\n"
    b"2027-04-01,IND,WEB,,200,7000000\n"
)


async def add_hotel(
    slug: str, *, sales: bool = True, pms_source: str = "opera_report"
) -> tuple[uuid.UUID, str]:
    """Отель с разделом «Продажи» и приёмом Opera: (id, токен загрузки)."""
    async with platform_session_scope() as session:
        tenant = Tenant(slug=slug, name=slug)
        session.add(tenant)
        await session.flush()
        await store_tenant_config(
            session,
            tenant.id,
            TenantConfig.model_validate(
                {
                    "profile": HotelProfile(city="Almaty", country_code="KZ"),
                    "timezone": "Asia/Almaty",
                    "default_language": "ru",
                    "pms_source": pms_source,
                    "sales_enabled": sales,
                }
            ),
        )
        tenant_id = tenant.id
    return tenant_id, await issue_upload_token(tenant_id)


@pytest.fixture
async def client(
    canonical_database: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[AsyncClient]:
    limits = FakeRateLimitRedis()  # один на тест: счётчик частоты живёт между запросами
    monkeypatch.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: limits)
    monkeypatch.setenv("PMS_BACKEND", "opera_report")
    get_settings.cache_clear()
    previous = pms_or_none()
    transport = ASGITransport(app=create_app())
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as http:
            yield http
    finally:
        get_settings.cache_clear()
        if previous is not None:
            set_pms(previous)


async def post(client: AsyncClient, url: str, token: str, body: bytes, slug: str) -> Response:
    headers = {"Authorization": f"Bearer {token}"}
    return await client.post(url.format(slug=slug), content=body, headers=headers)


def adapter() -> OperaReportPmsAdapter:
    return OperaReportPmsAdapter(max_guests=20)


def code(response: Response) -> str:
    value: str = response.json()["error"]["code"]
    return value


def outcomes(report: str, outcome: str) -> float:
    value = pms_sales_report_uploads_total.labels(report=report, outcome=outcome)._value.get()
    return float(value)


async def test_both_reports_are_stored_and_the_stay_files_stay_alone(client: AsyncClient) -> None:
    tenant_id, token = await add_hotel("hotel-sales")

    types = await post(client, TYPES_URL, token, TYPES, "hotel-sales")
    blocks = await post(client, BLOCKS_URL, token, BLOCKS, "hotel-sales")

    assert (types.status_code, types.json()) == (200, {"accepted": True, "rows": 2})
    assert (blocks.status_code, blocks.json()) == (200, {"accepted": True, "rows": 1})
    availability = await adapter().fetch_availability_by_type(tenant_id)
    assert availability is not None
    assert availability.room_types == ("DBL", "STD")
    taken = await adapter().fetch_blocks(tenant_id)
    assert taken is not None
    assert [block.block_code for block in taken.blocks] == ["ACME0410"]
    assert await adapter().fetch_snapshot(tenant_id) is None
    assert await adapter().fetch_availability(tenant_id) is None


async def test_production_is_stored_beside_the_other_reports(client: AsyncClient) -> None:
    tenant_id, token = await add_hotel("hotel-sales")
    assert (await post(client, BLOCKS_URL, token, BLOCKS, "hotel-sales")).status_code == 200

    response = await post(client, PRODUCTION_URL, token, PRODUCTION, "hotel-sales")

    assert (response.status_code, response.json()) == (200, {"accepted": True, "rows": 2})
    taken = await adapter().fetch_production(tenant_id)
    assert taken is not None
    assert [(row.company, row.room_nights) for row in taken.rows] == [("Agency", 60), (None, 200)]
    assert await adapter().fetch_blocks(tenant_id) is not None

    named = PRODUCTION.replace(b"revenue\n", b"revenue,guest\n").replace(b"0\n", b"0,Ivanov\n")
    refused = await post(client, PRODUCTION_URL, token, named, "hotel-sales")
    assert (refused.status_code, code(refused)) == (400, "ERR-PMS-001")
    assert "Ivanov" not in refused.text
    assert await adapter().fetch_production(tenant_id) == taken


async def test_production_waits_for_the_sales_section(client: AsyncClient) -> None:
    tenant_id, token = await add_hotel("hotel-off", sales=False)

    response = await post(client, PRODUCTION_URL, token, PRODUCTION, "hotel-off")

    assert (response.status_code, code(response)) == (409, "ERR-PMS-005")
    assert await adapter().fetch_production(tenant_id) is None


async def test_same_file_within_a_minute_is_a_repeat(client: AsyncClient) -> None:
    tenant_id, token = await add_hotel("hotel-sales")
    assert (await post(client, BLOCKS_URL, token, BLOCKS, "hotel-sales")).status_code == 200
    first = await adapter().fetch_blocks(tenant_id)

    again = await post(client, BLOCKS_URL, token, BLOCKS, "hotel-sales")

    assert again.json() == {"accepted": False, "duplicate": True}
    second = await adapter().fetch_blocks(tenant_id)
    assert first is not None and second is not None
    assert second.source_id == first.source_id


async def test_rejected_file_keeps_the_previous_one(client: AsyncClient) -> None:
    tenant_id, token = await add_hotel("hotel-sales")
    assert (await post(client, BLOCKS_URL, token, BLOCKS, "hotel-sales")).status_code == 200
    with_name = BLOCKS.replace(b"picked_up\n", b"picked_up,block_name\n").replace(
        b"22\n", b"22,Wedding\n"
    )

    response = await post(client, BLOCKS_URL, token, with_name, "hotel-sales")

    assert (response.status_code, code(response)) == (400, "ERR-PMS-001")
    assert "the blocks unchanged" in response.json()["error"]["message"]
    assert "Wedding" not in response.text
    taken = await adapter().fetch_blocks(tenant_id)
    assert taken is not None
    assert [block.block_code for block in taken.blocks] == ["ACME0410"]


@pytest.mark.parametrize(
    ("sales", "pms_source"), [(False, "opera_report"), (True, "manual")], ids=["sales", "pms"]
)
async def test_switched_off_section_or_opera_gets_409_and_nothing_is_stored(
    client: AsyncClient, sales: bool, pms_source: str
) -> None:
    """На копии отеля раздел выключен флагом: токен работает, файл в базу не ложится."""
    tenant_id, token = await add_hotel("hotel-off", sales=sales, pms_source=pms_source)
    before = outcomes("blocks", "disabled")

    response = await post(client, BLOCKS_URL, token, BLOCKS, "hotel-off")

    assert (response.status_code, code(response)) == (409, "ERR-PMS-005")
    assert outcomes("blocks", "disabled") == before + 1
    assert await adapter().fetch_blocks(tenant_id) is None


async def test_wrong_token_is_401(client: AsyncClient) -> None:
    await add_hotel("hotel-sales")

    response = await post(client, TYPES_URL, "stranger", TYPES, "hotel-sales")

    assert (response.status_code, code(response)) == (401, "ERR-PMS-002")


async def test_each_report_has_its_own_hourly_limit(client: AsyncClient) -> None:
    _, token = await add_hotel("hotel-sales")
    for _ in range(30):
        assert (await post(client, BLOCKS_URL, token, BLOCKS, "hotel-sales")).status_code == 200

    response = await post(client, BLOCKS_URL, token, BLOCKS, "hotel-sales")

    assert (response.status_code, code(response)) == (429, "ERR-PMS-004")
    assert (await post(client, TYPES_URL, token, TYPES, "hotel-sales")).status_code == 200
