"""Тесты «Mac не спит на зарядке, пока работает пул» — ops/pool-awake.sh (слово основателя 18.12).

За 16–18.12 пул простоял 28 часов из 60, потому что Mac спал. Сторож сна на зарядке запрещает
сон и с закрытой крышкой, на батарее ничего не меняет (слово основателя 29.12, #1905), а когда
пул остановлен, возвращает сон. `pmset`, `ioreg`, `caffeinate` и `sudo` здесь поддельные: тесты
настоящую настройку Mac не трогают. Ход сторожа сна — один за вызов (POOL_AWAKE_TICKS=1).
Пул и окна — tests/test_pool_spawn.py.
"""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.test_pool_spawn import POOL_SCRIPT, Pool, wait_for

FAKE_PMSET = """#!/usr/bin/env bash
echo "$*" >>"$FAKE/pmset.log"
case "$*" in
"-g batt")
    [ -f "$FAKE/batt-down" ] && exit 1
    source="AC Power"
    if [ -f "$FAKE/battery" ]; then source="Battery Power"; fi
    echo "Now drawing from '$source'"
    ;;
"-g")
    echo "System-wide power settings:"
    printf ' SleepDisabled\\t\\t%s\\n' "$(cat "$FAKE/disabled" 2>/dev/null || echo 0)"
    ;;
"-a disablesleep "*) echo "$3" >"$FAKE/disabled" ;;
esac
"""
FAKE_IOREG = """#!/usr/bin/env bash
if [ -f "$FAKE/lid-closed" ]; then state=Yes; else state=No; fi
echo "    | \\"AppleClamshellState\\" = $state"
"""
FAKE_CAFFEINATE = """#!/usr/bin/env bash
echo "$*" >"$FAKE/caffeinate.args"
"""
FAKE_SUDO = """#!/usr/bin/env bash
echo "$*" >>"$FAKE/sudo.log"
exit 1
"""


class Mac:
    def __init__(self, tmp: Path) -> None:
        self.pool = Pool(tmp)
        self.fake = self.pool.fake
        bin_dir = tmp / "bin"
        fakes = {
            "pmset": FAKE_PMSET,
            "ioreg": FAKE_IOREG,
            "caffeinate": FAKE_CAFFEINATE,
            "sudo": FAKE_SUDO,
        }
        for name, text in fakes.items():
            (bin_dir / name).write_text(text)
            (bin_dir / name).chmod(0o755)
        self.pool.env.update(
            POOL_AWAKE="1",
            POOL_PMSET_BIN=str(bin_dir / "pmset"),
            POOL_AWAKE_SUDO="",
            POOL_AWAKE_TICKS="1",
            POOL_AWAKE_INTERVAL_SEC="0",
        )
        for window in self.pool.windows:
            window.env.update(self.pool.env)
        assert self.pool.dispatcher.run("pause").returncode == 0  # окна здесь не нужны

    def watch(self, **extra: str) -> None:
        """Один ход сторожа сна — тем же вызовом, каким его поднимает сторож окон."""
        result = self.pool.dispatcher.run("_awake", **extra)
        assert result.returncode == 0, result.stderr

    def calls(self) -> list[str]:
        log = self.fake / "pmset.log"
        return log.read_text().splitlines() if log.exists() else []

    def changes(self) -> list[str]:
        return [c for c in self.calls() if c.startswith("-a ") or c == "sleepnow"]


@pytest.fixture
def mac(tmp_path: Path) -> Iterator[Mac]:
    m = Mac(tmp_path)
    yield m
    m.pool.cleanup()


def test_on_charger_pool_keeps_mac_awake_with_lid_closed(mac: Mac) -> None:
    mac.watch()

    assert mac.changes() == ["-a disablesleep 1"]
    wait_for((mac.fake / "caffeinate.args").exists)
    args = (mac.fake / "caffeinate.args").read_text().split()
    assert args[:2] == ["-s", "-w"] and args[2].isdigit(), "от простоя — пока жив сторож сна"

    mac.watch()
    assert mac.changes() == ["-a disablesleep 1"], "сон уже запрещён — настройку не трогать"
    assert "сон Mac: на зарядке — пул не засыпает" in mac.pool.dispatcher.run("status").stdout


def test_spawner_starts_the_sleep_watch(mac: Mac) -> None:
    mac.pool.tick()

    wait_for(lambda: mac.changes() == ["-a disablesleep 1"])


@pytest.mark.parametrize("lid_closed", [True, False])
@pytest.mark.parametrize(
    ("disabled", "status"),
    [
        (
            "1",
            "сон Mac: на батарее, не засыпает и с закрытой крышкой; "
            "вернуть сон: sudo pmset -a disablesleep 0\n",
        ),
        ("0", "сон Mac: на батарее, засыпает как обычно\n"),
    ],
)
def test_on_battery_the_watch_changes_nothing(
    mac: Mac, lid_closed: bool, disabled: str, status: str
) -> None:
    """Запрет сна основатель ставит и снимает сам — сторож его решение не отменяет (#1905)."""
    (mac.fake / "disabled").write_text(disabled)
    (mac.fake / "battery").touch()
    if lid_closed:
        (mac.fake / "lid-closed").touch()

    mac.watch()

    assert "-g batt" in mac.calls(), "сторож сна посмотрел питание"
    assert mac.changes() == []
    assert status in mac.pool.dispatcher.run("status").stdout
    # Правила sudo у пула нет — на батарее строка всё равно говорит, что есть на деле.
    assert status in mac.pool.dispatcher.run("status", POOL_AWAKE_SUDO="sudo -n").stdout
    assert mac.changes() == []


@pytest.mark.parametrize("lid_closed", [True, False])
def test_unplugged_mac_keeps_the_sleep_ban(mac: Mac, lid_closed: bool) -> None:
    mac.watch()
    (mac.fake / "battery").touch()
    if lid_closed:
        (mac.fake / "lid-closed").touch()

    mac.watch()

    assert mac.changes() == ["-a disablesleep 1"], "был на зарядке, сняли — запрет остаётся"


def test_unknown_power_source_changes_nothing(mac: Mac) -> None:
    """Сбой `pmset` — не повод усыплять Mac под работающим пулом."""
    mac.watch()
    (mac.fake / "lid-closed").touch()
    (mac.fake / "batt-down").touch()  # питание не определилось; настройка сна читается

    mac.watch()

    assert mac.changes() == ["-a disablesleep 1"]


def test_stopped_pool_returns_sleep(mac: Mac) -> None:
    mac.watch()
    other = mac.pool.window()

    assert other.run("status").returncode == 0
    assert mac.changes() == ["-a disablesleep 1"], "диспетчер жив — пул работает, сон не возвращать"

    (mac.fake / "lid-closed").touch()  # крышка закрыта, зарядка и внешний монитор
    mac.pool.dispatcher.close()  # окно-диспетчер закрыто: пул остановлен
    assert other.run("status").returncode == 0
    assert mac.changes() == ["-a disablesleep 1", "-a disablesleep 0"], (
        "на зарядке сон возвращается, но Mac не усыпляется под руками"
    )


def test_sleep_watch_leaves_with_the_dispatcher(mac: Mac) -> None:
    """Диспетчер закрыт, пока сторож сна идёт: он сам возвращает сон и выходит."""
    env = {**mac.pool.dispatcher.env, "POOL_AWAKE_TICKS": "", "POOL_AWAKE_INTERVAL_SEC": "0.2"}
    watch = subprocess.Popen(["bash", str(POOL_SCRIPT), "_awake"], env=env)
    try:
        wait_for(lambda: mac.changes() == ["-a disablesleep 1"])
        assert (mac.pool.dir / "awake.pid").exists()

        mac.pool.dispatcher.close()

        assert watch.wait(timeout=30) == 0
    finally:
        watch.kill()
    assert mac.changes() == ["-a disablesleep 1", "-a disablesleep 0"]
    assert not (mac.pool.dir / "awake.pid").exists()


def test_other_pool_dir_never_touches_the_mac(mac: Mac) -> None:
    """Проба или тест с чужой POOL_DIR настройку настоящего Mac не трогает."""
    assert mac.pool.dispatcher.run("spawner", POOL_AWAKE="").returncode == 0
    mac.watch(POOL_AWAKE="")

    assert mac.calls() == []
    assert not (mac.fake / "caffeinate.args").exists()


def test_without_founders_sudo_rule_only_idle_sleep_is_held(mac: Mac) -> None:
    mac.watch(POOL_AWAKE_SUDO="sudo -n")

    assert mac.changes() == [], "правила sudo нет — настройка сна не меняется, сторож сна не падает"
    wait_for((mac.fake / "caffeinate.args").exists)
    status = mac.pool.dispatcher.run("status", POOL_AWAKE_SUDO="sudo -n").stdout
    assert "закрытая крышка усыпляет — один раз: bash ops/pool-founder-setup.sh" in status
