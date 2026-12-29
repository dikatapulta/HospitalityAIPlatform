"""Вход оператора платформы — линия алертера ERR-OPS-027 (spec 0097 §2).

Машина — на снимках, собранных руками (помощники ``tests/test_alerter.py``); парсер —
на настоящей выдаче prometheus_client.
"""

from __future__ import annotations

from prometheus_client import generate_latest

from hospitality.shared.metrics import record_operator_login
from hospitality.tools.alerter_operator_login import ERR_OPERATOR_LOGIN, read_operator_logins
from tests.test_alerter import make_monitor, ready_probe


def test_reads_outcomes_from_real_exposition() -> None:
    before = read_operator_logins(generate_latest().decode())
    record_operator_login("ok")
    record_operator_login("bad_code")
    record_operator_login("bad_code")

    after = read_operator_logins(generate_latest().decode())

    assert after["ok"] == before["ok"] + 1
    assert after["bad_code"] == before["bad_code"] + 2
    assert after["rejected"] == before["rejected"]


def test_missing_series_is_zero() -> None:
    assert read_operator_logins('staff_logins_total{outcome="ok"} 4.0\n') == {
        "ok": 0.0,
        "bad_code": 0.0,
        "rejected": 0.0,
    }


def _totals(ok: float = 0.0, bad_code: float = 0.0, rejected: float = 0.0) -> dict[str, float]:
    return {"ok": ok, "bad_code": bad_code, "rejected": rejected}


def test_every_login_and_bad_code_is_a_message() -> None:
    monitor = make_monitor()

    def step(totals: dict[str, float] | None, now: float) -> list[str]:
        messages = monitor.evaluate(ready_probe(ok=True, operator_logins=totals), now=now)
        return [text for text in messages if ERR_OPERATOR_LOGIN in text]

    assert step(_totals(ok=3), 0.0) == []  # первый опрос — базовая линия
    assert step(_totals(ok=3, rejected=5), 60.0) == []  # неверный пароль — не сообщение
    login = step(_totals(ok=4, rejected=5), 120.0)
    assert len(login) == 1 and "🔐" in login[0] and "входов с прошлой проверки: 1" in login[0]
    assert step(None, 180.0) == []  # /metrics не ответил — «не знаю», база не тронута
    both = step(_totals(ok=5, bad_code=2, rejected=5), 240.0)
    assert len(both) == 2
    assert "⚠️" in both[1] and "таких попыток с прошлой проверки: 2" in both[1]
    # Сразу следующий вход — снова сообщение: cooldown нет, каждый вход виден.
    assert len(step(_totals(ok=6, bad_code=2, rejected=5), 300.0)) == 1


def test_app_restart_counts_from_zero() -> None:
    monitor = make_monitor()

    def step(totals: dict[str, float], now: float) -> list[str]:
        messages = monitor.evaluate(ready_probe(ok=True, operator_logins=totals), now=now)
        return [text for text in messages if ERR_OPERATOR_LOGIN in text]

    step(_totals(ok=7), 0.0)
    assert step(_totals(), 60.0) == []  # перезапуск без входов
    assert len(step(_totals(ok=1), 120.0)) == 1
