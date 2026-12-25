"""Шаг воркера «сверка закупок с записками» (spec 0093 §4): сбой прохода не роняет цикл
(ERR-BUDGET-004).

Сама сверка — в `staff_portal/tests/test_budgets_purchase_sweep.py`; здесь — только место в цикле:
воркер — composition root, и тестам кабинета он закрыт контрактом импортов (P-3, R-5).
"""

from __future__ import annotations

import pytest
from structlog.testing import capture_logs

from hospitality.modules.budgets import api as budgets_api
from hospitality.shared.config import get_settings
from hospitality.worker import run_worker


async def _empty_delivery(*args: object, **kwargs: object) -> int:
    return 0


async def test_failed_pass_is_logged_and_cycle_goes_on(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def broken_pass() -> int:
        nonlocal calls
        calls += 1
        raise RuntimeError("db is down")

    monkeypatch.setattr("hospitality.worker.settle_purchases", broken_pass)
    monkeypatch.setattr("hospitality.worker.deliver_pending_events", _empty_delivery)
    monkeypatch.setenv("WORKER_CLEANUP_INTERVAL_SECONDS", "3600")
    monkeypatch.setenv("WORKER_REMINDER_INTERVAL_SECONDS", "3600")
    monkeypatch.setenv("WORKER_STAY_AUTO_CHECKOUT_INTERVAL_SECONDS", "0")
    monkeypatch.setenv("WORKER_POLL_INTERVAL_SECONDS", "1e-6")
    get_settings.cache_clear()
    try:
        with capture_logs() as logs:
            await run_worker(iterations=2)  # не бросает — иначе тест упал бы здесь
    finally:
        get_settings.cache_clear()
    assert calls == 2
    failures = [entry for entry in logs if entry["event"] == "budgets.pair_check_failed"]
    assert len(failures) == 2
    assert {entry["error_code"] for entry in failures} == {budgets_api.ERR_BUDGET_PAIR_CHECK_FAILED}
