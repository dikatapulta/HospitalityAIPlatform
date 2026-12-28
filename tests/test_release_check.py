"""Проверка сервера после обновления (#1754): реестр полный, противоречия и строки части app.

Реестр (`tools/release_check_rules.py`) — как таблица операций у `test_launch_profile.py`:
новый выключатель `ENABLE_*`, флаг отеля `*_enabled`, модель `LLM_MODEL*`, порт
`shared/ports/` или сервис серверного compose без строки краснит тест — сначала решение,
что ему нужно и какая строка за ним смотрит, потом слияние.
"""

from __future__ import annotations

import asyncio
import contextlib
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
from hospitality.tools import release_check_ports as port_checks
from hospitality.tools import release_check_probes as probes
from hospitality.tools.generate_vapid_key import generate_vapid_key
from hospitality.tools.release_check import run_app_checks
from hospitality.tools.release_check_rules import (
    ENV_FLAG_NEEDS,
    PORT_LINES,
    PORT_TYPE_FILES,
    PURPOSE_MODEL_SETTING,
    SERVICE_LINES,
    TENANT_FLAG_RULES,
    settings_contradictions,
    tenant_contradictions,
    tenant_switched_off,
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


def _flags(model: type[BaseModel], prefix: str = "") -> dict[str, bool]:
    """Булевы `*enabled` модели и её вложенных разделов — путь через точку → умолчание."""
    found: dict[str, bool] = {}
    for name, field in model.model_fields.items():
        annotation = field.annotation
        options = get_args(annotation) if get_origin(annotation) in (Union, types.UnionType) else ()
        nested = [
            option
            for option in (annotation, *options)
            if isinstance(option, type) and issubclass(option, BaseModel)
        ]
        if annotation is bool and name.endswith("enabled"):
            found[prefix + name] = field.default is True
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
    assert set(_flags(TenantConfig)) == set(TENANT_FLAG_RULES)


def test_every_model_and_purpose_is_probed() -> None:
    assert set(get_args(LlmPurpose)) == set(PURPOSE_MODEL_SETTING)
    models = {name for name in Settings.model_fields if name.startswith("llm_model")}
    assert models == set(PURPOSE_MODEL_SETTING.values())


def test_every_port_and_backend_has_a_line() -> None:
    ports = {path.stem for path in PORTS_DIR.glob("*.py") if path.stem != "__init__"}
    ports |= {path.name for path in PORTS_DIR.iterdir() if (path / "__init__.py").is_file()}
    assert ports == set(PORT_LINES) | set(PORT_TYPE_FILES)
    assert set(PORT_TYPE_FILES.values()) <= set(PORT_LINES)
    by_deed = {"file_storage", "virus_scan", "web_push"}
    assert set(port_checks.GENERIC_PORTS) == set(PORT_LINES) - by_deed
    backends = {name for name in Settings.model_fields if name.endswith("_backend")}
    assert backends == {line.backend_setting for line in PORT_LINES.values()} - {None}


def test_port_type_files_declare_no_port() -> None:
    for name in PORT_TYPE_FILES:
        assert "(Protocol)" not in (PORTS_DIR / f"{name}.py").read_text(encoding="utf-8")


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


def test_flags_on_by_default_are_off_without_a_model() -> None:
    """Их никто не включал руками: пустая модель — «выключено», а не повод к откату (#1898)."""
    config = _config(memos_enabled=True, showroom={"enabled": True, "sales_category_key": "sales"})
    assert tenant_contradictions(SLUG, config, Settings()) == []
    lines = tenant_switched_off(SLUG, config, Settings())
    assert [(line.name, line.status, line.detail) for line in lines] == [
        (f"{SLUG}: memo_format_enabled", Status.OFF, "LLM_MODEL_MEMOS пуст"),
        (f"{SLUG}: showroom.assistant_enabled", Status.OFF, "LLM_MODEL_SHOWROOM пуст"),
    ]
    models = Settings(llm_model_memos="claude-sonnet-5", llm_model_showroom="claude-sonnet-5")
    assert tenant_switched_off(SLUG, config, models) == []
    # Раздел выключен или флаг снят руками — говорить не о чем.
    assert tenant_switched_off(SLUG, _config(), Settings()) == []
    unset = _config(memos_enabled=True, memo_format_enabled=False)
    assert tenant_switched_off(SLUG, unset, Settings()) == []


def test_only_flags_on_by_default_may_be_off_without_a_model() -> None:
    """Новый флаг с умолчанием `True` не краснит отель, который его не включал; включённый
    руками флаг без модели остаётся ✗."""
    on_by_default = {path for path, default in _flags(TenantConfig).items() if default}
    demanding = {
        path
        for path in on_by_default
        if any(need(Settings()) is not None for need in TENANT_FLAG_RULES[path].needs)
    }
    assert demanding == set()
    quiet = {path for path, rule in TENANT_FLAG_RULES.items() if rule.off_without}
    assert quiet <= on_by_default


def test_memo_rules_apply_only_with_memos_on() -> None:
    attachments = {"memo_attachments_enabled": True, "memo_format_enabled": False}
    assert tenant_contradictions(SLUG, _config(**attachments), Settings()) == []
    lines = tenant_contradictions(SLUG, _config(memos_enabled=True, **attachments), Settings())
    assert [line.name for line in lines] == [f"{SLUG}: memo_attachments_enabled"] * 2


def test_memo_routes_without_attachments_are_a_contradiction() -> None:
    """Порядок денежной записки стоит на отметке, которой без приёма вложений нет (spec 0117 §3)."""
    routes = {"memos_enabled": True, "memo_format_enabled": False, "memo_routes_enabled": True}
    [line] = tenant_contradictions(SLUG, _config(**routes), Settings())
    assert (line.name, line.status) == (f"{SLUG}: memo_routes_enabled", Status.FAIL)
    assert "memo_attachments_enabled" in line.detail
    both = _config(**routes, memo_attachments_enabled=True)
    names = {line.name for line in tenant_contradictions(SLUG, both, Settings())}
    assert f"{SLUG}: memo_routes_enabled" not in names
    # Выплатам вложения не нужны: основание — текст записки.
    payouts = {**routes, "memo_routes_enabled": False, "memo_payout_routes_enabled": True}
    assert tenant_contradictions(SLUG, _config(**payouts), Settings()) == []


def test_opera_source_needs_opera_backend() -> None:
    config = _config(pms_source="opera_report")
    [line] = tenant_contradictions(SLUG, config, Settings(pms_backend="fake"))
    assert "PMS_BACKEND=opera_report" in line.detail
    assert tenant_contradictions(SLUG, config, Settings(pms_backend="opera_report")) == []


# Контур отеля — и с меткой `pilot`, и с забытой меткой: тогда его выдают отель и адрес (#389).
HOTEL_CONTOURS: list[dict[str, Any]] = [
    {"sentry_environment": "pilot"},
    {"sentry_environment": "staging", "telegram_tenant_slug": "some-hotel"},
]
STAGING: dict[str, Any] = {
    "sentry_environment": "staging",
    "telegram_tenant_slug": "demo-hotel",
    "public_base_url": "https://staging.example.test",
}
FAKE_ON_HOTEL: dict[str, dict[str, Any]] = {
    "enable_online_payments": {},
    "enable_sales_draft_from_letter": {
        "enable_sales_draft": True,
        "llm_model_sales": "claude-sonnet-5",
    },
    "enable_sales_market_report": {},
    "enable_sales_news": {"llm_model_sales": "claude-sonnet-5"},
}


@pytest.mark.parametrize("contour", HOTEL_CONTOURS)
@pytest.mark.parametrize("flag", FAKE_ON_HOTEL)
def test_fake_behind_a_feature_is_a_contradiction_on_hotel(
    flag: str, contour: dict[str, Any]
) -> None:
    fields = {flag: True, **FAKE_ON_HOTEL[flag]}
    [line] = settings_contradictions(Settings(**fields, **contour))
    assert (line.name, line.status) == (flag.upper(), Status.FAIL)
    # Dev и staging живут на Fake намеренно (ADR-007): учебный режим — не противоречие.
    assert settings_contradictions(Settings(**fields)) == []
    assert settings_contradictions(Settings(**fields, **STAGING)) == []


def test_live_news_feed_is_no_contradiction_on_hotel() -> None:
    fields: dict[str, Any] = {"enable_sales_news": True, "sentry_environment": "pilot"}
    live = Settings(**fields, news_feed_backend="rss", llm_model_sales="claude-sonnet-5")
    assert settings_contradictions(live) == []
    [line] = settings_contradictions(Settings(**fields, news_feed_backend="rss"))
    assert "LLM_MODEL_SALES" in line.detail


@pytest.mark.parametrize(
    ("flag", "needed"),
    [
        ("enable_sales_payment_links", "ENABLE_ONLINE_PAYMENTS"),
        ("enable_sales_draft", "LLM_MODEL_SALES"),
        ("enable_sales_draft_from_letter", "ENABLE_SALES_DRAFT"),
    ],
)
def test_sales_flag_without_its_pair_is_a_contradiction(flag: str, needed: str) -> None:
    fields: dict[str, Any] = {flag: True}
    [line] = settings_contradictions(Settings(**fields))
    assert (line.name, line.status) == (flag.upper(), Status.FAIL)
    assert line.detail.endswith(needed)


def test_operator_panel_on_hotel_server_is_a_contradiction() -> None:
    settings = Settings(enable_operator_panel=True, sentry_environment="pilot")
    assert [line.name for line in settings_contradictions(settings)] == ["ENABLE_OPERATOR_PANEL"]
    assert settings_contradictions(Settings(enable_operator_panel=True)) == []


@pytest.mark.parametrize("contour", HOTEL_CONTOURS)
def test_mentor_voice_needs_live_speech(contour: dict[str, Any]) -> None:
    config = _config(mentor_enabled=True, mentor_voice_enabled=True)
    fields = {"llm_model_mentor": "gpt-6-luna", **contour}
    [line] = tenant_contradictions(SLUG, config, Settings(**fields))
    assert (line.name, line.status) == (f"{SLUG}: mentor_voice_enabled", Status.FAIL)
    assert "SPEECH_BACKEND=local_http" in line.detail
    live = Settings(**fields, speech_backend="local_http")
    assert tenant_contradictions(SLUG, config, live) == []
    without_mentor = _config(mentor_voice_enabled=True)
    assert tenant_contradictions(SLUG, without_mentor, Settings(**fields)) == []


async def test_speech_backend_without_its_container_fails() -> None:
    settings = Settings(speech_backend="local_http", speech_service_url="http://127.0.0.1:1")
    line = await port_checks.port_line("speech", settings)
    assert (line.name, line.status) == (SERVICE_LINES["speech"], Status.FAIL)


def test_mentor_lesson_and_kazakh_need_the_mentor_model() -> None:
    config = _config(mentor_enabled=True, mentor_lesson_enabled=True, mentor_kazakh_enabled=True)
    lines = tenant_contradictions(SLUG, config, Settings())
    assert {line.name for line in lines} == {
        f"{SLUG}: mentor_enabled",
        f"{SLUG}: mentor_lesson_enabled",
        f"{SLUG}: mentor_kazakh_enabled",
    }


def test_welcome_training_needs_files_and_no_model() -> None:
    """Фото курса — файлы отеля; ни модель, ни «Наставник» Welcome-тренингу не нужны (spec 0118)."""
    config = _config(mentor_welcome_enabled=True)
    lines = tenant_contradictions(SLUG, config, Settings(file_storage_backend="fake"))
    assert [line.name for line in lines] == [f"{SLUG}: mentor_welcome_enabled"]
    live = Settings(file_storage_backend="local", file_encryption_key=FILE_KEY)
    assert tenant_contradictions(SLUG, config, live) == []


def test_prearrival_needs_opera_live_mail_and_a_key() -> None:
    stages = {
        "links_enabled": True,
        "messages": "auto",
        "mailbox": "frontdesk@example.test",
        "form_enabled": True,
    }
    config = _config(pms_source="opera_report", prearrival=stages)
    # Ключ — явно пустой: окружение процесса могло получить его от соседнего теста.
    bare = Settings(sentry_environment="pilot", file_encryption_key="")
    lines = tenant_contradictions(SLUG, config, bare)
    assert sorted(line.name for line in lines) == [
        f"{SLUG}: pms_source",
        f"{SLUG}: prearrival.form_enabled",  # писем нет
        f"{SLUG}: prearrival.form_enabled",  # ключа нет
        f"{SLUG}: prearrival.links_enabled",
        f"{SLUG}: prearrival.messages",
    ]
    live = Settings(
        sentry_environment="pilot",
        pms_backend="opera_report",
        mailbox_backend="imap_smtp",
        file_encryption_key=FILE_KEY,
    )
    assert tenant_contradictions(SLUG, config, live) == []


def test_sales_mailbox_needs_live_mail_only_with_sales_on() -> None:
    box = {"mailboxes": [{"department": "rooms", "address": "sales@example.test"}]}
    hotel = Settings(sentry_environment="pilot")
    [line] = tenant_contradictions(SLUG, _config(sales_enabled=True, sales=box), hotel)
    assert line.name == f"{SLUG}: sales.mailboxes"
    assert "MAILBOX_BACKEND=imap_smtp" in line.detail
    assert tenant_contradictions(SLUG, _config(sales=box), hotel) == []
    assert tenant_contradictions(SLUG, _config(sales_enabled=True), hotel) == []


# --- Строки части app -----------------------------------------------------------------


@pytest.mark.parametrize("port", sorted(port_checks.GENERIC_PORTS))
async def test_every_generic_port_line_is_built(port: str) -> None:
    """Сборка адаптера сменила вид вызова — строка упала бы на сервере, а не здесь."""
    line = await port_checks.port_line(port, Settings())
    assert line.name == PORT_LINES[port].name
    assert line.status is not Status.FAIL


async def test_news_line_does_not_claim_the_feeds_answer() -> None:
    line = await port_checks.port_line("news_feed", Settings(news_feed_backend="rss"))
    assert line.status is Status.OK
    assert "ленты не спрашивались" in line.detail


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


class _Redis:
    """Redis пробы в памяти: в CI живого Redis нет (в сервисах ci.yml только Postgres)."""

    def __init__(self) -> None:
        self.keys: dict[str, bytes] = {}

    async def set(self, key: str, value: bytes, *, px: int) -> None:
        self.keys[key] = value

    async def get(self, key: str) -> bytes | None:
        return self.keys.get(key)

    async def delete(self, key: str) -> None:
        del self.keys[key]

    async def aclose(self) -> None:
        return None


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


async def _beating_worker() -> None:
    while True:
        await record_worker_heartbeat()
        await asyncio.sleep(0.05)


async def test_app_part_end_to_end(
    canonical_database: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SERVICE_TOKEN_TENANT_SLUG", SLUG)
    monkeypatch.setenv("FILE_STORAGE_BACKEND", "local")
    monkeypatch.setenv("FILE_STORAGE_ROOT", str(tmp_path))
    monkeypatch.setenv("FILE_ENCRYPTION_KEY", FILE_KEY)
    get_settings.cache_clear()
    settings = get_settings()
    memory = _Redis()
    monkeypatch.setattr(
        probes, "redis", types.SimpleNamespace(from_url=lambda dsn, **options: memory)
    )
    tenant_id = await _hotel(mentor_enabled=True, memos_enabled=True)
    worker = asyncio.create_task(_beating_worker())
    try:
        lines = await run_app_checks(
            settings, provider_for=lambda model: MockLlmProvider(model=model, text="o")
        )
    finally:
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker
    statuses = _statuses(lines)
    assert statuses[probes.DATABASE] is Status.OK
    assert statuses[probes.REDIS] is Status.OK
    assert memory.keys == {}  # пробный ключ удалён
    assert statuses[probes.FILES] is Status.OK
    assert statuses[probes.ENCRYPTION] is Status.OK
    assert statuses[probes.WORKER] is Status.OK
    assert statuses[f"Модель {settings.llm_model}"] is Status.OK
    assert statuses[f"{probes.KNOWLEDGE}: {SLUG}"] is Status.FAIL  # кодекс не загружен
    assert statuses[f"{SLUG}: mentor_enabled"] is Status.FAIL  # LLM_MODEL_MENTOR пуст
    assert statuses[f"{SLUG}: memo_format_enabled"] is Status.OFF  # LLM_MODEL_MEMOS пуст
    assert [line for line in lines if line.detail.startswith("проверка упала")] == []
    with tenant_context(tenant_id):
        async with session_scope() as session:
            calls = await session.scalar(select(func.count()).select_from(LlmCallLog))
    assert calls == 1
    assert [path for path in tmp_path.rglob("*") if path.is_file()] == []
