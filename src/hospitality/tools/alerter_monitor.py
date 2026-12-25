"""Машина состояний алертера — все линии по порядку опроса (Task 0018, issue #422).

Один класс ``AlertMonitor``, чистая логика без I/O (тестируется без сети). Он владеет
порядком линий (``_lines`` — шаги шапки ``tools/alerter.py``), откатом линии, чьи
сообщения не доставлены (issue #288), и перечнем открытых алертов состояния для
напоминаний (issue #1050). Сами линии — каждая в своём модуле ``tools/alerter_*.py``:
класс ``…Line`` со своим состоянием и методом ``evaluate``, который возвращает
сообщения своего шага. Новая линия — по образцу соседних: модуль, поле здесь, строка
в ``_lines``, а у линии состояния — ещё строка в ``active_state_alerts``.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Collection
from dataclasses import dataclass, field

from hospitality.shared.alerting import PLATFORM_TENANT
from hospitality.tools.alerter_app import (
    ERR_OUTBOX_BACKLOG,
    ERR_READY_UNAVAILABLE,
    ERR_WORKER_STALLED,
    ErrorSpikeLine,
    OutboxDepthLine,
    ReadyLine,
    WorkerHeartbeatLine,
)
from hospitality.tools.alerter_backup import ERR_BACKUP_STALE, BackupLine
from hospitality.tools.alerter_delivery import SendOutcome, deliver_line
from hospitality.tools.alerter_disk import ERR_DISK_LOW, DiskLine
from hospitality.tools.alerter_escalation import EscalationFailureLine
from hospitality.tools.alerter_guest_door import GuestDoorLine
from hospitality.tools.alerter_llm import (
    ERR_LLM_BUDGET_EXHAUSTED,
    ERR_LLM_PROVIDER_FAILING,
    GuestModelLine,
)
from hospitality.tools.alerter_login import LoginGuessingLine, LoginLockoutLine
from hospitality.tools.alerter_mentor import (
    ERR_MENTOR_BUDGET_EXHAUSTED,
    ERR_MENTOR_PROVIDER_FAILING,
    MentorLine,
)
from hospitality.tools.alerter_mentor_turns import MentorTurnFailureLine
from hospitality.tools.alerter_offsite import ERR_OFFSITE_STALE, OffsiteCopyLine
from hospitality.tools.alerter_operator_login import OperatorLoginLine
from hospitality.tools.alerter_prearrival import (
    ERR_PREARRIVAL_FORM_OVERDUE,
    PrearrivalFormLine,
)
from hospitality.tools.alerter_probe import ProbeResult
from hospitality.tools.alerter_raid import ERR_RAID_DEGRADED, RaidLine
from hospitality.tools.alerter_repeat import ActiveStateAlert, StateAlertRepeater
from hospitality.tools.alerter_retention import ERR_GUEST_TEXT_OVERDUE, GuestTextRetentionLine
from hospitality.tools.alerter_scrape import ERR_METRICS_UNAVAILABLE, MetricsScrapeLine
from hospitality.tools.alerter_unaddressed import UnaddressedEscalationLine
from hospitality.tools.alerter_unclaimed import ERR_REQUESTS_UNCLAIMED, UnclaimedRequestLine


@dataclass
class AlertMonitor:
    """Машина состояний алертов — чистая логика, без I/O (тестируется без сети)."""

    ready_failure_threshold: int
    error_spike_threshold: int
    cooldown_seconds: float
    environment: str
    runbook_url: str
    worker_heartbeat_max_age_seconds: float
    outbox_depth_threshold: int
    llm_budget_ratio: float
    llm_failure_streak_threshold: int
    backup_max_age_seconds: float
    disk_min_free_ratio: float
    guest_door_threshold: int
    login_lockout: LoginLockoutLine
    login_guessing: LoginGuessingLine
    guest_text_retention: GuestTextRetentionLine
    mentor_turns: MentorTurnFailureLine
    offsite_copy: OffsiteCopyLine
    # Линия ERR-OPS-025 (issue #1050); включена только на pilot (tools/alerter_unclaimed.py).
    unclaimed_requests: UnclaimedRequestLine

    # Период напоминаний о незакрытом алерте состояния (issue #1050); 0 — выключено.
    # Контур решает run_alerter: не ноль только на pilot (tools/alerter_repeat.py).
    state_repeat_seconds: float = 0.0

    # Линии, которые машина строит сама из порогов выше (``__post_init__``).
    ready_line: ReadyLine = field(init=False)
    # Линия ERR-OPS-007 (issue #264); порог — общий с ERR-OPS-001.
    metrics_scrape: MetricsScrapeLine = field(init=False)
    error_spike_line: ErrorSpikeLine = field(init=False)
    worker_line: WorkerHeartbeatLine = field(init=False)
    outbox_line: OutboxDepthLine = field(init=False)
    guest_model_line: GuestModelLine = field(init=False)
    # Линии ERR-OPS-018/019 (issue #911); порог серии — общий с ERR-OPS-009.
    mentor: MentorLine = field(init=False)
    # Линия ERR-OPS-015 (issue #434) со своим состоянием; пауза — общая с 5xx.
    escalation_line: EscalationFailureLine = field(init=False)
    # Линия ERR-OPS-024 (issue #1050); пауза не-ЧП — общая с 5xx, ЧП — без паузы.
    unaddressed_line: UnaddressedEscalationLine = field(init=False)
    backup_line: BackupLine = field(init=False)
    disk_line: DiskLine = field(init=False)
    # Линия ERR-OPS-014 (issue #415); пауза — общая с 5xx.
    guest_door_line: GuestDoorLine = field(init=False)
    # Линия ERR-OPS-026 (issue #1473); порогов нет — настраивать нечего.
    raid_line: RaidLine = field(default_factory=RaidLine)
    operator_login: OperatorLoginLine = field(default_factory=OperatorLoginLine)
    # Линия ERR-PREARRIVAL-013 (spec 0104 §6); запас — сутки, настраивать нечего.
    prearrival_forms: PrearrivalFormLine = field(default_factory=PrearrivalFormLine)
    # Напоминания об открытых алертах состояния (issue #1050) — последняя линия опроса.
    state_repeat: StateAlertRepeater = field(init=False)

    def __post_init__(self) -> None:
        self.ready_line = ReadyLine(failure_threshold=self.ready_failure_threshold)
        self.metrics_scrape = MetricsScrapeLine(failure_threshold=self.ready_failure_threshold)
        self.error_spike_line = ErrorSpikeLine(
            threshold=self.error_spike_threshold, cooldown_seconds=self.cooldown_seconds
        )
        self.worker_line = WorkerHeartbeatLine(
            max_age_seconds=self.worker_heartbeat_max_age_seconds
        )
        self.outbox_line = OutboxDepthLine(threshold=self.outbox_depth_threshold)
        self.guest_model_line = GuestModelLine(
            budget_ratio=self.llm_budget_ratio,
            failure_streak_threshold=self.llm_failure_streak_threshold,
        )
        self.mentor = MentorLine(failure_streak_threshold=self.llm_failure_streak_threshold)
        self.escalation_line = EscalationFailureLine(
            cooldown_seconds=self.cooldown_seconds,
            environment=self.environment,
            runbook_url=self.runbook_url,
        )
        self.unaddressed_line = UnaddressedEscalationLine(
            cooldown_seconds=self.cooldown_seconds,
            environment=self.environment,
            runbook_url=self.runbook_url,
        )
        self.backup_line = BackupLine(max_age_seconds=self.backup_max_age_seconds)
        self.disk_line = DiskLine(min_free_ratio=self.disk_min_free_ratio)
        self.guest_door_line = GuestDoorLine(
            threshold=self.guest_door_threshold, cooldown_seconds=self.cooldown_seconds
        )
        self.state_repeat = StateAlertRepeater(interval_seconds=self.state_repeat_seconds)

    def evaluate(self, probe: ProbeResult, *, now: float) -> list[str]:
        """Обработать снимок опроса; вернуть сообщения, которые пора отправить.

        ``now`` — монотонные секунды (``time.monotonic()``): cooldown не должен
        зависеть от перевода системных часов. Состояние переключается сразу, как
        будто всё доставлено, — так машину гоняют тесты; цикл алертера зовёт
        ``deliver`` (issue #288).
        """
        return [message for line in self._lines(probe, now=now) for message in line()]

    def deliver(
        self, probe: ProbeResult, *, now: float, send: Callable[[str], SendOutcome]
    ) -> None:
        """Как ``evaluate``, но с отправкой: новое состояние линии остаётся, только
        если её сообщения ушли (issue #288, ``tools/alerter_delivery.py``).

        Откат — снимок всех полей машины перед линией. Линии вычисляются по одной,
        и снимок перед очередной уже содержит принятые итоги предыдущих, поэтому
        откат снимает ровно её; новая линия в ``_lines`` защищена сама. После
        временного сбоя остальные линии с сообщениями канал не дёргают и тоже
        откатываются, а линии без сообщений (счётчики, базовые линии) идут дальше.
        """
        channel_down = False
        for line in self._lines(probe, now=now):
            before = copy.deepcopy(self.__dict__)
            messages = line()
            if not messages:
                continue
            if channel_down or not deliver_line(messages, send):
                channel_down = True
                self.__dict__.update(before)

    def _lines(self, probe: ProbeResult, *, now: float) -> list[Callable[[], list[str]]]:
        """Линии алертов по порядку опроса; каждая — сообщения своего шага.

        Лямбды, а не связанные методы: откат в ``deliver`` подменяет объекты линий
        копиями, и шаг обязан взять линию из машины в момент вызова.
        """
        env, runbook = self.environment, self.runbook_url
        return [
            lambda: self.ready_line.evaluate(
                ready_ok=probe.ready_ok,
                ready_detail=probe.ready_detail,
                environment=env,
                runbook_url=runbook,
            ),
            lambda: self.metrics_scrape.evaluate(
                ready_ok=probe.ready_ok,
                metrics_ok=probe.metrics_ok,
                metrics_detail=probe.metrics_detail,
                environment=env,
                runbook_url=runbook,
            ),
            lambda: self.error_spike_line.evaluate(
                probe.server_error_total, now=now, environment=env, runbook_url=runbook
            ),
            lambda: self.worker_line.evaluate(
                probe.worker_heartbeat_age_seconds, environment=env, runbook_url=runbook
            ),
            lambda: self.outbox_line.evaluate(
                probe.outbox_pending_events, environment=env, runbook_url=runbook
            ),
            lambda: self.guest_model_line.evaluate_budget(
                probe.llm_budget_usage, environment=env, runbook_url=runbook
            ),
            lambda: self.guest_model_line.evaluate_provider(
                probe.llm_call_outcomes, environment=env, runbook_url=runbook
            ),
            lambda: self.guest_model_line.evaluate_exhausted(
                probe.llm_call_outcomes,
                probe.llm_budget_usage,
                environment=env,
                runbook_url=runbook,
            ),
            lambda: self.mentor.evaluate(
                probe.mentor_outcomes, environment=env, runbook_url=runbook
            ),
            lambda: self.mentor_turns.evaluate(
                probe.mentor_turn_failures, now=now, environment=env, runbook_url=runbook
            ),
            lambda: self.escalation_line.evaluate(probe.escalation_failures, now=now),
            lambda: self.unaddressed_line.evaluate(probe.unaddressed_escalations, now=now),
            lambda: self.backup_line.evaluate(probe.backup, environment=env, runbook_url=runbook),
            lambda: self.offsite_copy.evaluate(probe.offsite, environment=env, runbook_url=runbook),
            lambda: self.disk_line.evaluate(probe.disk, environment=env, runbook_url=runbook),
            lambda: self.raid_line.evaluate(probe.raid, environment=env, runbook_url=runbook),
            lambda: self.guest_door_line.evaluate(
                probe.guest_door_rejections, now=now, environment=env, runbook_url=runbook
            ),
            lambda: self.login_lockout.evaluate(
                probe.staff_login_rate_limited_total,
                now=now,
                environment=env,
                runbook_url=runbook,
            ),
            lambda: self.login_guessing.evaluate(
                probe.staff_login_rejected_total, now=now, environment=env, runbook_url=runbook
            ),
            lambda: self.operator_login.evaluate(
                probe.operator_logins, environment=env, runbook_url=runbook
            ),
            lambda: self.guest_text_retention.evaluate(
                probe.guest_text_ages, environment=env, runbook_url=runbook
            ),
            lambda: self.prearrival_forms.evaluate(
                probe.prearrival_form_overdue, environment=env, runbook_url=runbook
            ),
            lambda: self.unclaimed_requests.evaluate(
                probe.forgotten_requests, environment=env, runbook_url=runbook
            ),
            # Последней: видит алерты, открытые и закрытые линиями выше на этом опросе.
            lambda: self.state_repeat.evaluate(
                self.active_state_alerts(), now=now, environment=env, runbook_url=runbook
            ),
        ]

    def active_state_alerts(self) -> list[ActiveStateAlert]:
        """Открытые алерты состояния — для напоминаний (``tools/alerter_repeat.py``).

        Без ERR-OPS-006: прогноз, а не вред (там же). Заголовок — что сломано,
        без чисел: числа первого сообщения к напоминанию устаревают.
        """
        ready, scrape, worker, outbox = (
            self.ready_line.alert_active,
            self.metrics_scrape.alert_active,
            self.worker_line.alert_active,
            self.outbox_line.alert_active,
        )
        platform: tuple[tuple[bool, str, str], ...] = (
            (ready, ERR_READY_UNAVAILABLE, "/health/ready недоступен"),
            (scrape, ERR_METRICS_UNAVAILABLE, "алертер не видит /metrics"),
            (worker, ERR_WORKER_STALLED, "воркер событий не подаёт признаков жизни"),
            (outbox, ERR_OUTBOX_BACKLOG, "очередь событий растёт"),
            (self.backup_line.alert_active, ERR_BACKUP_STALE, "свежего бэкапа БД нет"),
            (self.offsite_copy.alert_active, ERR_OFFSITE_STALE, "свежей копии вне сервера нет"),
            (self.disk_line.alert_active, ERR_DISK_LOW, "на диске сервера кончается место"),
            (self.raid_line.alert_active, ERR_RAID_DEGRADED, "зеркало дисков сервера неполное"),
        )
        guest_llm, guest_budget = (
            self.guest_model_line.provider_alerted,
            self.guest_model_line.budget_exhausted,
        )
        mentor_llm, mentor_budget = self.mentor.provider_alerted, self.mentor.budget_exhausted
        by_tenant: tuple[tuple[Collection[str], str, str], ...] = (
            (guest_llm, ERR_LLM_PROVIDER_FAILING, "модель гостя не отвечает"),
            (guest_budget, ERR_LLM_BUDGET_EXHAUSTED, "дневной бюджет LLM исчерпан, бот молчит"),
            (mentor_llm, ERR_MENTOR_PROVIDER_FAILING, "«Наставник» не отвечает сотрудникам"),
            (mentor_budget, ERR_MENTOR_BUDGET_EXHAUSTED, "дневной потолок «Наставника» выбран"),
            (
                self.guest_text_retention.alerted,
                ERR_GUEST_TEXT_OVERDUE,
                "тексты гостей хранятся дольше срока",
            ),
            (
                self.prearrival_forms.alerted,
                ERR_PREARRIVAL_FORM_OVERDUE,
                "ответы анкет до заезда не стёрты в срок",
            ),
            (
                self.unclaimed_requests.alerted,
                ERR_REQUESTS_UNCLAIMED,
                "заявки в кабинете ждут дольше срока",
            ),
        )
        alerts = [
            ActiveStateAlert(error_code=code, tenant=PLATFORM_TENANT, title=title)
            for active, code, title in platform
            if active
        ]
        alerts += [
            ActiveStateAlert(error_code=code, tenant=tenant, title=title)
            for tenants, code, title in by_tenant
            for tenant in tenants
        ]
        return alerts
