"""Тесты кошелька платных прогонов — ops/paid-run.sh (слово основателя 18.12.2026).

Мелкий платный прогон модели идёт без «да» основателя на каждый раз, пока укладывается
в потолок прогона и в кошелёк недели; сверх — отказ кодом 3, и прогон ждёт «да», как раньше.
Книга прогонов — файл в tmp (PAID_LEDGER); команда прогона — `echo` и `false`.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "ops" / "paid-run.sh"


def run(ledger: Path, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        env={**os.environ, "PAID_LEDGER": str(ledger), **env},
        capture_output=True,
        text=True,
        check=False,
    )


def test_small_run_goes_without_asking_and_is_written_down(tmp_path: Path) -> None:
    ledger = tmp_path / "book"

    done = run(ledger, "0.35", "smoke staging перед обновлением", "--", "echo", "прогон", "идёт")

    assert done.returncode == 0, done.stderr
    assert done.stdout == "прогон идёт\n"
    [line] = ledger.read_text(encoding="utf-8").splitlines()
    week, when, ceiling, what, command = line.split("\t")
    assert week.startswith("20") and "-W" in week and len(when) == len("2026-12-18 13:20")
    assert (ceiling, what, command) == (
        "0.35",
        "smoke staging перед обновлением",
        "echo прогон идёт",
    )
    assert "занято $0.35 из $10" in done.stderr
    assert "занято $0.35 из $10" in run(ledger, "status").stdout


def test_run_above_per_run_cap_waits_for_founder(tmp_path: Path) -> None:
    ledger = tmp_path / "book"

    refused = run(ledger, "1.01", "bake-off на пять повторов", "--", "echo", "не должен идти")

    assert refused.returncode == 3
    assert refused.stdout == ""
    assert "только по явному «да» основателя" in refused.stderr
    assert not ledger.exists(), "отказанный прогон в книгу не пишется"


def test_week_wallet_stops_the_eleventh_dollar(tmp_path: Path) -> None:
    ledger = tmp_path / "book"
    for _ in range(10):
        assert run(ledger, "1", "проверка", "--", "true").returncode == 0

    refused = run(ledger, "0.01", "ещё одна", "--", "echo", "не должен идти")

    assert refused.returncode == 3
    assert "занято $10.00 из $10" in refused.stderr and refused.stdout == ""
    assert len(ledger.read_text(encoding="utf-8").splitlines()) == 10


def test_other_weeks_do_not_count(tmp_path: Path) -> None:
    ledger = tmp_path / "book"
    ledger.write_text("1999-W01\t1999-01-04 10:00\t9.99\tстарое\ttrue\n", encoding="utf-8")

    assert run(ledger, "1", "новая неделя", "--", "true").returncode == 0


def test_failed_run_still_counts_and_keeps_its_exit_code(tmp_path: Path) -> None:
    ledger = tmp_path / "book"

    failed = run(ledger, "0.50", "упадёт", "--", "false")

    assert failed.returncode == 1
    assert "занято $0.50" in run(ledger, "status").stdout, "упавший прогон тоже мог потратить"


@pytest.mark.parametrize(
    "args",
    [
        ("0", "ноль", "--", "true"),
        ("-1", "минус", "--", "true"),
        ("abc", "не число", "--", "true"),
        ("0.5", "", "--", "true"),
        ("0.5", "нет разделителя", "true"),
        ("0.5",),
    ],
)
def test_bad_call_is_an_error_not_a_run(tmp_path: Path, args: tuple[str, ...]) -> None:
    ledger = tmp_path / "book"

    bad = run(ledger, *args)

    assert bad.returncode == 2
    assert not ledger.exists()


def test_caps_are_the_founders_numbers(tmp_path: Path) -> None:
    """Числа кошелька — слово основателя 18.12: $10 в неделю, прогон не дороже $1."""
    status = run(tmp_path / "book", "status").stdout

    assert "из $10;" in status and "не дороже $1" in status
