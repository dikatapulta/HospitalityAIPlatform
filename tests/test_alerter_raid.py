"""Зеркало дисков сервера неполное — линия алертера (issue #1473, ERR-OPS-026).

Разбор — на образцах ``/proc/mdstat`` в форме, которую печатает ядро (раскладка сервера
отеля: ``md0`` — ``/boot``, ``md1`` — остальное; hotel-server.md, шаг 2.0.4); машина
состояний — на снимках через помощники ``tests/test_alerter.py``; проводка через
``run_alerter`` — последним тестом.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from hospitality.shared.config import get_settings
from hospitality.tools.alerter import run_alerter
from hospitality.tools.alerter_raid import (
    ERR_RAID_DEGRADED,
    MdArray,
    RaidProbe,
    parse_mdstat,
    probe_raid,
)
from tests.test_alerter import FakeStagingStack, make_monitor, ready_probe

_HEALTHY = """\
Personalities : [raid1] [linear] [multipath] [raid0] [raid6] [raid5] [raid4] [raid10]
md1 : active raid1 nvme1n1p3[1] nvme0n1p3[0]
      486856704 blocks super 1.2 [2/2] [UU]
      bitmap: 1/4 pages [4KB], 65536KB chunk

md0 : active raid1 nvme1n1p2[1] nvme0n1p2[0]
      2094080 blocks super 1.2 [2/2] [UU]

unused devices: <none>
"""

# Второй диск выпал: md пометил его разделы (F), в строю один.
_FAILED = """\
Personalities : [raid1] [linear] [multipath] [raid0] [raid6] [raid5] [raid4] [raid10]
md1 : active raid1 nvme1n1p3[1](F) nvme0n1p3[0]
      486856704 blocks super 1.2 [2/1] [U_]
      bitmap: 2/4 pages [8KB], 65536KB chunk

md0 : active raid1 nvme1n1p2[1](F) nvme0n1p2[0]
      2094080 blocks super 1.2 [2/1] [U_]

unused devices: <none>
"""

# Новый диск поставлен: md0 уже восстановлен, md1 восстанавливается.
_RECOVERING = """\
Personalities : [raid1] [linear] [multipath] [raid0] [raid6] [raid5] [raid4] [raid10]
md1 : active raid1 sdb3[2] sda3[0]
      77920256 blocks super 1.2 [2/1] [U_]
      [=======>.............]  recovery = 37.4% (29180288/77920256) finish=4.1min speed=196152K/sec
      bitmap: 1/1 pages [4KB], 65536KB chunk

md0 : active raid1 sdb2[2] sda2[0]
      2094080 blocks super 1.2 [2/2] [UU]

unused devices: <none>
"""

# Плановая проверка checkarray и resync после сбоя питания — на полном массиве.
_CHECKING = """\
Personalities : [raid1]
md1 : active raid1 sdb3[1] sda3[0]
      77920256 blocks super 1.2 [2/2] [UU]
      [==>..................]  check = 12.6% (9818112/77920256) finish=5.5min speed=204544K/sec

md0 : active raid1 sdb2[1] sda2[0]
      2094080 blocks super 1.2 [2/2] [UU]
      \tresync=DELAYED

unused devices: <none>
"""

# Ядро с md, но без массивов (staging, CI-раннер) и чужой массив без зеркала.
_EMPTY = "Personalities : \nunused devices: <none>\n"
_NO_MIRROR = """\
Personalities : [raid0]
md127 : inactive sdc1[0](S)
      976630464 blocks super 1.2

md2 : active raid0 sde1[1] sdd1[0]
      1953260544 blocks super 1.2 512k chunks

unused devices: <none>
"""


def _probe(text: str) -> RaidProbe:
    return RaidProbe(arrays=parse_mdstat(text))


def test_parse_reads_members_and_recovery() -> None:
    assert parse_mdstat(_HEALTHY) == (
        MdArray(name="md1", expected=2, working=2, status="UU"),
        MdArray(name="md0", expected=2, working=2, status="UU"),
    )
    assert parse_mdstat(_RECOVERING)[0] == MdArray(
        name="md1", expected=2, working=1, status="U_", recovery_percent=37.4
    )


def test_check_and_resync_on_full_array_are_not_degraded() -> None:
    """checkarray раз в месяц и resync после сбоя питания идут на [UU] — это не алерт."""
    assert _probe(_CHECKING).degraded == ()
    assert _probe(_HEALTHY).degraded == ()


def test_arrays_without_member_map_are_skipped() -> None:
    assert parse_mdstat(_EMPTY) == ()
    assert parse_mdstat(_NO_MIRROR) == ()


def test_failed_disk_alerts_once_and_recovers() -> None:
    """Вход — одно сообщение на оба массива, а не лента; восстановление — ещё не ✅."""
    monitor = make_monitor()

    def step(text: str) -> list[str]:
        return monitor.evaluate(ready_probe(ok=True, raid=_probe(text)), now=0.0)

    assert step(_HEALTHY) == []
    failed = step(_FAILED)
    assert step(_FAILED) == []
    assert step(_RECOVERING) == []  # md1 ещё на одном диске — алерт открыт
    recovered = step(_HEALTHY)

    assert len(failed) == 1 and ERR_RAID_DEGRADED in failed[0] and "🔴" in failed[0]
    assert "md1 — дисков работает 1 из 2 [U_]; md0 — дисков работает 1 из 2 [U_]" in failed[0]
    assert "гостевой чат встанет" in failed[0]
    assert len(recovered) == 1 and ERR_RAID_DEGRADED in recovered[0] and "✅" in recovered[0]
    assert "md1, md0 — все диски на месте" in recovered[0]


def test_recovery_in_progress_is_named_in_the_alert() -> None:
    """Алертер поднялся посреди восстановления — алерт с процентом, а не тишина."""
    messages = make_monitor().evaluate(ready_probe(ok=True, raid=_probe(_RECOVERING)), now=0.0)

    assert len(messages) == 1
    assert "md1 — дисков работает 1 из 2 [U_], идёт восстановление 37%" in messages[0]
    assert "md0 —" not in messages[0]  # полный массив в тексте не назван


def test_unknown_keeps_state_and_stays_silent() -> None:
    """None — файла нет или массивов в нём нет: молчание и прежнее состояние."""
    monitor = make_monitor()

    def step(raid: RaidProbe | None) -> list[str]:
        return monitor.evaluate(ready_probe(ok=True, raid=raid), now=0.0)

    assert step(None) == []
    assert len(step(_probe(_FAILED))) == 1
    assert step(None) == []
    assert step(_probe(_FAILED)) == []  # «не знаю» не сбросило алерт


def test_probe_reads_file_and_tells_unknown(tmp_path: Path) -> None:
    mdstat = tmp_path / "mdstat"
    mdstat.write_text(_FAILED, encoding="utf-8")

    probe = probe_raid(str(mdstat))

    assert probe is not None and [array.name for array in probe.degraded] == ["md1", "md0"]
    assert probe_raid("") is None
    assert probe_raid(str(tmp_path / "нет-такого")) is None
    mdstat.write_text(_EMPTY, encoding="utf-8")
    assert probe_raid(str(mdstat)) is None


@pytest.fixture
def alerter_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("TELEGRAM_ALERT_BOT_TOKEN", "alert-token")
    monkeypatch.setenv("TELEGRAM_ALERT_CHAT_ID", "-100777")
    monkeypatch.setenv("ALERT_POLL_INTERVAL_SECONDS", "1e-6")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_run_alerter_reports_failed_disk_from_mdstat(
    alerter_settings: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Тракт «файл → машина → отправка»: единственное место, где покраснеет снятая
    проводка ``probe_raid`` или настройки пути в ``run_alerter``."""
    mdstat = tmp_path / "mdstat"
    mdstat.write_text(_FAILED, encoding="utf-8")
    monkeypatch.setenv("ALERT_RAID_MDSTAT_PATH", str(mdstat))
    get_settings.cache_clear()
    stack = FakeStagingStack(ready_statuses=[200])

    run_alerter(iterations=1, transport=httpx.MockTransport(stack.handler))

    texts = [message["text"] for message in stack.sent_messages]
    assert len(texts) == 1, texts
    assert ERR_RAID_DEGRADED in texts[0] and "[U_]" in texts[0]
