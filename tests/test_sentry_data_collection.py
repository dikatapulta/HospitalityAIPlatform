"""#1216: SDK 3.x не собирает того, чего не собирал 2.x.

Умолчание `data_collection` — собирать почти всё, а интеграция логов в 3.x
сама не включается. Маркеры — латиницей и случайные (см. шапку
`tests/test_sentry_request_scrub.py`).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator, Mapping
from typing import Any

import pytest
import sentry_sdk
from sentry_sdk import data_collection as sentry_data_collection
from sqlalchemy import create_engine, text

from hospitality.shared.config import Settings
from hospitality.shared.logging import configure_logging, get_logger
from hospitality.shared.sentry import DATA_COLLECTION, init_sentry
from tests.test_sentry import CapturingTransport


@pytest.fixture
def sentry_transport() -> Iterator[CapturingTransport]:
    transport = CapturingTransport()
    init_sentry(
        Settings(sentry_dsn="https://public@sentry.invalid/1", sentry_environment="test"),
        transport=transport,
    )
    yield transport
    sentry_sdk.get_client().flush()
    sentry_sdk.get_global_scope().set_client(None)


def _field_paths(options: Mapping[str, Any], prefix: str = "") -> set[str]:
    """Пути всех полей настройки, вложенных тоже: `http_headers.request.mode`."""
    paths: set[str] = set()
    for key, value in options.items():
        path = f"{prefix}{key}"
        paths.add(path)
        if isinstance(value, Mapping):
            paths |= _field_paths(value, f"{path}.")
    return paths


def _field_mismatch() -> set[str]:
    """Поля, названные только у SDK или только в `DATA_COLLECTION`."""
    resolved = sentry_sdk.get_client().options["data_collection"]
    return _field_paths(resolved) ^ _field_paths(DATA_COLLECTION)


def test_every_data_collection_category_is_named(sentry_transport: CapturingTransport) -> None:
    """Категория, которой нет в `DATA_COLLECTION`, собирается по умолчанию SDK.
    Новую категорию приносит обновление SDK — тест краснеет на его PR, и
    решение «собирать или нет» принимается глазами, а не умолчанием. Поле
    внутри категории — так же: SDK дополняет недостающее своим умолчанием."""
    del sentry_transport

    assert _field_mismatch() == set()


def test_new_field_inside_a_category_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ревью PR #1248: минорная 3.x добавит под-поле (`http_headers.response`) с
    умолчанием «собирать» — сверка только верхних ключей его не видела."""
    original = sentry_data_collection._http_headers_from_value

    def with_response_headers(value: dict[str, Any]) -> dict[str, Any]:
        return {**original(value), "response": {"mode": "denylist"}}

    monkeypatch.setattr(sentry_data_collection, "_http_headers_from_value", with_response_headers)
    init_sentry(
        Settings(sentry_dsn="https://public@sentry.invalid/1", sentry_environment="test"),
        transport=CapturingTransport(),
    )
    try:
        assert _field_mismatch() == {"http_headers.response", "http_headers.response.mode"}
    finally:
        sentry_sdk.get_global_scope().set_client(None)


def test_sql_parameters_reach_sentry_nowhere(sentry_transport: CapturingTransport) -> None:
    """Интеграция SQLAlchemy включается сама и пишет крошку `query` на каждый
    запрос; при умолчании `database_query_data` в ней и параметры — текст гостя."""
    configure_logging()
    guest_text = f"room 305 guest wish {uuid.uuid4().hex}"
    engine = create_engine("sqlite://")
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT :guest_text"), {"guest_text": guest_text})
    finally:
        engine.dispose()
    get_logger(module="tests.test_sentry_data_collection").error("sql_probe_failed")
    sentry_sdk.get_client().flush()

    dumps = [json.dumps(event, default=str) for event in sentry_transport.events]
    assert dumps, "ERROR-лог обязан породить событие"
    events: list[dict[str, Any]] = [json.loads(dump) for dump in dumps]
    crumbs = [crumb for event in events for crumb in event.get("breadcrumbs", {}).get("values", [])]
    assert any(crumb.get("category") == "query" for crumb in crumbs), "проба: крошка SQL"
    for dump in dumps:
        assert guest_text not in dump, "параметр SQL утёк в Sentry"


def test_logs_themselves_are_not_sent(sentry_transport: CapturingTransport) -> None:
    """Логи живут в stdout (§10.1): в Sentry — только события от ERROR. Сам
    INFO-лог несёт поля structlog и в Sentry не уходит ни событием, ни логом."""
    configure_logging()
    logger = get_logger(module="tests.test_sentry_data_collection")
    logger.info("guest_message_received", text_length=12)
    logger.error("delivery_failed")
    sentry_sdk.get_client().flush()

    assert "event" in sentry_transport.item_types, "проба: ERROR-лог обязан дать событие"
    assert "log" not in sentry_transport.item_types, "лог ушёл в Sentry"
