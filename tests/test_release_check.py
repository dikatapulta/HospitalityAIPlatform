"""Проверка сервера после обновления (#1754): реестр полный, противоречия и строки части app.

Реестр (`tools/release_check_rules.py`) — как таблица операций у `test_launch_profile.py`:
новый выключатель `ENABLE_*`, флаг отеля `*_enabled`, модель `LLM_MODEL*`, порт
`shared/ports/` или сервис серверного compose без строки краснит тест — сначала решение,
что ему нужно и какая строка за ним смотрит, потом слияние.
"""

from __future__ import annotations

import types
import uuid
from pathlib import Path
from typing import Any, Union, get_args, get_origin

import httpx
import pytest
import yaml
from pydantic import BaseModel
from sqlalchemy import func, select

from hospitality.ai.gateway.api import LlmPurpose, MockLlmProvider
from hospitality.ai.gateway.models import LlmCallLog
from hospitality.integrations.file_storage.fake import FakeFileStorageAdapter
from hospitality.integrations.file_storage.local_disk import LocalDiskFileStorageAdapter
from hospitality.integrations.virus_scan.fake import FakeVirusScanAdapter
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import Tenant
from hospitality.shared.config import Settings, get_settings
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.heartbeat import record_worker_heartbeat
from hospitality.shared.ports.virus_scan import ScanResult, VirusScanUnavailableError
from hospitality.shared.tenancy import tenant_context
from hospitality.tools import release_check_probes as probes
from hospitality.tools.generate_vapid_key import generate_vapid_key
from hospitality.tools.release_check import run_app_checks
from hospitality.tools.release_check_rules import (
    ENV_FLAG_NEEDS,
    PORT_LINES,
    PURPOSE_MODEL_SETTING,
    SERVICE_LINES,
    TENANT_FLAG_RULES,
    settings_contradictions,
    tenant_contradictions,
)
from hospitality.tools.release_check_table import Line, Status, exit_code, render

ROOT = Path(__file__).resolve().parents[1]
PORTS_DIR = ROOT / "src" / "hospitality" / "shared" / "ports"
SERVER_COMPOSE = ROOT / "ops" / "deploy" / "docker-compose.staging.yml"
FILE_KEY = "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="  # 32 байта, тестовое значение
SLUG = "release-check"
HOOK = "https://app.example.test/telegram"


def _config(**fields: Any) -> TenantConfig:
    return TenantConfig(
        profile=HotelProfile(city="Almaty", country_code="KZ"),
        timezone="Asia/Almaty",
        default_language="ru",
        **fields,
    )


def _flags(model: type[BaseModel], prefix: str = "") -> set[str]:
    """Булевы `*enabled` модели и её вложенных разделов — путями через точку."""
    found: set[str] = set()
    for name, field in model.model_fields.items():
        annotation = field.annotation
        options = get_args(annotation) if get_origin(annotation) in (Union, types.UnionType) else ()
        nested = [
            option
            for option in (annotation, *options)
            if isinstance(option, type) and issubclass(option, BaseModel)
        ]
        if annotation is bool and name.endswith("enabled"):
            found.add(prefix + name)
        for section in nested:
            found |= _flags(section, f"{prefix}{name}.")
    return found


def _statuses(lines: list[Line]) -> dict[str, Status]:
    return {line.name: line.status for line in lines}


# --- Реестр полный ---------------------------------------------------------------------


def test_every_env_flag_has_a_rule() -> None:
    flags = {name for name in Settings.model_fields if name.startswith("enable_")}
    assert flags == set(ENV_FLAG_NEEDS)


def test_every_tenant_flag_has_a_rule() -> None:
    assert _flags(TenantConfig) == set(TENANT_FLAG_RULES)


def test_every_model_and_purpose_is_probed() -> None:
    assert set(get_args(LlmPurpose)) == set(PURPOSE_MODEL_SETTING)
    models = {name for name in Settings.model_fields if name.startswith("llm_model")}
    assert models == set(PURPOSE_MODEL_SETTING.values())


def test_every_port_and_backend_has_a_line() -> None:
    ports = {path.stem for path in PORTS_DIR.glob("*.py") if path.stem != "__init__"}
    ports |= {path.name for path in PORTS_DIR.iterdir() if (path / "__init__.py").is_file()}
    assert ports == set(PORT_LINES)
    assert set(probes.GENERIC_PORTS) == set(PORT_LINES) - {"file_storage", "virus_scan", "web_push"}
    backends = {name for name in Settings.model_fields if name.endswith("_backend")}
    assert backends == {line.backend_setting for line in PORT_LINES.values()} - {None}


def test_every_server_service_has_a_line() -> None:
    services = yaml.safe_load(SERVER_COMPOSE.read_text(encoding="utf-8"))["services"]
    assert set(services) == set(SERVICE_LINES)


def test_alerter_gets_its_cycle_marker() -> None:
    services = yaml.safe_load(SERVER_COMPOSE.read_text(encoding="utf-8"))["services"]
    assert services["alerter"]["environment"]["ALERT_CYCLE_MARKER_PATH"]


# --- Противоречия настроек ------------------------------------------------------------


def test_defaults_have_no_contradictions() -> None:
    assert settings_contradictions(Settings()) == []
    assert tenant_contradictions(SLUG, _config(), Settings()) == []


def test_guest_documents_without_antivirus_is_a_contradiction() -> None:
    settings = Settings(
        enable_guest_documents=True,
        file_storage_backend="local",
        file_encryption_key=FILE_KEY,
        virus_scan_backend="fake",
    )
    [line] = settings_contradictions(settings)
    assert (line.name, line.status) == ("ENABLE_GUEST_DOCUMENTS", Status.FAIL)
    assert "VIRUS_SCAN_BACKEND=clamav" in line.detail


def test_demo_on_hotel_server_is_a_contradiction() -> None:
    settings = Settings(enable_demo_handover=True, sentry_environment="pilot")
    assert [line.name for line in settings_contradictions(settings)] == ["ENABLE_DEMO_HANDOVER"]
    assert settings_contradictions(Settings(enable_demo_handover=True)) == []


def test_tenant_flag_without_its_model_is_a_contradiction() -> None:
    lines = tenant_contradictions(SLUG, _config(mentor_enabled=True), Settings())
    assert [(line.name, line.status) for line in lines] == [
        (f"{SLUG}: mentor_enabled", Status.FAIL)
    ]
    assert "LLM_MODEL_MENTOR" in lines[0].detail


def test_memo_rules_apply_only_with_memos_on() -> None:
    attachments = {"memo_attachments_enabled": True, "memo_format_enabled": False}
    assert tenant_contradictions(SLUG, _config(**attachments), Settings()) == []
    lines = tenant_contradictions(SLUG, _config(memos_enabled=True, **attachments), Settings())
    assert [line.name for line in lines] == [f"{SLUG}: memo_attachments_enabled"] * 2


def test_opera_source_needs_opera_backend() -> None:
    config = _config(pms_source="opera_report")
    [line] = tenant_contradictions(SLUG, config, Settings(pms_backend="fake"))
    assert "PMS_BACKEND=opera_report" in line.detail
    assert tenant_contradictions(SLUG, config, Settings(pms_backend="opera_report")) == []


# --- Строки части app -----------------------------------------------------------------


async def test_file_storage_probe_leaves_nothing(tmp_path: Path) -> None:
    line = await probes.file_storage_line(LocalDiskFileStorageAdapter(tmp_path))
    assert line.status is Status.OK
    assert [path for path in tmp_path.rglob("*") if path.is_file()] == []
    fake = await probes.file_storage_line(FakeFileStorageAdapter())
    assert fake.status is Status.OFF


class _Clamd:
    """Антивирус «как clamav»: вердикты Fake, сбой или слепота — по сценарию."""

    backend = "clamav"

    def __init__(self, *, down: bool = False, blind: bool = False) -> None:
        self._fake = FakeVirusScanAdapter()
        self._down = down
        self._blind = blind

    async def scan(self, data: bytes) -> ScanResult:
        if self._down:
            raise VirusScanUnavailableError("no clamd")
        return ScanResult(infected=False) if self._blind else await self._fake.scan(data)

    async def check(self) -> bool:
        return not self._down


@pytest.mark.parametrize(
    ("scanner", "status"),
    [
        (_Clamd(), Status.OK),
        (_Clamd(down=True), Status.FAIL),
        (_Clamd(blind=True), Status.FAIL),
        (FakeVirusScanAdapter(), Status.OFF),
    ],
)
async def test_antivirus_probe(scanner: Any, status: Status) -> None:
    assert (await probes.antivirus_line(scanner)).status is status


async def test_push_probe() -> None:
    private_key, _public = generate_vapid_key()
    signed = Settings(staff_push_backend="vapid", staff_push_vapid_private_key=private_key)
    assert (await probes.push_line(signed)).status is Status.OK
    keyless = await probes.push_line(Settings(staff_push_backend="vapid"))
    assert keyless.status is Status.FAIL
    assert "STAFF_PUSH_VAPID_PRIVATE_KEY" in keyless.detail
    assert (await probes.push_line(Settings())).status is Status.OFF


def _telegram(info: dict[str, Any], status_code: int = 200) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/getWebhookInfo")
        return httpx.Response(status_code, json={"ok": True, "result": info})

    return httpx.MockTransport(handler)


@pytest.mark.parametrize(
    ("info", "status_code", "status"),
    [
        ({"url": f"{HOOK}/webhook", "pending_update_count": 0}, 200, Status.OK),
        ({"url": ""}, 200, Status.FAIL),
        ({"url": "https://elsewhere.test/hook"}, 200, Status.FAIL),
        ({"url": f"{HOOK}/webhook", "pending_update_count": 500}, 200, Status.FAIL),
        ({}, 401, Status.FAIL),
    ],
)
async def test_telegram_probe(info: dict[str, Any], status_code: int, status: Status) -> None:
    settings = Settings(
        telegram_bot_token="123:token",  # noqa: S106 — тестовое значение
        telegram_webhook_secret="secret",  # noqa: S106 — тестовое значение
        public_base_url="https://app.example.test",
    )
    line = await probes.telegram_line(settings, _telegram(info, status_code))
    assert line.status is status
    assert "123:token" not in line.detail


async def test_telegram_probe_without_token_or_secret() -> None:
    assert (await probes.telegram_line(Settings(), None)).status is Status.OFF
    no_secret = Settings(telegram_bot_token="123:token")  # noqa: S106 — тестовое значение
    assert (await probes.telegram_line(no_secret, None)).status is Status.FAIL


async def test_model_line_without_key() -> None:
    hotel = probes.Hotel(SLUG, uuid.uuid4(), _config())
    settings = Settings(service_token_tenant_slug=SLUG)

    def keyless(model: str) -> Any:
        raise ValueError("ANTHROPIC_API_KEY is not set")

    [line] = await probes.model_lines(settings, [hotel], keyless)
    assert (line.name, line.status) == (f"Модель {settings.llm_model}", Status.FAIL)


def test_table_and_exit_code() -> None:
    lines = [Line("Redis", Status.OK, "ключ"), Line("Антивирус", Status.OFF, "fake")]
    assert exit_code(lines) == 0
    assert "Итог: всё включённое работает." in render("Заголовок", lines)
    failed = [*lines, Line("Модель", Status.FAIL, "ключ")]
    assert exit_code(failed) == 1
    assert "✗ 1" in render("Заголовок", failed)


# --- Часть app целиком на временной базе ---------------------------------------------


async def _hotel(**config: Any) -> uuid.UUID:
    async with platform_session_scope() as session:
        tenant = Tenant(slug=SLUG, name="Тестовый отель")
        session.add(tenant)
        await session.flush()
        await store_tenant_config(session, tenant.id, _config(**config))
        return tenant.id


async def test_model_line_without_service_hotel(canonical_database: None) -> None:
    settings = Settings(service_token_tenant_slug="no-such-hotel")
    [line] = await probes.model_lines(settings, [], lambda model: MockLlmProvider(model=model))
    assert (line.name, line.status) == ("Модель", Status.FAIL)


async def test_app_part_end_to_end(
    canonical_database: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SERVICE_TOKEN_TENANT_SLUG", SLUG)
    monkeypatch.setenv("FILE_STORAGE_BACKEND", "local")
    monkeypatch.setenv("FILE_STORAGE_ROOT", str(tmp_path))
    monkeypatch.setenv("FILE_ENCRYPTION_KEY", FILE_KEY)
    get_settings.cache_clear()
    settings = get_settings()
    tenant_id = await _hotel(mentor_enabled=True)
    await record_worker_heartbeat()
    lines = await run_app_checks(
        settings, provider_for=lambda model: MockLlmProvider(model=model, text="o")
    )
    statuses = _statuses(lines)
    assert statuses[probes.DATABASE] is Status.OK
    assert statuses[probes.FILES] is Status.OK
    assert statuses[probes.ENCRYPTION] is Status.OK
    assert statuses[probes.WORKER] is Status.OK
    assert statuses[f"Модель {settings.llm_model}"] is Status.OK
    assert statuses[f"{probes.KNOWLEDGE}: {SLUG}"] is Status.FAIL  # кодекс не загружен
    assert statuses[f"{SLUG}: mentor_enabled"] is Status.FAIL  # LLM_MODEL_MENTOR пуст
    with tenant_context(tenant_id):
        async with session_scope() as session:
            calls = await session.scalar(select(func.count()).select_from(LlmCallLog))
    assert calls == 1
    assert [path for path in tmp_path.rglob("*") if path.is_file()] == []
