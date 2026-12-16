"""Жизнь приложения — первые линии алертера (Task 0018, issues #136, #422; ERR-OPS-001…004).

Четыре линии, с которых алертер начинался: ``/health/ready`` не отвечает (ERR-OPS-001),
всплеск ответов 5xx (ERR-OPS-002), пульс воркера событий старше порога (ERR-OPS-003) и
очередь outbox выше порога (ERR-OPS-004). Шаги 1–4 в шапке ``tools/alerter.py`` —
когда какая срабатывает; здесь — их машины, чистая логика без I/O.

001, 003 и 004 — алерты состояния: одно сообщение на вход в проблему и ✅ на выход.
002 — поштучный: прирост за интервал опроса не меньше порога, не чаще паузы.
Значения из ``/metrics`` с None — «не знаю» (метрики нет или она NaN): линия молчит
и состояния не меняет.
"""

from __future__ import annotations

from dataclasses import dataclass

from hospitality.shared.alerting import format_alert

# Коды каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_READY_UNAVAILABLE = "ERR-OPS-001"
ERR_ERROR_SPIKE = "ERR-OPS-002"
ERR_WORKER_STALLED = "ERR-OPS-003"
ERR_OUTBOX_BACKLOG = "ERR-OPS-004"


def humanize_seconds(seconds: float) -> str:
    """«42 сек» / «7 мин» / «31 ч» — возраст и порог в тексте, который читает человек.

    Часы появились с issue #106: там пороги суточного порядка, и «1800 мин»
    человек в три часа ночи не читает.
    """
    if seconds < 90:
        return f"{int(seconds)} сек"
    if seconds < 5400:  # полтора часа
        return f"{round(seconds / 60)} мин"
    return f"{round(seconds / 3600)} ч"


@dataclass
class ReadyLine:
    """Машина линии ERR-OPS-001: ``/health/ready`` не 200 столько опросов подряд."""

    failure_threshold: int
    consecutive_failures: int = 0
    alert_active: bool = False

    def evaluate(
        self, *, ready_ok: bool, ready_detail: str, environment: str, runbook_url: str
    ) -> list[str]:
        """Сообщение на N-й подряд отказ и ✅ на первый успех после алерта."""
        if ready_ok:
            recovered = self.alert_active
            self.alert_active = False
            self.consecutive_failures = 0
            if recovered:
                return [
                    format_alert(
                        error_code=ERR_READY_UNAVAILABLE,
                        title="/health/ready снова отвечает",
                        detail=ready_detail,
                        environment=environment,
                        runbook_url=runbook_url,
                        emoji="✅",
                    )
                ]
            return []
        self.consecutive_failures += 1
        if self.alert_active or self.consecutive_failures < self.failure_threshold:
            return []
        self.alert_active = True
        return [
            format_alert(
                error_code=ERR_READY_UNAVAILABLE,
                title=(
                    f"/health/ready недоступен или нездоров "
                    f"{self.consecutive_failures} опроса(ов) подряд"
                ),
                detail=ready_detail,
                environment=environment,
                runbook_url=runbook_url,
            )
        ]


@dataclass
class ErrorSpikeLine:
    """Машина линии ERR-OPS-002: прирост 5xx за интервал опроса, не чаще паузы."""

    threshold: int
    cooldown_seconds: float
    last_total: float | None = None
    last_alert_at: float | None = None

    def evaluate(
        self, server_error_total: float | None, *, now: float, environment: str, runbook_url: str
    ) -> list[str]:
        """Сообщение о всплеске; первый опрос — только базовая линия."""
        if server_error_total is None:
            return []
        previous_total = self.last_total
        self.last_total = server_error_total
        if previous_total is None:
            return []  # первый опрос — только базовая линия
        delta = server_error_total - previous_total
        if delta < 0:
            # Счётчик обнулился (процесс приложения перезапустился) —
            # всплеском считаем накопленное с нуля.
            delta = server_error_total
        if delta < self.threshold:
            return []
        if self.last_alert_at is not None and now - self.last_alert_at < self.cooldown_seconds:
            return []
        self.last_alert_at = now
        return [
            format_alert(
                error_code=ERR_ERROR_SPIKE,
                title="всплеск ошибок 5xx",
                detail=f"+{delta:g} ответов 5xx за интервал опроса",
                environment=environment,
                runbook_url=runbook_url,
            )
        ]


@dataclass
class WorkerHeartbeatLine:
    """Машина линии ERR-OPS-003: пульс воркера старше порога (issue #136)."""

    max_age_seconds: float
    alert_active: bool = False

    def evaluate(self, age: float | None, *, environment: str, runbook_url: str) -> list[str]:
        """Сообщение на вход и ✅ на выход.

        «Возраста нет» (None) — молчим: это либо недоступная БД (уже ERR-OPS-001),
        либо приложение старой версии без метрики.
        """
        if age is None:
            return []
        if age <= self.max_age_seconds:
            if not self.alert_active:
                return []
            self.alert_active = False
            return [
                format_alert(
                    error_code=ERR_WORKER_STALLED,
                    title="воркер событий снова подаёт признаки жизни",
                    detail=f"последний пульс {humanize_seconds(age)} назад",
                    environment=environment,
                    runbook_url=runbook_url,
                    emoji="✅",
                )
            ]
        if self.alert_active:
            return []
        self.alert_active = True
        threshold = humanize_seconds(self.max_age_seconds)
        return [
            format_alert(
                error_code=ERR_WORKER_STALLED,
                title="воркер событий не подаёт признаков жизни",
                detail=(
                    f"последний пульс {humanize_seconds(age)} назад (порог {threshold}) — "
                    "доставка событий стоит: уведомления службам, напоминания "
                    "и эскалации не идут"
                ),
                environment=environment,
                runbook_url=runbook_url,
            )
        ]


@dataclass
class OutboxDepthLine:
    """Машина линии ERR-OPS-004: очередь outbox выше порога (вторая линия, issue #136)."""

    threshold: int
    alert_active: bool = False

    def evaluate(self, depth: float | None, *, environment: str, runbook_url: str) -> list[str]:
        """Сообщение на вход и ✅ на выход; None — «не знаю», молчим."""
        if depth is None:
            return []
        if depth <= self.threshold:
            if not self.alert_active:
                return []
            self.alert_active = False
            return [
                format_alert(
                    error_code=ERR_OUTBOX_BACKLOG,
                    title="очередь событий вернулась в норму",
                    detail=f"сейчас в очереди {depth:g} (порог {self.threshold})",
                    environment=environment,
                    runbook_url=runbook_url,
                    emoji="✅",
                )
            ]
        if self.alert_active:
            return []
        self.alert_active = True
        return [
            format_alert(
                error_code=ERR_OUTBOX_BACKLOG,
                title="очередь событий растёт",
                detail=(
                    f"сейчас в очереди {depth:g} "
                    f"(порог {self.threshold}) — "
                    "воркер стоит или не успевает"
                ),
                environment=environment,
                runbook_url=runbook_url,
            )
        ]
