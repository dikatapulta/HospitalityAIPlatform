"""Общие фикстуры тестов (Task 0007/0008/0009).

Приложение собирается настоящим composition root (`create_app`) — так тесты
проверяют и сам канон, и его подключение. Служебные роуты добавляются поверх,
чтобы не тащить тестовый код в приложение.

Фикстуры БД: каждый тест получает СВЕЖУЮ временную базу — `migrated_database_name`
создаёт её копией шаблона, а шаблон один раз за процесс pytest поднимается
`alembic upgrade head` (#526); `canonical_database` направляет канонический путь
(настройки → engine → session_scope) на неё. Нужен работающий Postgres
(`make dev`); без него DB-тесты пропускаются локально и падают в CI.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import asyncpg
import pytest
import structlog
from alembic import command
from alembic.config import Config
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, settings

from hospitality.app import create_app
from hospitality.integrations.accounting import FakeAccountingAdapter
from hospitality.integrations.file_storage import FakeFileStorageAdapter
from hospitality.integrations.mailbox import FakeMailboxAdapter
from hospitality.integrations.market_report import FakeMarketReportAdapter
from hospitality.integrations.payments import FakePaymentAdapter
from hospitality.integrations.pms import FakePmsAdapter
from hospitality.integrations.text_anonymizer import FakeTextAnonymizerAdapter
from hospitality.integrations.time_clock import FakeTimeClockAdapter
from hospitality.integrations.virus_scan import FakeVirusScanAdapter
from hospitality.platform import staff_credentials
from hospitality.platform.config_cache import clear_tenant_config_cache
from hospitality.shared import events, ratelimit
from hospitality.shared.config import get_settings
from hospitality.shared.db import APP_DB_ROLE, get_engine
from hospitality.shared.errors import AppError
from hospitality.shared.middleware import get_correlation_id
from hospitality.shared.ports.accounting.port import accounting_or_none, set_accounting
from hospitality.shared.ports.file_storage import file_storage_or_none, set_file_storage
from hospitality.shared.ports.mailbox import mailbox_or_none, set_mailbox
from hospitality.shared.ports.market_report import (
    market_report_reader_or_none,
    set_market_report_reader,
)
from hospitality.shared.ports.payments import payments_or_none, set_payments
from hospitality.shared.ports.pms import pms_or_none, set_pms
from hospitality.shared.ports.text_anonymizer import set_text_anonymizer, text_anonymizer_or_none
from hospitality.shared.ports.time_clock import set_time_clock, time_clock_or_none
from hospitality.shared.ports.virus_scan import (
    get_virus_scanner,
    set_virus_scanner,
    virus_scanner_or_none,
)
from tests import ci_durations, ci_select

REPO_ROOT = Path(__file__).resolve().parents[1]

# Тесты на свойства (#1207, tests/test_property_*.py); число примеров — у каждого теста.
# Пример с базой идёт десятки миллисекунд с разбросом — срока на пример нет. Базы
# примеров на диске нет: CI каждый раз чистый, а упавший пример печатается блобом
# для `@reproduce_failure`. Временная БД — одна на все примеры теста (фикстура
# функции), поэтому каждый пример заводит своих тенантов.
settings.register_profile(
    "necturn",
    deadline=None,
    database=None,
    print_blob=True,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
settings.load_profile("necturn")


def pytest_configure(config: pytest.Config) -> None:
    """CI: замер длительностей файлов тестов для деления на части (#1534, tests/ci_durations.py)."""
    ci_durations.configure(config)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """CI: часть полного прогона или лёгкий путь PR с документами (#1057, tests/ci_select.py)."""
    ci_select.select(config, items)


class FakeRateLimitRedis:
    """In-memory реализация протокола `RateLimitRedis` (shared/ratelimit.py).

    CI гоняет юнит-тесты без живого Redis (в сервисах ci.yml только Postgres) —
    счётчик проверяется на этом фейке; живой Redis его видит только smoke-набор.
    `fail` переводит фейк в режим «Redis упал» — для тестов fail-open.
    Он же — протокол `LockRedis` замка хода диалога (`shared/redis_lock.py`):
    подмена `create_redis_client` достаёт и замок. TTL замка не истекает сам —
    тест снимает чужой замок руками из `locks`.
    """

    def __init__(self) -> None:
        self.counters: dict[str, int] = {}
        self.ttls: dict[str, int] = {}
        self.locks: dict[str, str] = {}
        self.lock_rejections = 0
        self.fail = False

    async def set(self, name: str, value: str, *, nx: bool = False, px: int | None = None) -> bool:
        if self.fail:
            raise OSError("fake redis is down")
        if nx and name in self.locks:
            self.lock_rejections += 1
            return False
        self.locks[name] = value
        return True

    async def getdel(self, name: str) -> bytes | None:
        # Одноразовое состояние церемоний подписи (`platform/staff_passkeys.py`):
        # пишется тем же `set`, что и замок, и забирается один раз. TTL фейк не ведёт —
        # срок держит сама запись.
        if self.fail:
            raise OSError("fake redis is down")
        value = self.locks.pop(name, None)
        return None if value is None else value.encode()

    async def eval(self, script: str, numkeys: int, *keys_and_args: str) -> int:
        # Единственный скрипт клиентов — снять замок, если он наш (`redis_lock.py`).
        if self.fail:
            raise OSError("fake redis is down")
        name, token = keys_and_args
        if self.locks.get(name) != token:
            return 0
        del self.locks[name]
        return 1

    async def get(self, name: str) -> bytes | None:
        # Живой redis-py отдаёт байты — `peek_rate_limit` разбирает их int(),
        # и фейк обязан быть таким же, иначе тест зеленее продакшена.
        if self.fail:
            raise OSError("fake redis is down")
        value = self.counters.get(name)
        return None if value is None else str(value).encode()

    async def incr(self, name: str, amount: int = 1) -> int:
        if self.fail:
            raise OSError("fake redis is down")
        self.counters[name] = self.counters.get(name, 0) + amount
        return self.counters[name]

    async def expire(self, name: str, time: int) -> bool:
        if self.fail:
            raise OSError("fake redis is down")
        self.ttls[name] = time
        return True

    async def aclose(self) -> None:
        # Вызывается, когда фейк подменяет create_redis_client (клиент на вызов).
        return None


@pytest.fixture(autouse=True)
def _clean_log_context() -> Iterator[None]:
    # Контекст логирования не должен утекать между тестами.
    structlog.contextvars.clear_contextvars()
    yield
    structlog.contextvars.clear_contextvars()


def _drop_closed_stream_handlers() -> None:
    root = logging.getLogger()
    for handler in list(root.handlers):
        stream = getattr(handler, "stream", None)
        if stream is not None and getattr(stream, "closed", False):
            root.removeHandler(handler)


@pytest.fixture(autouse=True)
def _no_root_log_handler_on_closed_stream() -> Iterator[None]:
    """Обработчик корневого логгера на закрытом потоке не переживает тест (#1073).

    `configure_logging` ставит корню `StreamHandler(sys.stdout)`: тест, зовущий `main()`
    инструмента под `capsys`, оставляет его на потоке захвата, который pytest закрыл.
    Следующий тест того же процесса получает в stderr «--- Logging error ---» с
    трассировкой и строками своего исходника — и проверка «секрет не напечатан» краснеет
    от литерала теста. Снимать только закрытые: обработчики pytest (caplog) живут по фазам
    теста, их добавляет и снимает он сам. До теста — на случай виновника из модульных
    тестов `src/`, этот conftest их не видит.
    """
    _drop_closed_stream_handlers()
    yield
    _drop_closed_stream_handlers()


@pytest.fixture(autouse=True)
def _isolated_event_subscribers() -> Iterator[None]:
    """Реестр подписчиков событий — глобальный на процесс (Task 0010): composition
    root воркера заполняет его один раз. Тесты не должны протекать подписками
    друг в друга: снимок до теста — восстановление после."""
    saved_subscribers = {name: list(handlers) for name, handlers in events._subscribers.items()}
    saved_event_types = dict(events._event_types)
    yield
    events._subscribers.clear()
    events._subscribers.update(saved_subscribers)
    events._event_types.clear()
    events._event_types.update(saved_event_types)


@pytest.fixture(autouse=True)
def _frozen_ratelimit_clock() -> Iterator[None]:
    """Часы лимитов стоят на моменте начала теста (#331).

    Окно лимита — номер от настенных часов (`shared/ratelimit.py`, `_window_key`):
    граница окна (600 с у лимитов гостя и персонала, 10 с у тестового пуша) рано
    или поздно ложится внутрь теста между запросами, счёт обнуляется, и тест
    краснеет без регресса. Подменены ссылки `ratelimit.time` и `staff_credentials.time`
    (бюджет входа берёт часы сам и передаёт их явным `now=`, #1762) — остальной
    процесс видит настоящие часы; смену окна проверяет `tests/test_ratelimit.py`
    явным `now=`. Модульный conftest, чьи тесты доходят до лимита, реимпортирует
    фикстуру, как `_clean_log_context`.
    """
    frozen = time.time()
    # Своя MonkeyPatch, не фикстура `monkeypatch`: автофикстура подняла бы её
    # раньше `migrated_database_name`, и откат POSTGRES_DB шёл бы уже после
    # удаления тестовой БД — DROP из неё самой («currently open database»).
    with pytest.MonkeyPatch.context() as patch:
        clock = SimpleNamespace(time=lambda: frozen)
        patch.setattr(ratelimit, "time", clock)
        patch.setattr(staff_credentials, "time", clock)
        yield


# ---------------------------------------------------------------------------
# Временная БД (Task 0008/0009)
# ---------------------------------------------------------------------------


async def _admin_execute(sql: str) -> None:
    settings = get_settings()
    connection = await asyncpg.connect(settings.postgres_dsn, timeout=2)
    try:
        await connection.execute(sql)
    finally:
        await connection.close()


# В CI одна неудачная проверка — ещё не «Postgres недоступен»: под `pytest -n auto`
# подключение раз за прогон не укладывалось в таймаут и красило `check` (#1490).
# Локально попытка одна: без Postgres DB-тесты пропускаются сразу, без пауз.
_CI_PROBE_ATTEMPTS = 3
_PROBE_PAUSE_SECONDS = 1.0


def _postgres_unavailable_reason() -> str | None:
    """None — Postgres отвечает; иначе тип и текст исключения последней попытки."""
    attempts = _CI_PROBE_ATTEMPTS if os.environ.get("CI") else 1
    reason = ""
    for attempt in range(attempts):
        if attempt:
            time.sleep(_PROBE_PAUSE_SECONDS)
        try:
            asyncio.run(_admin_execute("SELECT 1"))
        except (OSError, asyncpg.PostgresError, TimeoutError) as error:
            reason = f"{type(error).__name__}: {error}"
        else:
            return None
    return f"{reason} (попыток: {attempts})"


def database_dsn(database_name: str) -> str:
    """DSN временной БД для asyncpg (без драйвера SQLAlchemy в схеме).

    **Только для тестов самой схемы.** Роль здесь — логин-роль окружения, то
    есть владелец схемы, а в докерном образе Postgres ещё и СУПЕРПОЛЬЗОВАТЕЛЬ:
    RLS она обходит, `SET ROLE hospitality_app` не делает (миграция 0002). Ходить
    по этому DSN в тенантные таблицы значит смотреть на них мимо изоляции — за
    пределами тестов миграций так нельзя, и `shared/db.py` это прямо запрещает.
    Канон доступа к тенантным данным из теста — `session_scope()` внутри
    `tenant_context`; образец рядом: `modules/requests/tests/conftest.py`.
    """
    settings = get_settings()
    return (
        f"postgresql://{settings.postgres_user}:{settings.postgres_password}"
        f"@{settings.postgres_host}:{settings.postgres_port}/{database_name}"
    )


def alembic_config_for(database_name: str) -> Config:
    """Конфиг alembic, нацеленный на конкретную БД (канон фикстур ниже)."""
    settings = get_settings()
    alembic_config = Config(str(REPO_ROOT / "alembic.ini"))
    alembic_config.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    alembic_config.set_main_option(
        "sqlalchemy.url",
        f"postgresql+asyncpg://{settings.postgres_user}:{settings.postgres_password}"
        f"@{settings.postgres_host}:{settings.postgres_port}/{database_name}",
    )
    return alembic_config


@functools.cache
def _ensure_app_role() -> None:
    """Роль приложения кластерная — одна на все БД Postgres (миграция 0002, те же атрибуты).

    Воркеры xdist (#527) поднимают свои шаблоны одновременно, а alembic держит
    всю историю одной транзакцией: на свежем кластере (CI) второй `CREATE ROLE`
    ждёт первого до конца его миграций и падает с `unique_violation` — миграция
    ловит только `duplicate_object`. Здесь роль создаётся заранее короткой
    транзакцией, и миграция уходит в ветку «роль уже есть».
    """
    asyncio.run(
        _admin_execute(
            f"DO $$ BEGIN CREATE ROLE {APP_DB_ROLE} NOLOGIN; "
            "EXCEPTION WHEN duplicate_object OR unique_violation THEN NULL; END $$"
        )
    )


def _require_postgres() -> None:
    reason = _postgres_unavailable_reason()
    if reason is not None:
        if os.environ.get("CI"):
            pytest.fail(f"В CI Postgres обязан быть доступен (сервис в ci.yml): {reason}")
        pytest.skip(f"Postgres недоступен ({reason}) — поднимите локальную среду: make dev")
    _ensure_app_role()


# Воркер xdist в имени БД: брошенную базу упавшего прогона видно, чей она.
_WORKER = os.environ.get("PYTEST_XDIST_WORKER", "main")


@contextmanager
def _new_database(template: str | None = None) -> Iterator[str]:
    """Пустая БД или копия шаблона; удаляется на выходе."""
    database_name = f"hospitality_test_{_WORKER}_{uuid.uuid4().hex[:12]}"
    template_clause = f' TEMPLATE "{template}"' if template else ""
    asyncio.run(_admin_execute(f'CREATE DATABASE "{database_name}"{template_clause}'))
    try:
        yield database_name
    finally:
        asyncio.run(_admin_execute(f'DROP DATABASE "{database_name}" WITH (FORCE)'))


_HEAD_TEMPLATE = pytest.StashKey[str]()


def _drop_template(template_name: str) -> None:
    # Postgres к концу прогона мог уже остановиться — тогда шаблона и так нет.
    with contextlib.suppress(OSError, asyncpg.PostgresError, TimeoutError):
        asyncio.run(_admin_execute(f'DROP DATABASE IF EXISTS "{template_name}" WITH (FORCE)'))


def _head_template(config: pytest.Config) -> str:
    """Шаблон на `head`: миграции — один раз за прогон pytest, дальше копии (#526).

    Postgres копирует базу, только пока к ней никто не подключён: alembic своё
    соединение закрывает (NullPool в `alembic/env.py`), а `ALLOW_CONNECTIONS false`
    не пускает новые, в том числе autovacuum. Сломанная миграция падает здесь
    и не запоминается — каждый DB-тест красный, как без шаблона. Удаляет шаблон
    сам pytest в конце прогона (`atexit` поздно: asyncio уже не открывает соединений).
    """
    if _HEAD_TEMPLATE in config.stash:
        return config.stash[_HEAD_TEMPLATE]
    template_name = f"hospitality_test_template_{_WORKER}_{uuid.uuid4().hex[:12]}"
    asyncio.run(_admin_execute(f'CREATE DATABASE "{template_name}"'))
    config.add_cleanup(functools.partial(_drop_template, template_name))
    command.upgrade(alembic_config_for(template_name), "head")
    asyncio.run(_admin_execute(f'ALTER DATABASE "{template_name}" WITH ALLOW_CONNECTIONS false'))
    config.stash[_HEAD_TEMPLATE] = template_name
    return template_name


@contextmanager
def temporary_database(revision: str) -> Iterator[tuple[str, Config]]:
    """Чистая временная БД, поднятая до указанной ревизии alembic.

    Нужна тестам самих миграций: они наполняют «доисторическую» БД строками
    и смотрят, что с ними сделал следующий шаг (`tests/test_migration_*`).
    Обычному тесту — `migrated_database_name` ниже: копия шаблона на `head`.
    """
    _require_postgres()
    with _new_database() as database_name:
        alembic_config = alembic_config_for(database_name)
        command.upgrade(alembic_config, revision)
        yield database_name, alembic_config


@pytest.fixture
def migrated_database_name(request: pytest.FixtureRequest) -> Iterator[str]:
    """Чистая временная БД на `head` — копия шаблона за доли секунды вместо
    прогона всех миграций (#526). Применимость миграций на чистый Postgres
    проверяют сам шаблон и job `migrations` в CI."""
    _require_postgres()
    with _new_database(template=_head_template(request.config)) as database_name:
        yield database_name


@pytest.fixture
async def canonical_database(
    migrated_database_name: str, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[None]:
    """Направляет канонический путь (настройки → engine → session_scope) на временную БД.

    Кэш конфига тенанта (#168) — тоже часть пути: свежая база — новый реестр
    тенантов, и строка прошлого теста под тем же id отдала бы чужой конфиг."""
    monkeypatch.setenv("POSTGRES_DB", migrated_database_name)
    get_settings.cache_clear()
    get_engine.cache_clear()
    clear_tenant_config_cache()
    try:
        yield
    finally:
        await get_engine().dispose()
        get_settings.cache_clear()
        get_engine.cache_clear()
        clear_tenant_config_cache()


@pytest.fixture
def app_with_test_routes() -> FastAPI:
    app = create_app()

    @app.get("/echo-correlation-id")
    async def echo_correlation_id(request: Request) -> dict[str, str | None]:
        return {"correlation_id": get_correlation_id(request)}

    @app.get("/raise-app-error")
    async def raise_app_error() -> None:
        raise AppError(code="ERR-TEST-001", message="expected test error", status_code=418)

    @app.get("/raise-unhandled")
    async def raise_unhandled() -> None:
        raise RuntimeError("secret internals: database password is hunter2")

    @app.get("/validate/{item_id}")
    async def validate_item(item_id: int) -> dict[str, int]:
        return {"item_id": item_id}

    return app


@pytest.fixture
def client(app_with_test_routes: FastAPI) -> TestClient:
    # raise_server_exceptions=False: необработанное исключение должно вернуться
    # клиенту как канонический 500-ответ, а не упасть внутрь теста.
    return TestClient(app_with_test_routes, raise_server_exceptions=False)


# Ключ шифрования файлов только для тестов: 32 нулевых байта в base64.
TEST_FILE_ENCRYPTION_KEY = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="


@pytest.fixture
def fake_file_storage() -> Iterator[FakeFileStorageAdapter]:
    """Fake-адаптеры хранилища и антивируса в портах, тестовый ключ шифрования (spec 0047).

    Антивирус — здесь же (spec 0075): PDF и DOCX узел без него не примет, а
    тесты, принимающие файлы, берут только эту фикстуру. Прежние адаптеры
    процесса возвращаются после теста: `create_app()` других тестов кладёт свои,
    и состояние не должно перетекать между тестами.
    Окружение — своим `MonkeyPatch.context()`, а не общим `monkeypatch`: иначе
    порядок отката зависел бы от порядка фикстур, и общий откат вернул бы
    `POSTGRES_DB` уже после удаления временной БД `canonical_database`.
    """
    previous = file_storage_or_none()
    previous_scanner = virus_scanner_or_none()
    storage = FakeFileStorageAdapter()
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("FILE_ENCRYPTION_KEY", TEST_FILE_ENCRYPTION_KEY)
        get_settings.cache_clear()
        set_file_storage(storage)
        set_virus_scanner(FakeVirusScanAdapter())
        try:
            yield storage
        finally:
            if previous is not None:
                set_file_storage(previous)
            if previous_scanner is not None:
                set_virus_scanner(previous_scanner)
            get_settings.cache_clear()
    get_settings.cache_clear()


@pytest.fixture
def fake_virus_scanner(fake_file_storage: FakeFileStorageAdapter) -> FakeVirusScanAdapter:
    """Антивирус в порту — тот, что положил `fake_file_storage` (или `create_app()` после него)."""
    scanner = get_virus_scanner()
    assert isinstance(scanner, FakeVirusScanAdapter)
    return scanner


@pytest.fixture
def fake_payments() -> Iterator[FakePaymentAdapter]:
    """Онлайн-оплата включена, Fake-провайдер в порту (spec 0112); прежнее — после теста.

    Окружение — своим `MonkeyPatch.context()`, как у `fake_file_storage`.
    """
    previous = payments_or_none()
    payments = FakePaymentAdapter()
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ENABLE_ONLINE_PAYMENTS", "true")
        get_settings.cache_clear()
        set_payments(payments)
        try:
            yield payments
        finally:
            set_payments(previous)
            get_settings.cache_clear()
    get_settings.cache_clear()


@pytest.fixture
def fake_accounting() -> Iterator[FakeAccountingAdapter]:
    """Fake-адаптер бухгалтерии в порту (spec 0052); прежний адаптер — обратно после теста,
    как у `fake_file_storage`."""
    previous = accounting_or_none()
    accounting = FakeAccountingAdapter()
    set_accounting(accounting)
    try:
        yield accounting
    finally:
        if previous is not None:
            set_accounting(previous)


@pytest.fixture
def fake_pms() -> Iterator[FakePmsAdapter]:
    """Fake-адаптер PMS в порту (spec 0058, spec 0100 §2); прежний адаптер — обратно после теста."""
    previous = pms_or_none()
    pms = FakePmsAdapter()
    set_pms(pms)
    try:
        yield pms
    finally:
        if previous is not None:
            set_pms(previous)


@pytest.fixture
def fake_time_clock() -> Iterator[FakeTimeClockAdapter]:
    """Fake-источник отметок табеля в порту (spec 0096 §3), пачки по две отметки — так тесты
    видят несколько пачек за проход; прежний адаптер — обратно после теста."""
    previous = time_clock_or_none()
    time_clock = FakeTimeClockAdapter(batch_size=2)
    set_time_clock(time_clock)
    try:
        yield time_clock
    finally:
        if previous is not None:
            set_time_clock(previous)


@pytest.fixture
def fake_mailbox() -> Iterator[FakeMailboxAdapter]:
    """Fake-ящик отдела продаж в порту (spec 0100 §3), пачки по два письма — так тесты видят
    несколько пачек за проход; прежний адаптер — обратно после теста."""
    previous = mailbox_or_none()
    mailbox = FakeMailboxAdapter(batch_size=2)
    set_mailbox(mailbox)
    try:
        yield mailbox
    finally:
        if previous is not None:
            set_mailbox(previous)


@pytest.fixture
def fake_text_anonymizer() -> Iterator[FakeTextAnonymizerAdapter]:
    """Fake обезличивания текста в порту (spec 0100 §10); прежнее значение — обратно."""
    previous = text_anonymizer_or_none()
    adapter = FakeTextAnonymizerAdapter()
    set_text_anonymizer(adapter)
    try:
        yield adapter
    finally:
        set_text_anonymizer(previous)


@pytest.fixture
def market_report() -> Iterator[None]:
    """Отчёт о рынке (spec 0100 §8): включённый `ENABLE_SALES_MARKET_REPORT` и Fake-адаптер
    разбора в порту; после теста — прежний выключатель и адаптер."""
    previous = market_report_reader_or_none()
    set_market_report_reader(FakeMarketReportAdapter())
    patcher = pytest.MonkeyPatch()
    patcher.setenv("ENABLE_SALES_MARKET_REPORT", "true")
    get_settings.cache_clear()
    try:
        yield
    finally:
        patcher.undo()
        get_settings.cache_clear()
        if previous is not None:
            set_market_report_reader(previous)


@pytest.fixture
def service_requests_enabled() -> Iterator[None]:
    """Включённые заявки гостей (`ENABLE_SERVICE_REQUESTS`) на время одного теста.

    Умолчание инсталляции — «только консультации», и оркестратор исполняет лишь
    инструменты, выданные модели на ходе (sec#32): тест, где модель создаёт
    заявку, объявляет режим явно. Окружение — своим `MonkeyPatch.context()`,
    как у `fake_file_storage`.
    """
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ENABLE_SERVICE_REQUESTS", "true")
        get_settings.cache_clear()
        try:
            yield
        finally:
            get_settings.cache_clear()
    get_settings.cache_clear()
