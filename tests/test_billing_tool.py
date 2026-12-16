"""Команда учёта подписки `tools/billing` (spec 0097 §2.5–2.6, §5 п. 6).

Сквозной путь на настоящих данных отеля: тариф с текущего месяца, гость, диалог, заявка,
сотрудник и расход на модель в этом месяце — затем «сейчас» уходит в следующий месяц, и
ведомость, отметка и файл считаются по счётчикам владельцев. Тариф выдуманный.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import text

from hospitality.channels.common.models import Message, MessageContentKind, MessageDirection
from hospitality.channels.common.store import ensure_conversation
from hospitality.modules.billing import periods
from hospitality.modules.guests.api import StayCheckIn, check_in
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import StaffRole, Tenant, TenantMembership, User
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context
from hospitality.tools.billing import (
    DISABLED_MESSAGE,
    BillingCommandError,
    build_parser,
    main,
    run,
)

SLUG = "billing-tool"
ALMATY = ZoneInfo("Asia/Almaty")


async def _command(*argv: str) -> str | bytes:
    return await run(build_parser().parse_args(["--tenant-slug", SLUG, *argv]))


async def _hotel_with_a_month_of_work() -> uuid.UUID:
    async with platform_session_scope() as session:
        tenant = Tenant(slug=SLUG, name="Тестовый отель")
        user = User(display_name="Сотрудник")
        session.add_all([tenant, user])
        await session.flush()
        session.add(
            TenantMembership(user_id=user.id, tenant_id=tenant.id, role_key=StaffRole.STAFF)
        )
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
                summary="полотенца",
                room_number="101",
            ),
            stay_id=stay.stay.id,
        )
        conversation_id = await ensure_conversation("web", "chat-1")
        async with session_scope() as session:
            session.add(
                Message(
                    conversation_id=conversation_id,
                    direction=MessageDirection.INBOUND,
                    content_kind=MessageContentKind.TEXT,
                    text="нужны полотенца",
                    correlation_id="corr",
                )
            )
            await session.execute(
                text(
                    "INSERT INTO llm_call_log (id, tenant_id, provider, model, prompt_hash, "
                    "status, input_tokens, output_tokens, cost_usd, latency_ms, created_at, "
                    "purpose) VALUES (:id, :tenant_id, 'anthropic', 'claude-sonnet-5', 'hash', "
                    "'ok', 10, 20, :cost, 100, :created_at, 'guest')"
                ),
                {
                    "id": uuid.uuid4(),
                    "tenant_id": tenant_id,
                    "cost": Decimal("30.004"),
                    "created_at": utc_now(),
                },
            )
    return tenant_id


def _next_month_morning(month: date) -> datetime:
    following = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
    return datetime.combine(following + timedelta(days=1), time(10), tzinfo=ALMATY).astimezone(UTC)


async def test_compose_mark_and_export_by_the_owners_counters(
    canonical_database: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _hotel_with_a_month_of_work()
    month = utc_now().astimezone(ALMATY).date().replace(day=1)
    label = f"{month:%Y-%m}"
    planned = await _command(
        "plan", "--from", label, "--rooms", "40", "--price-per-room", "1000",
        "--included-llm-usd", "20", "--price-per-extra-llm-usd", "500", "--note", "договор 1",
    )  # fmt: skip
    with pytest.raises(AppError, match="ещё не закончился"):
        await _command("compose", "--month", label)
    monkeypatch.setattr(periods, "utc_now", lambda: _next_month_morning(month))

    usage = await _command("usage", "--month", label)
    composed = await _command("compose", "--month", label)
    marked = await _command("mark", "--month", label, "--issued", "--note", "счёт 1")
    listed = await _command("list")
    exported = await _command("export", "--month", label)
    corrected = await _command("compose", "--month", label, "--reason", "пересчёт")

    assert planned == f"Тариф записан: с {label} · KZT · номеров 40 × 1000.00 · " + (
        "включено $20.00, сверх — 500.00 за $1 · договор 1"
    )
    assert usage == (
        "Проживания: 1\nДиалоги гостей: 1\nЗаявки: 1\nУчётки персонала: 1\n"
        "Расход на модель: $30.00\n  guest: $30.00"
    )
    assert isinstance(composed, str)
    assert "Номерной фонд, номеров: 40 × 1000.00 = 40000.00" in composed
    assert "Расход на модель сверх включённого, $: 10.00 × 500.00 = 5000.00" in composed
    assert "Итого: 45000.00 KZT" in composed
    assert isinstance(marked, str)
    assert marked.startswith("Отметка «выставлен» записана.")
    assert isinstance(listed, str)
    assert listed.startswith(f"{label}, редакция 1 · выставлен ")
    assert listed.endswith("итого 45000.00 KZT")
    assert isinstance(exported, bytes)
    content = exported.decode("utf-8-sig")
    assert '"Отель";"Тестовый отель"' in content
    assert '"Итого";"";"";"45000,00"' in content
    assert '"Диалоги гостей";"1"' in content
    assert isinstance(corrected, str)
    assert f"{label}, редакция 2 (пересчёт)" in corrected
    assert corrected.endswith("уже отмечена «выставлен» — счёт по ней замените.")


async def test_empty_ledger_and_operator_mistakes_are_plain_answers(
    canonical_database: None,
) -> None:
    await _hotel_with_a_month_of_work()

    assert await _command("plan") == "Тарифов нет."
    assert await _command("list") == "Ведомостей нет."
    with pytest.raises(BillingCommandError, match="Ведомости за 2026-01 нет"):
        await _command("export", "--month", "2026-01")
    with pytest.raises(BillingCommandError, match="currency"):
        await _command("plan", "--from", "2099-01", "--currency", "kzt")
    with pytest.raises(BillingCommandError, match="не найден"):
        await run(build_parser().parse_args(["--tenant-slug", "no-such-hotel", "list"]))


def test_switched_off_command_refuses_without_touching_the_database(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(get_settings(), "enable_billing_ledger", False)

    assert main(["--tenant-slug", SLUG, "list"]) == 1
    assert DISABLED_MESSAGE in capsys.readouterr().err


def test_malformed_month_is_an_operator_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(get_settings(), "enable_billing_ledger", True)

    assert main(["--tenant-slug", SLUG, "usage", "--month", "12.2026"]) == 1
    assert "ГГГГ-ММ" in capsys.readouterr().err
