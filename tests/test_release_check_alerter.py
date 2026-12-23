"""Часть `--alerter` проверки сервера после обновления (#1754) и отметка круга алертера."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from hospitality.shared.config import Settings, get_settings
from hospitality.tools import alerter
from hospitality.tools.alerter_heartbeat import mark_cycle
from hospitality.tools.alerter_offsite import OFFSITE_STAMP_NAME
from hospitality.tools.release_check import main
from hospitality.tools.release_check_alerter import (
    ALERTS,
    BACKUP,
    CYCLE,
    HEARTBEAT,
    OFFSITE,
    TARGET,
    backup_line,
    cycle_line,
    heartbeat_line,
    offsite_line,
    run_alerter_checks,
)
from hospitality.tools.release_check_table import Status

NOW = 1_800_000_000.0
TOKEN = "123:alert-token"  # noqa: S105 — тестовое значение


def _age(path: Path, hours: float) -> Path:
    path.touch()
    os.utime(path, (NOW - hours * 3600, NOW - hours * 3600))
    return path


def _transport(chat_status: int = 200, ready_status: int = 200) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getChat"):
            return httpx.Response(chat_status, json={"ok": chat_status == 200})
        if request.url.path == "/health/ready":
            return httpx.Response(ready_status)
        return httpx.Response(200, text="# metrics")

    return httpx.MockTransport(handler)


def _settings(tmp_path: Path, **fields: object) -> Settings:
    values: dict[str, object] = {
        "telegram_alert_bot_token": TOKEN,
        "telegram_alert_chat_id": "-100",
        "alert_cycle_marker_path": str(tmp_path / "cycle"),
        "alert_backup_dir": str(tmp_path),
        "alert_heartbeat_url": "https://hc-ping.test/check",
        **fields,
    }
    return Settings.model_validate(values)


async def test_healthy_alerter_container(tmp_path: Path) -> None:
    _age(tmp_path / "cycle", 0.01)
    _age(tmp_path / "hospitality-20261224.dump.age", 3)
    lines = await run_alerter_checks(_settings(tmp_path), now=NOW, transport=_transport())
    assert {line.name: line.status for line in lines} == {
        ALERTS: Status.OK,
        CYCLE: Status.OK,
        HEARTBEAT: Status.OK,
        TARGET: Status.OK,
        BACKUP: Status.OK,
        OFFSITE: Status.OFF,
    }
    assert all(TOKEN not in line.detail for line in lines)


async def test_alerts_and_target_failures(tmp_path: Path) -> None:
    transport = _transport(chat_status=400, ready_status=503)
    lines = await run_alerter_checks(_settings(tmp_path), now=NOW, transport=transport)
    statuses = {line.name: line.status for line in lines}
    assert statuses[ALERTS] is Status.FAIL
    assert statuses[TARGET] is Status.FAIL
    half = _settings(tmp_path, telegram_alert_chat_id="")
    lines = await run_alerter_checks(half, now=NOW, transport=_transport())
    assert {line.name: line.status for line in lines}[ALERTS] is Status.FAIL


@pytest.mark.parametrize(
    ("age_hours", "status"), [(None, Status.FAIL), (0.01, Status.OK), (1.0, Status.FAIL)]
)
def test_cycle_line(tmp_path: Path, age_hours: float | None, status: Status) -> None:
    if age_hours is not None:
        _age(tmp_path / "cycle", age_hours)
    assert cycle_line(_settings(tmp_path), NOW).status is status


def test_cycle_line_without_marker_path(tmp_path: Path) -> None:
    line = cycle_line(_settings(tmp_path, alert_cycle_marker_path=""), NOW)
    assert line.status is Status.FAIL
    assert "ALERT_CYCLE_MARKER_PATH" in line.detail


@pytest.mark.parametrize(
    ("age_hours", "status"), [(None, Status.FAIL), (3.0, Status.OK), (40.0, Status.FAIL)]
)
def test_backup_line(tmp_path: Path, age_hours: float | None, status: Status) -> None:
    if age_hours is not None:
        _age(tmp_path / "hospitality-20261224.dump.age", age_hours)
    _age(tmp_path / "pre-migrate-20261224.dump.age", 0.1)  # снимок деплоя бэкапом не считается
    assert backup_line(_settings(tmp_path), NOW).status is status
    assert backup_line(_settings(tmp_path, alert_backup_dir=""), NOW).status is Status.OFF


@pytest.mark.parametrize(
    ("age_hours", "status"), [(None, Status.FAIL), (5.0, Status.OK), (60.0, Status.FAIL)]
)
def test_offsite_line(tmp_path: Path, age_hours: float | None, status: Status) -> None:
    if age_hours is not None:
        _age(tmp_path / OFFSITE_STAMP_NAME, age_hours)
    settings = _settings(tmp_path, alert_offsite_backup_max_age_hours=48.0)
    assert offsite_line(settings, NOW).status is status


def test_switched_off_alerts_and_heartbeat(tmp_path: Path) -> None:
    silent = _settings(tmp_path, telegram_alert_bot_token="", telegram_alert_chat_id="")
    assert cycle_line(silent, NOW).status is Status.OFF
    assert heartbeat_line(_settings(tmp_path, alert_heartbeat_url="")).status is Status.OFF


def test_alerter_loop_marks_each_cycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = tmp_path / "cycle"
    monkeypatch.setenv("TELEGRAM_ALERT_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_ALERT_CHAT_ID", "-100")
    monkeypatch.setenv("ALERT_CYCLE_MARKER_PATH", str(marker))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="")

    get_settings.cache_clear()
    try:
        alerter.run_alerter(iterations=1, transport=httpx.MockTransport(handler))
    finally:
        get_settings.cache_clear()
    assert marker.is_file()
    assert time.time() - marker.stat().st_mtime < 60


def test_mark_cycle_never_raises(tmp_path: Path) -> None:
    mark_cycle("")
    mark_cycle(str(tmp_path / "missing-dir" / "cycle"))


def test_alerter_part_stays_light() -> None:
    """Часть --alerter идёт в контейнере с пределом 256 МБ: приложение она не импортирует."""
    code = (
        "import sys; import hospitality.tools.release_check_alerter; "
        "import hospitality.tools.release_check; "
        "heavy = [m for m in ('hospitality.app', 'hospitality.ai.gateway.api', "
        "'hospitality.modules.mentor.api', 'hospitality.platform.files') if m in sys.modules]; "
        "print(heavy)"
    )
    result = subprocess.run(  # noqa: S603 — свой интерпретатор и свой код
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "[]"


def test_cli_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ALERT_BACKUP_DIR", str(tmp_path))
    # Порт discard: соединение отвергается сразу, сети тест не ждёт.
    monkeypatch.setenv("ALERT_TARGET_BASE_URL", "http://127.0.0.1:9")
    get_settings.cache_clear()
    try:
        code = main(["--alerter"])
    finally:
        get_settings.cache_clear()
    output = capsys.readouterr().out
    assert code == 1  # приложение не отвечает, бэкапа нет
    assert "Проверка сервера после обновления — часть алертера" in output
    assert "Итог: ✗" in output
