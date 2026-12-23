"""Часть проверки в контейнере `app` (#1754): каждая включённая функция проверена делом.

Делом — значит тем же путём, каким ходит приложение: файл пишется, читается и удаляется
адаптером хранилища, антивирус получает чистый текст и строку EICAR, ключ VAPID подписывает
пробный токен, модель отвечает на один вызов. Данные отеля проверка не пишет: пробный файл —
в каталоге нулевого тенанта (его нет ни у одного отеля) и удаляется, ключ Redis — свой и
удаляется. Читает — последний файл отеля (ключ шифрования открывает его в памяти, наружу не
идёт ничего), кодекс «Наставника» и пульс воркера. Остаётся одна запись — строка стоимости
вызова модели в `llm_call_log` отеля `SERVICE_TOKEN_TENANT_SLUG`: шлюз пишет её каждому
вызову (FOUNDATION §7.2). Имён, текстов и секретов в выводе нет.
"""

from __future__ import annotations

import base64
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final, Protocol
from urllib.parse import urlsplit

import httpx
import redis.asyncio as redis
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from sqlalchemy import select, text

from hospitality.ai.gateway import api as gateway
from hospitality.integrations.accounting import build_accounting
from hospitality.integrations.exchange_rates import build_exchange_rates
from hospitality.integrations.mailbox import build_mailbox
from hospitality.integrations.pms import build_pms
from hospitality.integrations.speech import build_speech
from hospitality.integrations.time_clock import build_time_clock
from hospitality.integrations.virus_scan.fake import EICAR_TEST_FILE
from hospitality.integrations.weather import build_weather
from hospitality.integrations.web_push import VapidWebPushAdapter, build_web_push
from hospitality.modules.guests.api import MAX_GUESTS_PER_STAY
from hospitality.modules.mentor import api as mentor
from hospitality.platform.config import TenantConfig, load_tenant_config
from hospitality.platform.file_content import decrypt_object, encrypt_object
from hospitality.platform.files import UploadedFile, read_file
from hospitality.platform.models import Tenant
from hospitality.shared.config import Settings, file_encryption_key_bytes
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.heartbeat import read_heartbeat_age_seconds
from hospitality.shared.ports.file_storage import (
    FileStoragePort,
    StoredObjectNotFoundError,
    build_storage_key,
)
from hospitality.shared.ports.virus_scan import VirusScanPort, VirusScanUnavailableError
from hospitality.shared.tenancy import tenant_context
from hospitality.tools.release_check_rules import PORT_LINES, PURPOSE_MODEL_SETTING
from hospitality.tools.release_check_table import Line, fail, off, ok

DATABASE: Final = "База данных"
REDIS: Final = "Redis"
ENCRYPTION: Final = "Шифрование файлов"
WORKER: Final = "Пульс воркера"
KNOWLEDGE: Final = "База знаний"
TELEGRAM: Final = "Telegram гостя"
FILES: Final = PORT_LINES["file_storage"].name
ANTIVIRUS: Final = PORT_LINES["virus_scan"].name
PUSH: Final = PORT_LINES["web_push"].name

# Каталог пробы — нулевой тенант: uuid4 отеля нулевым не бывает.
_PROBE_TENANT: Final = uuid.UUID(int=0)
_PROBE_PURPOSE: Final = "release_check"
_PROBE_BYTES: Final = b"necturn release check\n"
_REDIS_TIMEOUT_SECONDS: Final = 5.0
_HTTP_TIMEOUT_SECONDS: Final = 10.0
# Responses API OpenAI не принимает `max_output_tokens` меньше 16; у Anthropic — один токен.
_OPENAI_MIN_OUTPUT_TOKENS: Final = 16
# Очередь Telegram, которую сервер не забирает: после выкладки она рассасывается за секунды.
_TELEGRAM_PENDING_LIMIT: Final = 20
_PUSH_PROBE_ENDPOINT: Final = "https://push.invalid/release-check"

ProviderFor = Callable[[str], gateway.LlmProvider]


@dataclass(frozen=True)
class Hotel:
    slug: str
    tenant_id: uuid.UUID
    config: TenantConfig


class _Checkable(Protocol):
    backend: str

    async def check(self) -> bool: ...


# Порты без своей проверки делом — `check()` живого адаптера; у трёх остальных строки ниже.
GENERIC_PORTS: Final[dict[str, Callable[[Settings], _Checkable]]] = {
    "pms": lambda settings: build_pms(settings, max_guests=MAX_GUESTS_PER_STAY),
    "time_clock": build_time_clock,
    "mailbox": build_mailbox,
    "weather": build_weather,
    "exchange_rates": build_exchange_rates,
    "speech": lambda _settings: build_speech(),
    "accounting": lambda _settings: build_accounting(),
}


def _probe_key() -> str:
    return build_storage_key(_PROBE_TENANT, _PROBE_PURPOSE, uuid.uuid4(), "txt")


async def database_line() -> Line:
    async with platform_session_scope() as session:
        await session.execute(text("SELECT 1"))
    return ok(DATABASE, "соединение и запрос")


async def redis_line(settings: Settings) -> Line:
    client = redis.from_url(
        settings.redis_dsn,
        socket_connect_timeout=_REDIS_TIMEOUT_SECONDS,
        socket_timeout=_REDIS_TIMEOUT_SECONDS,
    )
    key = f"release-check:{uuid.uuid4().hex}"
    try:
        await client.set(key, b"1", px=60_000)
        read = await client.get(key)
        await client.delete(key)
    finally:
        await client.aclose()
    if read != b"1":
        return fail(REDIS, "записанный ключ не прочитался — docker compose logs redis")
    return ok(REDIS, "ключ записан, прочитан и удалён")


async def load_hotels() -> tuple[list[Hotel], list[Line]]:
    """Отели с конфигом; конфиг, не прошедший схему, — ✗ строкой, а не падение проверки."""
    hotels: list[Hotel] = []
    broken: list[Line] = []
    async with platform_session_scope() as session:
        rows = (
            await session.execute(
                select(Tenant.id, Tenant.slug)
                .where(Tenant.config.is_not(None))
                .order_by(Tenant.slug)
            )
        ).all()
        for tenant_id, slug in rows:
            try:
                config = await load_tenant_config(session, tenant_id)
            except AppError as exc:
                broken.append(fail(f"{slug}: конфиг отеля", f"не читается — статья {exc.code}"))
                continue
            hotels.append(Hotel(slug, tenant_id, config))
    return hotels, broken


async def file_storage_line(storage: FileStoragePort) -> Line:
    if storage.backend == "fake":
        return off(FILES, "FILE_STORAGE_BACKEND=fake — файлы в памяти процесса")
    key = _probe_key()
    await storage.put(key, _PROBE_BYTES, "text/plain")
    try:
        read = await storage.get(key)
    finally:
        await storage.delete(key)
    try:
        await storage.get(key)
    except StoredObjectNotFoundError:
        pass
    else:
        return fail(FILES, "пробный файл не удалился — права на том files_data")
    if read != _PROBE_BYTES:
        return fail(FILES, "прочитано не то, что записано — том files_data")
    return ok(FILES, "пробный файл записан, прочитан и удалён")


async def encryption_line(
    settings: Settings, storage: FileStoragePort, hotels: list[Hotel]
) -> Line:
    key = file_encryption_key_bytes(settings)
    if key is None:
        return off(ENCRYPTION, "FILE_ENCRYPTION_KEY не задан")
    probe_key = _probe_key()
    if decrypt_object(encrypt_object(_PROBE_BYTES, key, probe_key), key, probe_key) != _PROBE_BYTES:
        return fail(ENCRYPTION, "пробные байты не расшифровались")
    if storage.backend == "fake":
        return ok(ENCRYPTION, "пробные байты зашифрованы и открыты; файлов отелей здесь нет")
    opened = 0
    for hotel in hotels:
        with tenant_context(hotel.tenant_id):
            async with session_scope() as session:
                file_id = await session.scalar(
                    select(UploadedFile.id).order_by(UploadedFile.created_at.desc()).limit(1)
                )
            if file_id is None:
                continue
            try:
                await read_file(file_id)
            except AppError as exc:
                return fail(
                    ENCRYPTION,
                    f"{hotel.slug}: последний файл не открывается — статья {exc.code}; "
                    "ключ не тот, которым шифровали? (secrets.md, раздел 2а)",
                )
        opened += 1
    found = f"последний файл открыт у отелей: {opened}" if opened else "файлов у отелей ещё нет"
    return ok(ENCRYPTION, f"пробные байты зашифрованы и открыты; {found}")


async def antivirus_line(scanner: VirusScanPort) -> Line:
    if scanner.backend == "fake":
        return off(ANTIVIRUS, "VIRUS_SCAN_BACKEND=fake")
    try:
        clean = await scanner.scan(b"necturn release check: clean text\n")
        eicar = await scanner.scan(EICAR_TEST_FILE)
    except VirusScanUnavailableError:
        return fail(
            ANTIVIRUS,
            "clamav не отвечает: контейнера нет или он ещё качает базы (до 6 мин) — "
            "COMPOSE_PROFILES=antivirus в .env, docker compose ps clamav",
        )
    if clean.infected:
        return fail(ANTIVIRUS, f"чистый текст назван заражённым ({clean.signature})")
    if not eicar.infected:
        return fail(ANTIVIRUS, "тестовая строка EICAR пропущена — базы clamav не загружены")
    return ok(ANTIVIRUS, f"чистый текст пропущен, EICAR пойман ({eicar.signature})")


async def push_line(settings: Settings) -> Line:
    if settings.staff_push_backend == "fake":
        return off(PUSH, "STAFF_PUSH_BACKEND=fake")
    adapter = build_web_push(settings)
    if not isinstance(adapter, VapidWebPushAdapter):
        return fail(
            PUSH,
            "отправка включена (STAFF_PUSH_BACKEND=vapid), а ключа нет — у сотрудников нет "
            "кнопки уведомлений; STAFF_PUSH_VAPID_PRIVATE_KEY (secrets.md)",
        )
    if not _vapid_signature_valid(adapter.authorization(_PUSH_PROBE_ENDPOINT)):
        return fail(PUSH, "подпись VAPID не сходится с открытым ключом — ключ испорчен")
    return ok(PUSH, "ключ VAPID подписал пробный токен, подпись сошлась с открытым ключом")


def _vapid_signature_valid(authorization: str) -> bool:
    token_part, key_part = authorization.removeprefix("vapid ").split(", ")
    signing_input, _, signature = token_part.removeprefix("t=").rpartition(".")
    public_key = ec.EllipticCurvePublicKey.from_encoded_point(
        ec.SECP256R1(), _b64url(key_part.removeprefix("k="))
    )
    raw = _b64url(signature)
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    try:
        public_key.verify(der, signing_input.encode(), ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        return False
    return True


def _b64url(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


async def worker_line(settings: Settings) -> Line:
    age = await read_heartbeat_age_seconds()
    limit = settings.alert_worker_heartbeat_max_age_seconds
    if age is None:
        return fail(WORKER, "строки пульса нет — docker compose logs worker")
    if age > limit:
        return fail(
            WORKER,
            f"последний круг {age:.0f} с назад, порог {limit:.0f} с — "
            "docker compose ps worker, docker compose logs worker",
        )
    return ok(WORKER, f"последний круг {age:.0f} с назад")


async def model_lines(
    settings: Settings, hotels: list[Hotel], provider_for: ProviderFor
) -> list[Line]:
    """Каждая заданная модель — один вызов; у Anthropic — `max_tokens=1` (issue, п. 3)."""
    models: dict[str, gateway.LlmPurpose] = {}
    for purpose, setting in PURPOSE_MODEL_SETTING.items():
        if model := getattr(settings, setting):
            models.setdefault(model, purpose)
    slug = settings.service_token_tenant_slug
    tenant_id = next((hotel.tenant_id for hotel in hotels if hotel.slug == slug), None)
    if tenant_id is None:
        async with platform_session_scope() as session:
            tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == slug))
    if tenant_id is None:
        return [
            fail(
                "Модель",
                f"отеля {slug} (SERVICE_TOKEN_TENANT_SLUG) нет — вызов не к кому записать",
            )
        ]
    return [
        await _model_line(model, purpose, tenant_id, provider_for)
        for model, purpose in models.items()
    ]


async def _model_line(
    model: str,
    purpose: gateway.LlmPurpose,
    tenant_id: uuid.UUID,
    provider_for: ProviderFor,
) -> Line:
    name = f"Модель {model}"
    try:
        provider = provider_for(model)
    except ValueError:
        return fail(name, "ключ её провайдера пуст — модель не ответит никому (secrets.md)")
    request = gateway.LlmRequest(
        messages=[gateway.LlmMessage(role="user", content="ok")],
        max_tokens=1 if provider.name == "anthropic" else _OPENAI_MIN_OUTPUT_TOKENS,
        thinking_off=True,
        purpose=purpose,
    )
    try:
        with tenant_context(tenant_id):
            await gateway.complete(request, provider=provider)
    except AppError as exc:
        return fail(name, f"не ответила — баланс и ключ у провайдера, статья {exc.code}")
    return ok(name, f"ответила на один вызов (назначение {purpose})")


async def knowledge_lines(settings: Settings, hotels: list[Hotel]) -> list[Line]:
    """Кодекс «Наставника» — единственные документы с индексом на платформе сегодня."""
    mentor_hotels = [hotel for hotel in hotels if hotel.config.mentor_enabled]
    if not mentor_hotels:
        return [off(KNOWLEDGE, "«Наставник» не включён ни у одного отеля")]
    lines = []
    for hotel in mentor_hotels:
        name = f"{KNOWLEDGE}: {hotel.slug}"
        with tenant_context(hotel.tenant_id):
            codex = await mentor.get_codex()
            if codex is None:
                lines.append(fail(name, "кодекс не загружен — «Наставнику» не на что опереться"))
                continue
            pending = await mentor.list_articles_needing_embedding(settings.llm_embedding_model)
        tail = f", без вектора {len(pending)} — получат его при первом вопросе" if pending else ""
        lines.append(ok(name, f"кодекс «Наставника»: статей {codex.article_count}{tail}"))
    return lines


async def telegram_line(settings: Settings, transport: httpx.AsyncBaseTransport | None) -> Line:
    if not settings.telegram_bot_token:
        return off(TELEGRAM, "TELEGRAM_BOT_TOKEN не задан")
    if not settings.telegram_webhook_secret:
        return fail(TELEGRAM, "TELEGRAM_WEBHOOK_SECRET пуст — сервер отвергнет каждое сообщение")
    url = f"{settings.telegram_api_base_url}/bot{settings.telegram_bot_token}/getWebhookInfo"
    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_SECONDS, transport=transport) as client:
            response = await client.get(url)
    except httpx.HTTPError as exc:
        return fail(TELEGRAM, f"Telegram недоступен ({type(exc).__name__})")
    if response.status_code != 200:
        return fail(TELEGRAM, f"Telegram ответил {response.status_code} — токен бота неверен")
    info = response.json().get("result") or {}
    hook = str(info.get("url") or "")
    if not hook:
        return fail(TELEGRAM, "вебхук не задан — бот не получает сообщений (telegram.md)")
    if urlsplit(hook).hostname != urlsplit(settings.public_base_url).hostname:
        return fail(TELEGRAM, "вебхук ведёт не на этот сервер — PUBLIC_BASE_URL и telegram.md")
    pending = int(info.get("pending_update_count") or 0)
    if pending > _TELEGRAM_PENDING_LIMIT:
        error = str(info.get("last_error_message") or "")[:120]
        return fail(TELEGRAM, f"сообщений ждут доставки: {pending}; Telegram пишет: {error}")
    detail = f"вебхук на этот сервер, ждут доставки: {pending}"
    if isinstance(error_at := info.get("last_error_date"), int):
        detail += f"; последняя ошибка доставки {(time.time() - error_at) / 60:.0f} мин назад"
    return ok(TELEGRAM, detail)


async def port_line(port: str, settings: Settings) -> Line:
    line = PORT_LINES[port]
    adapter = GENERIC_PORTS[port](settings)
    if adapter.backend == "fake":
        setting = line.backend_setting
        return off(line.name, f"{setting.upper()}=fake" if setting else "адаптер один — Fake")
    if await adapter.check():
        return ok(line.name, f"{adapter.backend}: адаптер отвечает")
    return fail(line.name, f"{adapter.backend}: не отвечает — integrations/{port}/README.md")
