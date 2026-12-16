"""Разбор выдачи ``/metrics`` для алертера (Task 0018, issue #422).

Общие читатели текста Prometheus, которыми пользуются линии алертера: сумма 5xx,
gauge без лейблов и по тенанту, и пары гостевой модели — расход к лимиту (issue #103)
и отказы вызовов (issue #374). Читатель своей линии, которому нужен особый разбор,
живёт в модуле линии (``alerter_mentor.py``, ``alerter_escalation.py`` и соседи).

Правило всех читателей одно: «не знаю» не превращается в число. Метрики нет в тексте
(старая версия приложения) или она NaN (``shared/metrics.py`` пишет так недоступную
БД) — читатель отдаёт None или пропускает тенанта, и линия молчит, а не считает нулём.
"""

from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class TenantBudgetUsage:
    """Расход и лимит LLM одного тенанта за текущие UTC-сутки (issue #103)."""

    tenant_id: str
    spent_usd: float
    budget_usd: float


@dataclass(frozen=True)
class TenantCallOutcomes:
    """Отказы модели одного тенанта из снимка ``/metrics`` (issue #374).

    ``provider_errors`` / ``provider_timeouts`` — неуспешные вызовы провайдера
    после последнего успешного; ``budget_rejections`` — отказы по бюджету подряд
    за текущие UTC-сутки.
    """

    tenant_id: str
    provider_errors: int
    provider_timeouts: int
    budget_rejections: int


def sum_server_errors(metrics_text: str) -> float:
    """Сумма ``http_requests_total{...status="5xx"...}`` по всем маршрутам."""
    total = 0.0
    for line in metrics_text.splitlines():
        if line.startswith("http_requests_total{") and 'status="5xx"' in line:
            total += float(line.rsplit(" ", 1)[-1])
    return total


def read_gauge(metrics_text: str, name: str) -> float | None:
    """Значение gauge без лейблов из выдачи ``/metrics``; None — нет значения.

    None отдаётся и когда метрики в тексте нет (старая версия приложения), и
    когда она NaN (``shared/metrics.py`` пишет так «не знаю»: БД недоступна).
    Оба случая для алертов одинаковы — молчать, а не считать нулём.
    """
    prefix = f"{name} "
    for line in metrics_text.splitlines():
        if line.startswith(prefix):
            value = float(line[len(prefix) :])
            return None if math.isnan(value) else value
    return None


def read_gauge_by_tenant(metrics_text: str, name: str) -> dict[str, float]:
    """Значения gauge с единственным лейблом ``tenant_id``: тенант → значение.

    Строка выдачи выглядит как ``llm_daily_spend_usd{tenant_id="…"} 8.24``.
    NaN-значения выбрасываются по тому же правилу, что в ``read_gauge``:
    «не знаю» не должно превращаться в число.
    """
    values: dict[str, float] = {}
    prefix = f"{name}{{"
    for line in metrics_text.splitlines():
        if not line.startswith(prefix):
            continue
        labels, _, raw_value = line[len(prefix) :].rpartition("} ")
        tenant_id = labels.partition('tenant_id="')[2].partition('"')[0]
        if not tenant_id:
            continue
        value = float(raw_value)
        if not math.isnan(value):
            values[tenant_id] = value
    return values


def read_llm_budget_usage(metrics_text: str) -> list[TenantBudgetUsage]:
    """Пары «расход/лимит» по тенантам из выдачи ``/metrics`` (issue #103).

    Тенант учитывается, только если в снимке есть ОБА числа: доля от лимита
    имеет смысл лишь тогда, когда они из одного снимка (``set_llm_daily_budget``
    публикует их вместе и вместе же стирает).
    """
    spend = read_gauge_by_tenant(metrics_text, "llm_daily_spend_usd")
    budget = read_gauge_by_tenant(metrics_text, "llm_daily_budget_usd")
    return [
        TenantBudgetUsage(tenant_id=tenant_id, spent_usd=spent_usd, budget_usd=budget[tenant_id])
        for tenant_id, spent_usd in spend.items()
        if tenant_id in budget
    ]


def _read_gauge_labels(metrics_text: str, name: str) -> list[tuple[dict[str, str], float]]:
    """Все строки gauge с лейблами: (лейблы, значение); NaN выбрасывается.

    Нужен там, где лейблов больше одного (``tenant_id`` + ``status``) и
    ``read_gauge_by_tenant`` склеил бы разные статусы в одно значение.
    """
    rows = []
    prefix = f"{name}{{"
    for line in metrics_text.splitlines():
        if not line.startswith(prefix):
            continue
        raw_labels, _, raw_value = line[len(prefix) :].rpartition("} ")
        value = float(raw_value)
        if math.isnan(value):
            continue
        labels = {}
        for pair in raw_labels.split(","):
            key, _, quoted = pair.partition("=")
            labels[key] = quoted.strip('"')
        rows.append((labels, value))
    return rows


def read_llm_call_outcomes(metrics_text: str) -> list[TenantCallOutcomes]:
    """Отказы модели по тенантам из выдачи ``/metrics`` (issue #374).

    Тенант учитывается, только если в снимке есть обе метрики: их публикует
    вместе и вместе стирает ``set_llm_call_outcomes``, и половина снимка —
    это «не знаю», а не ноль.
    """
    failures: dict[str, dict[str, int]] = {}
    for labels, value in _read_gauge_labels(metrics_text, "llm_provider_failure_streak"):
        tenant_id = labels.get("tenant_id", "")
        if tenant_id:
            failures.setdefault(tenant_id, {})[labels.get("status", "")] = int(value)
    rejections = read_gauge_by_tenant(metrics_text, "llm_budget_rejection_streak")
    return [
        TenantCallOutcomes(
            tenant_id=tenant_id,
            provider_errors=by_status.get("error", 0),
            provider_timeouts=by_status.get("timeout", 0),
            budget_rejections=int(rejections[tenant_id]),
        )
        for tenant_id, by_status in failures.items()
        if tenant_id in rejections
    ]
