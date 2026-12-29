"""Линия ERR-PREARRIVAL-013: ответы анкеты до заезда не стёрты в срок (spec 0104 §6)."""

from __future__ import annotations

from prometheus_client import REGISTRY, generate_latest

from hospitality.shared.metrics import set_prearrival_form_overdue
from hospitality.tools.alerter_monitor import AlertMonitor
from hospitality.tools.alerter_prearrival import ERR_PREARRIVAL_FORM_OVERDUE
from hospitality.tools.alerter_probe import ProbeResult, probe_from_metrics
from tests.test_alerter import TENANT_A, TENANT_B, make_monitor, ready_probe

_HOUR = 3600.0


def step(monitor: AlertMonitor, overdue: dict[str, float] | None) -> list[str]:
    return monitor.evaluate(ready_probe(ok=True, prearrival_form_overdue=overdue), now=0.0)


def test_metric_of_the_application_reaches_the_line() -> None:
    """Имя метрики — по настоящей выдаче: переименованная выключила бы линию молча."""
    try:
        set_prearrival_form_overdue({TENANT_A: 30 * _HOUR, TENANT_B: 0.0})
        probe: ProbeResult = probe_from_metrics(
            generate_latest(REGISTRY).decode(),
            ready_ok=True,
            ready_detail="",
            backup=None,
            disk=None,
            offsite=None,
            raid=None,
        )
    finally:
        set_prearrival_form_overdue({})

    assert probe.prearrival_form_overdue == {TENANT_A: 30 * _HOUR, TENANT_B: 0.0}
    [message] = make_monitor().evaluate(
        ready_probe(ok=True, prearrival_form_overdue=probe.prearrival_form_overdue), now=0.0
    )
    assert message.startswith("🔴") and ERR_PREARRIVAL_FORM_OVERDUE in message
    assert f"tenant: {TENANT_A}" in message and "30 ч" in message


def test_alert_waits_a_day_comes_once_and_recovers() -> None:
    monitor = make_monitor()

    assert step(monitor, {TENANT_A: 24 * _HOUR}) == []  # ровно сутки — ещё запас
    assert len(step(monitor, {TENANT_A: 24 * _HOUR + 1})) == 1
    assert step(monitor, {TENANT_A: 40 * _HOUR}) == []
    # «Не знаю» — ни алерта, ни ✅.
    assert step(monitor, None) == [] and step(monitor, {}) == []
    [recovered] = step(monitor, {TENANT_A: 0.0})
    assert recovered.startswith("✅") and ERR_PREARRIVAL_FORM_OVERDUE in recovered
