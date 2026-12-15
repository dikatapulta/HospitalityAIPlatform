"""Проверка Postgres перед DB-тестом (#1490, tests/conftest.py).

В CI одна неудачная попытка подключения не должна красить `check`, а провал после
всех попыток называет причину сам. Локально попытка одна — без Postgres DB-тесты
пропускаются сразу.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import pytest

from tests import conftest


def _admin_execute_failing(times: int, calls: list[str]) -> Callable[[str], Awaitable[None]]:
    async def fake(sql: str) -> None:
        calls.append(sql)
        if len(calls) <= times:
            raise TimeoutError("connect timed out")

    return fake


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(conftest, "_PROBE_PAUSE_SECONDS", 0)


def test_ci_retries_after_a_failed_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setenv("CI", "true")
    monkeypatch.setattr(conftest, "_admin_execute", _admin_execute_failing(2, calls))

    assert conftest._postgres_unavailable_reason() is None
    assert len(calls) == 3


def test_ci_reason_names_the_last_error(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setenv("CI", "true")
    monkeypatch.setattr(conftest, "_admin_execute", _admin_execute_failing(99, calls))

    reason = conftest._postgres_unavailable_reason()

    assert reason == f"TimeoutError: connect timed out (попыток: {conftest._CI_PROBE_ATTEMPTS})"
    assert len(calls) == conftest._CI_PROBE_ATTEMPTS


def test_ci_failure_message_carries_the_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI", "true")
    monkeypatch.setattr(conftest, "_admin_execute", _admin_execute_failing(99, []))

    with pytest.raises(pytest.fail.Exception, match="TimeoutError: connect timed out"):
        conftest._require_postgres()


def test_local_run_tries_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(conftest, "_admin_execute", _admin_execute_failing(1, calls))

    assert conftest._postgres_unavailable_reason() == "TimeoutError: connect timed out (попыток: 1)"
    assert len(calls) == 1
