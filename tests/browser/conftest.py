"""Фикстуры тестов в браузере (#1751): один Chrome на прогон, своя заглушка на тест.

Тесты помечены `browser` и в `make check` не входят (фильтр в `addopts`): их гоняет
отдельная job `browser` CI на PR, что трогает страницы. Локально — `make test-browser`.
Chrome не найден: локально тест пропускается, в CI (`BROWSER_TESTS_REQUIRED=1`) — красный.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

from tests.browser.chrome import Chrome, Tab, find_chrome
from tests.browser.stub import Stub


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
