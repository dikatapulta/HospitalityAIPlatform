"""Пул против ночной чистки /tmp macOS (#1313): keep_fresh и брошенные замки воркера и сторожа.

macOS в 00:00 удаляет из /tmp файл, у которого время доступа, изменения и смены статуса старше
трёх суток (`/usr/libexec/tmp_cleaner`), а чтение время доступа на APFS не обновляет. 06.12 так
пропал owner у замков воркера слияния и сторожа: оба вышли, а status писал «работает». Время
смены статуса назад не переставить — поэтому тест проверяет то, на чём держится защита: время
доступа файлов состояния свежее, mtime прежний (по нему пул считает возраст замков и очереди).
Окно — процесс `sleep`, как в tests/test_pool_script.py.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.test_pool_script import FAKE_GH, Window

FIVE_DAYS = 5 * 24 * 3600


@pytest.fixture
def pool_window(tmp_path: Path) -> Iterator[Window]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(FAKE_GH)
    (bin_dir / "gh").chmod(0o755)
    w = Window(
        {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "POOL_DIR": str(tmp_path / "pool"),
            "POOL_JOURNAL": str(tmp_path / "журнал-окон.local"),
            "POOL_OWNER_COMM": "sleep",
        }
    )
    yield w
    w.close()


def aged(path: Path, text: str, seconds_ago: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    then = time.time() - seconds_ago
    os.utime(path, (then, then))
    return path


def test_pool_state_gets_fresh_access_time_and_keeps_mtime(
    pool_window: Window, tmp_path: Path
) -> None:
    pool = tmp_path / "pool"
    state = [
        aged(pool / "merge-worker" / "owner", "1\n", FIVE_DAYS),
        aged(pool / "merge-worker" / "since", "2026-12-01 10:00\n", FIVE_DAYS),
        aged(pool / "workers" / ".cap", "3\n", FIVE_DAYS),
        aged(pool / "ask" / "1-1313-plan.md", "вопрос\n", FIVE_DAYS),
    ]
    logs = [
        aged(pool / "merge-worker.log", "запуск\n", FIVE_DAYS),
        aged(pool / "workers" / "1201-142349.log", "окно\n", FIVE_DAYS),
    ]
    mtimes = {p: p.stat().st_mtime for p in state}
    start = time.time()

    assert pool_window.run("status").returncode == 0

    for p in state:  # чистка 00:00 их не тронет: время доступа — сейчас
        assert p.stat().st_atime >= start - 1, p.name
        assert p.stat().st_mtime == mtimes[p], p.name
    for p in logs:  # логи — не состояние, их по-прежнему чистит система
        assert p.stat().st_atime < start - FIVE_DAYS + 60, p.name


def test_files_touched_within_the_hour_are_left_alone(pool_window: Window, tmp_path: Path) -> None:
    """Файл, который status не читает: на Linux (relatime) чтение само освежает время доступа,
    если оно не позже времени смены статуса, а os.utime ставит его «сейчас» — с читаемым файлом
    тест прошёл бы и без порога часа."""
    state = aged(tmp_path / "pool" / "x" / "state", "1\n", 10 * 60)
    before = state.stat().st_atime

    pool_window.run("status")

    assert state.stat().st_atime == before


@pytest.mark.parametrize(
    ("lock", "line"),
    [("merge-worker", "воркер слияния: нет — остановлен"), ("spawner", "сторож: нет — остановлен")],
)
def test_worker_or_spawner_lock_without_owner_is_shown_stopped(
    pool_window: Window, tmp_path: Path, lock: str, line: str
) -> None:
    """Как 06.12: owner пропал, since и pid остались — процесс уже вышел."""
    d = tmp_path / "pool" / lock
    aged(d / "since", "2026-12-01 10:00\n", FIVE_DAYS)
    (d / "pid").write_text(f"{pool_window.process.pid}\n")  # pid жив — всё равно не «работает»
    two_minutes_ago = time.time() - 120
    os.utime(d, (two_minutes_ago, two_minutes_ago))

    status = pool_window.run("status").stdout

    assert line in status
    assert "ops/pool.sh start" in status


def test_just_taken_worker_lock_without_owner_yet_is_not_broken(
    pool_window: Window, tmp_path: Path
) -> None:
    """mkdir уже сделан, owner ещё не переименован на место — минуту замок считается живым."""
    (tmp_path / "pool" / "merge-worker").mkdir(parents=True)

    assert "воркер слияния: работает" in pool_window.run("status").stdout
