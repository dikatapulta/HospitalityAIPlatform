"""Экран «Касса»: кнопка «Подтянуть из Opera» (spec 0103 §7, #1566).

Кнопка есть, когда отель задал коды оплаты; после неё — колонка «Опера» с бизнес-датой
и временем отчёта, выбора вида бланка нет, правка суммы — «изменено вручную». В корне `tests/`:
порт PMS здесь — Fake-адаптер, а тестам кабинета импортировать `integrations/` нельзя.
Фикстуры и помощники — тестов кабинета; банки и коды — выдуманные.
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from httpx import AsyncClient

from hospitality.integrations.pms import FakePmsAdapter
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import StaffRole
from hospitality.shared.db import platform_session_scope
from hospitality.shared.ports.pms import PmsPaymentRow, pms_or_none, set_pms
from hospitality.staff_portal.tests.conftest import (  # noqa: F401  (фикстуры для pytest)
    PortalHotel,
    _fake_rate_limit,
    client,
    portal_hotel,
)
from hospitality.staff_portal.tests.test_handover_cash import (  # noqa: F401  (фикстура)
    API,
    NBSP,
    PAGE,
    SHIFT,
    _handover_id,
    _post,
    _sign_in,
    no_legacy_switches,
)
from hospitality.staff_portal.tests.test_memos_screens import (  # noqa: F401  (фикстура)
    shared_redis,
)

BANKS = ("Банк Альфа", "Банк Бета")
CODES = {"VA": "Банк Альфа", "MC": "Банк Бета"}
TAKEN_AT = datetime(2026, 12, 1, 14, 55, tzinfo=UTC)


@pytest.fixture
def pms() -> Iterator[FakePmsAdapter]:
    previous = pms_or_none()
    adapter = FakePmsAdapter()
    set_pms(adapter)
    try:
        yield adapter
    finally:
        if previous is not None:
            set_pms(previous)


async def _configure(tenant_id: uuid.UUID, codes: dict[str, str]) -> None:
    config = TenantConfig.model_validate(
        {
            "profile": HotelProfile(city="Almaty", country_code="KZ"),
            "timezone": "Asia/Almaty",
            "default_language": "ru",
            "shift_handover": {"enabled": True, "banks": BANKS, "pms_payment_codes": codes},
        }
    )
    async with platform_session_scope() as session:
        await store_tenant_config(session, tenant_id, config)


async def test_pull_fills_the_opera_column_and_marks_a_hand_edit(
    client: AsyncClient,
    portal_hotel: PortalHotel,
    shared_redis: object,
    no_legacy_switches: None,
    pms: FakePmsAdapter,
) -> None:
    await _configure(portal_hotel.tenant_id, CODES)
    await _sign_in(client, portal_hotel, StaffRole.STAFF)
    rows = [PmsPaymentRow("VA", Decimal("1000")), PmsPaymentRow("MC", Decimal("500"))]
    pms.set_payment_totals(
        portal_hotel.tenant_id, rows, business_date=date(2026, 12, 1), taken_at=TAKEN_AT
    )

    page = (await client.get(PAGE, params=SHIFT)).text
    assert 'data-action="pull-pms"' in page and "Подтянуть из Opera" in page
    assert 'data-kind="match"' in page and "hs-pms-taken" not in page
    api = f"{API}/{_handover_id(page)}"

    assert await _post(client, f"{api}/pull-pms") == (200, {"status": "draft"})
    page = (await client.get(PAGE, params=SHIFT)).text
    taken = TAKEN_AT.astimezone(ZoneInfo("Asia/Almaty"))
    assert "Opera — за бизнес-дату 01.12.2026" in page
    assert f"из Opera {taken:%H:%M %d.%m.%Y}" in page
    assert f'data-field="pms.Банк Альфа" value="1{NBSP}000,00"' in page
    assert 'data-kind="match"' not in page and "вид бланка программа поставит сама" in page

    status, view = await _post(client, f"{api}/fields", {"name": "pms.Банк Альфа", "value": "990"})
    assert status == 200
    assert view["cells"]["pms_mark.Банк Альфа"] == "изменено вручную"
    assert view["cells"]["pms_mark.Банк Бета"] == ""
    status, refused = await _post(client, f"{api}/fields", {"name": "kind", "value": "match"})
    assert (status, refused["error"]["code"]) == (409, "ERR-HANDOVER-002")


async def test_no_button_without_codes_and_no_report_is_said_plainly(
    client: AsyncClient,
    portal_hotel: PortalHotel,
    shared_redis: object,
    no_legacy_switches: None,
    pms: FakePmsAdapter,
) -> None:
    await _configure(portal_hotel.tenant_id, {})
    await _sign_in(client, portal_hotel, StaffRole.STAFF)
    page = (await client.get(PAGE, params=SHIFT)).text
    assert 'data-action="pull-pms"' not in page
    api = f"{API}/{_handover_id(page)}"
    status, refused = await _post(client, f"{api}/pull-pms")
    assert (status, refused["error"]["code"]) == (409, "ERR-HANDOVER-006")

    await _configure(portal_hotel.tenant_id, CODES)
    status, refused = await _post(client, f"{api}/pull-pms")
    assert refused["error"]["details"] == [{"problem": "no_report"}]
    page = (await client.get(PAGE, params=SHIFT)).text  # текст отказа скрипт берёт отсюда
    assert 'data-msg-pms="Отчёта оплат из Opera ещё не было — впишите суммы руками."' in page
