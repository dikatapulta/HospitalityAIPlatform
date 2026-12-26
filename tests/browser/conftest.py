"""Фикстуры тестов в браузере (#1751): один Chrome на прогон, своя заглушка на тест.

Тесты помечены `browser` и в `make check` не входят (фильтр в `addopts`): их гоняет
отдельная job `browser` CI на PR, что трогает страницы. Локально — `make test-browser`.
Chrome не найден: локально тест пропускается, в CI (`BROWSER_TESTS_REQUIRED=1`) — красный.
Сквозным путям (`live`) нужен ещё Postgres — его правило то же, что у DB-тестов.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

from hospitality.platform.config_cache import clear_tenant_config_cache
from hospitality.shared.config import get_settings
from hospitality.shared.db import get_engine
from tests.browser.chrome import Chrome, Tab, find_chrome
from tests.browser.live import FILE_KEY, Live, live_app
from tests.browser.stub import Stub
from tests.conftest import _head_template, _new_database, _require_postgres


@pytest.fixture(scope="session")
def chrome() -> Iterator[Chrome]:
    path = find_chrome()
    if path is None:
        if os.environ.get("BROWSER_TESTS_REQUIRED") == "1":
            pytest.fail("Chrome не найден: задайте CHROME_PATH")
        pytest.skip("Chrome не найден — тесты в браузере пропущены")
    browser = Chrome(path)
    yield browser
    browser.close()


@pytest.fixture
def tab(chrome: Chrome) -> Iterator[Tab]:
    page = chrome.tab()
    yield page
    page.close()


@pytest.fixture
def stub() -> Iterator[Stub]:
    server = Stub()
    yield server
    server.close()


@pytest.fixture(scope="session")
def live(request: pytest.FixtureRequest, chrome: Chrome) -> Iterator[Live]:
    """Одно приложение на прогон: сид и запуск — десяток секунд, пути делят отель.

    Каждый путь берёт своего гостя (`Live.guests`), поэтому заказы и заявки не смешиваются.
    Процесс теста читает ту же базу (`Live.check`) — настройки направлены на неё до конца.
    """
    _require_postgres()
    with (
        _new_database(template=_head_template(request.config)) as database,
        pytest.MonkeyPatch.context() as patch,
    ):
        patch.setenv("POSTGRES_DB", database)
        patch.setenv("FILE_ENCRYPTION_KEY", FILE_KEY)  # поля запроса документов — шифром
        get_settings.cache_clear()
        get_engine.cache_clear()
        clear_tenant_config_cache()
        try:
            with live_app(database) as app:
                yield app
        finally:
            get_settings.cache_clear()
            get_engine.cache_clear()
            clear_tenant_config_cache()
