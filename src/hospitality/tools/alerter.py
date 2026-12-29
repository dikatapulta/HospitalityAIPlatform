"""Алертер: watchdog staging → Telegram-канал команды (Task 0018, §10.8).

Четвёртый процесс staging-стека — тот же образ приложения, другая команда
(канон «один образ, другая точка входа», §5.3, как ``hospitality.worker``):

    python -m hospitality.tools.alerter

Здесь — процесс: машина из настроек (``build_monitor``) и цикл опроса. Остальное —
рядом (issue #422): машина состояний — ``tools/alerter_monitor.py`` (один класс
``AlertMonitor``, порядок линий ниже), снимок опроса — ``tools/alerter_probe.py``,
разбор ``/metrics`` — ``tools/alerter_metrics.py``, каждая линия — свой модуль.

Цикл раз в ``ALERT_POLL_INTERVAL_SECONDS``:

1. ``GET /health/ready``. Не-200 или сетевая ошибка
   ``ALERT_READY_FAILURE_THRESHOLD`` опросов подряд → алерт **ERR-OPS-001**
   (однократно, до восстановления); первый успех после алерта → сообщение
   о восстановлении.
2. ``GET /metrics``: прирост суммы ``http_requests_total{status="5xx"}`` за
   интервал ≥ ``ALERT_ERROR_SPIKE_THRESHOLD`` → алерт **ERR-OPS-002**, не чаще
   ``ALERT_COOLDOWN_SECONDS``. Недоступный ``/metrics`` — пропуск шага, а сам
   отказ ``/metrics`` при живом ready ``ALERT_READY_FAILURE_THRESHOLD`` опросов
   подряд → алерт **ERR-OPS-007** (issue #264): без метрик молчат все линии
   ниже, кроме бэкапа и диска. Устройство — ``tools/alerter_scrape.py``.
3. Оттуда же ``worker_heartbeat_age_seconds`` старше
   ``ALERT_WORKER_HEARTBEAT_MAX_AGE_SECONDS`` → алерт **ERR-OPS-003**: воркер
   мёртв или завис, и вся доставка событий стоит молча (issue #136). Проверяет
   именно watchdog, а не сам воркер: о своей смерти процесс не докладывает.
4. И ``outbox_pending_events`` выше ``ALERT_OUTBOX_DEPTH_THRESHOLD`` → алерт
   **ERR-OPS-004**. Вторая линия на тот же симптом: она ловит случай, которого
   пульс не видит, — цикл жив и пульс свежий, но очередь не разбирается
   (доставки падают по кругу, воркер не успевает). Устройство шагов 1–4 —
   ``tools/alerter_app.py``.
5. Оттуда же пара ``llm_daily_spend_usd`` / ``llm_daily_budget_usd`` по каждому
   тенанту: расход дошёл до ``ALERT_LLM_BUDGET_RATIO`` от лимита → алерт
   **ERR-OPS-006** (issue #103). Дальше по этой прямой — ERR-AI-002: gateway
   начинает отвергать вызовы, и бот молча перестаёт отвечать гостям до конца
   UTC-суток. Состояние — по тенанту: у каждого отеля свой бюджет и свой день.
   Само исчерпание — следующий шаг.
5а. Оттуда же отказы модели по тенантам (issue #374), обе серии считает
   ``ai/gateway`` по журналу вызовов: ``llm_provider_failure_streak`` —
   ``ALERT_LLM_FAILURE_STREAK_THRESHOLD`` вызовов провайдера подряд неуспешны →
   алерт **ERR-OPS-009** (кончился баланс, отозван ключ, провайдер лежит);
   ``llm_budget_rejection_streak`` больше нуля → алерт **ERR-OPS-010**: дневной
   бюджет исчерпан, и бот уже молчит. Обе ошибки шлюз пишет на WARNING, Sentry
   их не видит — эта линия для них единственная. Устройство шагов 5 и 5а —
   ``tools/alerter_llm.py``.
5в. Те же две серии «Наставника» (issue #911) — своими метриками и своими
   текстами: ``llm_mentor_failure_streak`` на том же пороге → алерт
   **ERR-OPS-018**, ``llm_mentor_budget_rejection_streak`` больше нуля → алерт
   **ERR-OPS-019** (дневной потолок наставника выбран). Устройство —
   ``tools/alerter_mentor.py``.
5г. Отказы хода ИИ сотруднику по любой причине — счётчик
   ``mentor_turn_failures_total``: ``ALERT_MENTOR_TURN_FAILURES_THRESHOLD`` у тенанта
   за 10 минут или одна неразобранная оценка → алерт **ERR-OPS-021** (issue #1050),
   поштучный, как 5б. Устройство — ``tools/alerter_mentor_turns.py``.
5б. Оттуда же прирост ``escalation_requests_total{outcome="failed"}`` по
   тенантам → алерт **ERR-OPS-015** (issue #434): эскалация не стала карточкой
   в кабинете, и у отеля без бота персонал о госте не знает. Поштучный, как
   ERR-OPS-002; устройство — ``tools/alerter_escalation.py``.
5д. И прирост ``escalations_unaddressed_total{reason}`` → алерт **ERR-OPS-024**
   (issue #1050): бот звал человека, а ни карточки в кабинете, ни Telegram-чата
   персонала нет. ЧП — на каждом опросе без паузы, остальные — поштучно с паузой,
   как 5б. Устройство — ``tools/alerter_unaddressed.py``.
6. И единственный шаг не по HTTP: возраст свежайшего ночного бэкапа в каталоге
   ``ALERT_BACKUP_DIR`` (в staging-стеке — каталог хоста, смонтированный только
   для чтения). Старше ``ALERT_BACKUP_MAX_AGE_HOURS``, каталог пуст или не
   читается → алерт **ERR-OPS-008** (issue #106): с fail-closed шифрованием
   (issue #81) бэкап не создаётся вовсе, если на сервере нет ключа age или
   самого бинарника, и до issue #106 узнать об этом было неоткуда до дня аварии.
   Устройство — ``tools/alerter_backup.py``.
6а. Там же метка ``offsite-copy.stamp``: её ставит забор копии вне сервера с машины
   основателя после проверки ключом. Нет метки или она старше
   ``ALERT_OFFSITE_BACKUP_MAX_AGE_HOURS`` (0 — линия выключена) → алерт **ERR-OPS-023**
   (issue #1061): данные отеля остались только на этом сервере. Устройство —
   ``tools/alerter_offsite.py``.
7. Тоже с диска: место на файловой системе пути ``ALERT_DISK_PATH`` (в
   staging-стеке — тот же каталог бэкапов, он лежит на общей ФС хоста).
   Свободного меньше ``ALERT_DISK_MIN_FREE_RATIO`` → алерт **ERR-OPS-012**
   (issue #414): заполненный диск роняет Postgres обоих стеков, и до этой
   линии первым о нём говорил ERR-OPS-001 — уже после отказа. Устройство —
   ``tools/alerter_disk.py``.
7а. И зеркало дисков сервера отеля: ``/proc/mdstat`` по пути ``ALERT_RAID_MDSTAT_PATH``
   (docker его не маскирует — алертер видит массивы хоста). У массива работает меньше
   дисков, чем положено → алерт **ERR-OPS-026** (issue #1473): сервер держится на одном
   диске. Нет файла или массивов — линия молчит. Устройство — ``tools/alerter_raid.py``.
8. Снова из ``/metrics``: прирост ``guest_rate_limited_total`` по scope входа
   в чат (ссылка с листка, ввод кода) за интервал ≥
   ``ALERT_GUEST_DOOR_THRESHOLD`` → алерт **ERR-OPS-014** (issue #415), не
   чаще ``ALERT_COOLDOWN_SECONDS``: гости упираются в лимит и не попадают в
   чат, а 429 — не 5xx, и шаг 2 его не видит. Устройство —
   ``tools/alerter_guest_door.py``.
9. Снова ``/metrics``: прирост ``staff_logins_total{outcome="rate_limited"}`` за
   опрос не меньше ``ALERT_LOGIN_RATE_LIMITED_THRESHOLD`` → алерт **ERR-OPS-016**
   (issue #486), не чаще ``ALERT_COOLDOWN_SECONDS``: персонал упёрся в лимит
   попыток входа. Оттуда же ``staff_logins_total{outcome="rejected"}`` за
   скользящий час не меньше ``ALERT_LOGIN_REJECTED_HOURLY_THRESHOLD`` → алерт
   **ERR-OPS-020** (issue #967), не чаще раза в час: подбор пароля ниже лимита.
   Устройство — ``tools/alerter_login.py``.
10. И ``guest_text_oldest_age_seconds`` по тенантам: самому старому сообщению
    больше ``MESSAGES_RETENTION_DAYS`` плюс ``ALERT_GUEST_TEXT_RETENTION_GRACE_HOURS``
    → алерт **ERR-OPS-017** (issue #410): ретеншн не удаляет, и обещание политики
    конфиденциальности «тексты — 90 дней» нарушается молча. Устройство —
    ``tools/alerter_retention.py``.
10а. Только на контуре ``pilot``: ``service_requests_forgotten`` по тенантам больше
    нуля → алерт **ERR-OPS-025** (issue #1050): заявку в кабинете не взяли дольше
    срока команды (срок — spec 0018 §3, п. 8а). Устройство — ``tools/alerter_unclaimed.py``.
10б. И ``prearrival_form_overdue_seconds`` по тенантам: нестёртая анкета до заезда пережила
    срок больше чем на сутки → алерт **ERR-PREARRIVAL-013** (spec 0104 §6). Устройство —
    ``tools/alerter_prearrival.py``.

Алерты состояния (1, 3, 4, 5, 5а, 5в, 6, 6а, 7, 7а, 10, 10а, 10б и ERR-OPS-007 из шага 2) устроены
одинаково: одно сообщение на вход в проблему и ✅ на выход, а не лента каждую
минуту. На контуре ``pilot``, пока ✅ нет, — напоминание раз в
``ALERT_STATE_REPEAT_SECONDS`` (issue #1050, ``tools/alerter_repeat.py``); новая линия
состояния дописывает себя в ``AlertMonitor.active_state_alerts``. Пустая метрика
(NaN — БД недоступна, или /metrics не ответил) — это «не знаю», а не «всё
хорошо»: шаг молча пропускается. Недоступная БД покрыта
ERR-OPS-001, не ответивший /metrics — ERR-OPS-007.
У шестого шага правило обратное — «не знаю» там тоже алерт: нечитаемый каталог
бэкапов не покрыт ничем, и это ровно та тишина, ради которой заведена #106.

Формат текста и отправка — общий канон ``shared/alerting.py`` (им же
докладывает воркер о dead-letter, issue #133); состояние — в памяти
(перезапуск = худший случай один повторный алерт), БД и Redis не нужны.
Состояние линии переключается, только когда её сообщение доставлено: временный
сбой Telegram откладывает алерт до следующего опроса, а не отменяет его
(issue #288, ``tools/alerter_delivery.py``).

Оба ``TELEGRAM_ALERT_*`` пустые — алертер пассивен (WARNING раз в час):
деплой без настроенных алертов остаётся зелёным, неконфигурация видна в
логах. Заполнен только один — ошибка конфигурации, немедленное падение.

Сторож сторожа (issue #229). Алертер живёт на том же VPS: его падение,
рестарт-луп на полузаполненной паре, пассивный режим и смерть всего сервера
внутри никто не заметит. Поэтому активный цикл каждым кругом шлёт пульс на
``ALERT_HEARTBEAT_URL`` — проверку внешнего сервиса, которая сама пишет
основателю, когда пульс пропал (``tools/alerter_heartbeat.py``). Ошибки самого
процесса — падение цикла и ERROR-логи (``alert_send_failed``) — уходят в
Sentry, как у app и worker.
"""

from __future__ import annotations

import time

import httpx

from hospitality.shared.alerting import alerting_configured
from hospitality.shared.config import Settings, get_settings
from hospitality.shared.logging import configure_logging, get_logger
from hospitality.shared.sentry import init_sentry
from hospitality.tools.alerter_backup import probe_backups
from hospitality.tools.alerter_delivery import TelegramAlertChannel
from hospitality.tools.alerter_disk import probe_disk
from hospitality.tools.alerter_heartbeat import HeartbeatPinger, mark_cycle
from hospitality.tools.alerter_login import LoginGuessingLine, LoginLockoutLine
from hospitality.tools.alerter_mentor_turns import MentorTurnFailureLine
from hospitality.tools.alerter_monitor import AlertMonitor
from hospitality.tools.alerter_offsite import OffsiteCopyLine, probe_offsite_copy
from hospitality.tools.alerter_probe import probe_application
from hospitality.tools.alerter_raid import probe_raid
from hospitality.tools.alerter_repeat import state_repeat_seconds
from hospitality.tools.alerter_retention import GuestTextRetentionLine
from hospitality.tools.alerter_unclaimed import UnclaimedRequestLine, unclaimed_line_enabled

logger = get_logger(module=__name__)

_HTTP_TIMEOUT_SECONDS = 5.0
_DISABLED_REMINDER_SECONDS = 3600.0


def build_monitor(settings: Settings) -> AlertMonitor:
    """Машина алертов с порогами из настроек — у живого цикла и у учебной тревоги (spec 0090 §6)."""
    return AlertMonitor(
        ready_failure_threshold=settings.alert_ready_failure_threshold,
        error_spike_threshold=settings.alert_error_spike_threshold,
        cooldown_seconds=settings.alert_cooldown_seconds,
        environment=settings.sentry_environment,
        runbook_url=settings.alert_runbook_url,
        worker_heartbeat_max_age_seconds=settings.alert_worker_heartbeat_max_age_seconds,
        outbox_depth_threshold=settings.alert_outbox_depth_threshold,
        llm_budget_ratio=settings.alert_llm_budget_ratio,
        llm_failure_streak_threshold=settings.alert_llm_failure_streak_threshold,
        backup_max_age_seconds=settings.alert_backup_max_age_hours * 3600,
        disk_min_free_ratio=settings.alert_disk_min_free_ratio,
        guest_door_threshold=settings.alert_guest_door_threshold,
        login_lockout=LoginLockoutLine(
            threshold=settings.alert_login_rate_limited_threshold,
            cooldown_seconds=settings.alert_cooldown_seconds,
        ),
        login_guessing=LoginGuessingLine(threshold=settings.alert_login_rejected_hourly_threshold),
        guest_text_retention=GuestTextRetentionLine(
            retention_days=settings.messages_retention_days,
            grace_hours=settings.alert_guest_text_retention_grace_hours,
        ),
        mentor_turns=MentorTurnFailureLine(
            threshold=settings.alert_mentor_turn_failures_threshold,
            cooldown_seconds=settings.alert_cooldown_seconds,
        ),
        offsite_copy=OffsiteCopyLine(max_age_hours=settings.alert_offsite_backup_max_age_hours),
        unclaimed_requests=UnclaimedRequestLine(
            enabled=unclaimed_line_enabled(settings.sentry_environment)
        ),
        state_repeat_seconds=state_repeat_seconds(
            settings.sentry_environment, settings.alert_state_repeat_seconds
        ),
    )


def run_alerter(
    iterations: int | None = None, *, transport: httpx.BaseTransport | None = None
) -> None:
    """Цикл алертера. ``iterations``/``transport`` — только для тестов."""
    settings = get_settings()
    # Fail-fast (§11) на полузаполненной паре — внутри alerting_configured.
    if not alerting_configured(settings):
        _run_disabled_loop(iterations)
        return

    monitor = build_monitor(settings)
    logger.info(
        "alerter_started",
        target=settings.alert_target_base_url,
        poll_interval_seconds=settings.alert_poll_interval_seconds,
        # 0 — напоминаний нет: контур не pilot или ALERT_STATE_REPEAT_SECONDS=0 (#1050).
        state_repeat_seconds=monitor.state_repeat_seconds,
        backup_dir=settings.alert_backup_dir or "выключено",
        disk_path=settings.alert_disk_path or "выключено",
        offsite_max_age_hours=settings.alert_offsite_backup_max_age_hours or "выключено",
        raid_mdstat_path=settings.alert_raid_mdstat_path or "выключено",
        # Сам адрес — секрет, в лог только «есть ли пульс».
        heartbeat="включён" if settings.alert_heartbeat_url else "выключен",
    )
    heartbeat = HeartbeatPinger(url=settings.alert_heartbeat_url)
    completed = 0
    with httpx.Client(timeout=_HTTP_TIMEOUT_SECONDS, transport=transport) as client:
        channel = TelegramAlertChannel(client=client, settings=settings)
        while iterations is None or completed < iterations:
            completed += 1
            probe = probe_application(
                client,
                settings.alert_target_base_url,
                backup=probe_backups(settings.alert_backup_dir, now=time.time()),
                disk=probe_disk(settings.alert_disk_path),
                offsite=probe_offsite_copy(settings.alert_backup_dir, now=time.time()),
                raid=probe_raid(settings.alert_raid_mdstat_path),
            )
            monitor.deliver(probe, now=time.monotonic(), send=channel.send)
            heartbeat.maybe_ping(client, now=time.monotonic())
            mark_cycle(settings.alert_cycle_marker_path)
            if iterations is None or completed < iterations:
                time.sleep(settings.alert_poll_interval_seconds)


def _run_disabled_loop(iterations: int | None) -> None:
    """Алертинг не сконфигурирован: процесс жив (деплой зелёный), напоминание
    в логах раз в час — неконфигурация видна, но не шумит."""
    completed = 0
    while iterations is None or completed < iterations:
        completed += 1
        logger.warning(
            "alerting_disabled",
            reason="TELEGRAM_ALERT_BOT_TOKEN/TELEGRAM_ALERT_CHAT_ID не заданы",
            runbook="docs/runbooks/alerts.md",
        )
        if iterations is None or completed < iterations:
            time.sleep(_DISABLED_REMINDER_SECONDS)


def main() -> None:  # pragma: no cover — точка входа процесса; логика покрыта run_alerter
    configure_logging(get_settings().log_level)
    # Sentry алертера (issue #229), как у app и worker: падение цикла и
    # ERROR-логи становятся событиями. SystemExit на полузаполненной паре
    # TELEGRAM_ALERT_* Sentry не видит (excepthook его не получает) — этот
    # случай ловит внешний пульс: его шлёт только активный цикл.
    init_sentry(get_settings())
    run_alerter()


if __name__ == "__main__":  # pragma: no cover
    main()
