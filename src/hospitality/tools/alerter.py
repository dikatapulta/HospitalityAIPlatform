"""Алертер: watchdog staging → Telegram-канал команды (Task 0018, §10.8).

Четвёртый процесс staging-стека — тот же образ приложения, другая команда
(канон «один образ, другая точка входа», §5.3, как ``hospitality.worker``):

    python -m hospitality.tools.alerter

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
   (доставки падают по кругу, воркер не успевает).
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
   их не видит — эта линия для них единственная.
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

Алерты состояния (1, 3, 4, 5, 5а, 5в, 6, 6а, 7, 7а, 10, 10а и ERR-OPS-007 из шага 2) устроены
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

import copy
import math
import os
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from fnmatch import fnmatch

import httpx

from hospitality.shared.alerting import PLATFORM_TENANT, alerting_configured, format_alert
from hospitality.shared.config import Settings, get_settings
from hospitality.shared.logging import configure_logging, get_logger
from hospitality.shared.sentry import init_sentry
from hospitality.tools.alerter_delivery import SendOutcome, TelegramAlertChannel, deliver_line
from hospitality.tools.alerter_disk import (
    ERR_DISK_LOW,
    DiskProbe,
    describe_disk,
    is_disk_low,
    is_disk_recovered,
    probe_disk,
)
from hospitality.tools.alerter_escalation import (
    EscalationFailureLine,
    FailedEscalations,
    read_escalation_failures,
)
from hospitality.tools.alerter_guest_door import (
    ERR_GUEST_DOOR_RATE_LIMITED,
    describe_door_rejections,
    door_rejections_delta,
    read_guest_door_rejections,
)
from hospitality.tools.alerter_heartbeat import HeartbeatPinger
from hospitality.tools.alerter_login import (
    LoginGuessingLine,
    LoginLockoutLine,
    read_login_rate_limited,
    read_login_rejected,
)
from hospitality.tools.alerter_mentor import (
    ERR_MENTOR_BUDGET_EXHAUSTED,
    ERR_MENTOR_PROVIDER_FAILING,
    MentorLine,
    MentorOutcomes,
    read_mentor_outcomes,
)
from hospitality.tools.alerter_mentor_turns import (
    FailureCount,
    Key,
    MentorTurnFailureLine,
    read_mentor_turn_failures,
)
from hospitality.tools.alerter_offsite import (
    ERR_OFFSITE_STALE,
    OffsiteCopyLine,
    OffsiteProbe,
    probe_offsite_copy,
)
from hospitality.tools.alerter_raid import ERR_RAID_DEGRADED, RaidLine, RaidProbe, probe_raid
from hospitality.tools.alerter_repeat import (
    ActiveStateAlert,
    StateAlertRepeater,
    state_repeat_seconds,
)
from hospitality.tools.alerter_retention import (
    ERR_GUEST_TEXT_OVERDUE,
    GuestTextRetentionLine,
    read_guest_text_ages,
)
from hospitality.tools.alerter_scrape import ERR_METRICS_UNAVAILABLE, MetricsScrapeLine
from hospitality.tools.alerter_unaddressed import (
    SeriesKey,
    UnaddressedEscalationLine,
    read_unaddressed_escalations,
)
from hospitality.tools.alerter_unclaimed import (
    ERR_REQUESTS_UNCLAIMED,
    ForgottenRequests,
    UnclaimedRequestLine,
    read_forgotten_requests,
    unclaimed_line_enabled,
)

logger = get_logger(module=__name__)

# Коды каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_READY_UNAVAILABLE = "ERR-OPS-001"
ERR_ERROR_SPIKE = "ERR-OPS-002"
ERR_WORKER_STALLED = "ERR-OPS-003"
ERR_OUTBOX_BACKLOG = "ERR-OPS-004"
ERR_LLM_BUDGET_NEAR_LIMIT = "ERR-OPS-006"
ERR_BACKUP_STALE = "ERR-OPS-008"
ERR_LLM_PROVIDER_FAILING = "ERR-OPS-009"
ERR_LLM_BUDGET_EXHAUSTED = "ERR-OPS-010"

_HTTP_TIMEOUT_SECONDS = 5.0
_DISABLED_REMINDER_SECONDS = 3600.0

# Имена файлов ночного бэкапа; формат задаёт `ops/backup/backup.sh` (метка по
# умолчанию — `hospitality`), он же владелец этого факта. Маска намеренно узкая:
# в том же каталоге лежат снимки перед миграцией `pre-migrate-*` (issue #135), и
# считать их бэкапом нельзя — тогда умерший ночной cron маскировался бы снимками
# деплоя (решение PR #284, docs/runbooks/restore.md), то есть ровно той тишиной,
# ради которой заведена issue #106.
_BACKUP_FILE_GLOB = "hospitality-*.dump.age"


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


@dataclass(frozen=True)
class BackupProbe:
    """Что видно в каталоге ночных бэкапов на момент опроса (issue #106).

    ``readable=False`` — каталога нет, он не открывается или даты его файлов не
    читаются (причина от ОС — в ``error``). ``latest_age_seconds=None`` при
    ``readable=True`` — каталог открылся, но подходящих файлов в нём нет.
    """

    directory: str
    readable: bool
    latest_age_seconds: float | None
    error: str = ""


@dataclass(frozen=True)
class ProbeResult:
    """Снимок одного опроса приложения.

    Скалярные значения из /metrics — `None`, когда их нет: эндпоинт не ответил
    или метрика пуста (NaN, БД недоступна). «Нет данных» ≠ «ноль».
    """

    ready_ok: bool
    ready_detail: str
    # Ответил ли /metrics 200 (issue #264) — отдельно от «метрика пуста»: поля
    # ниже схлопывают оба случая в None, а линии ERR-OPS-007 нужен первый.
    # ``metrics_detail`` — HTTP-код или сетевая ошибка; при ответе 200 пуст.
    metrics_ok: bool
    metrics_detail: str
    # Сумма счётчиков 5xx из /metrics; None — /metrics недоступен.
    server_error_total: float | None
    # Отказы 429 у входа персонала (issue #486); None — /metrics недоступен.
    staff_login_rate_limited_total: float | None
    # Неверные логины и пароли у входа персонала (issue #967); None — так же.
    staff_login_rejected_total: float | None
    # Возраст пульса воркера и глубина очереди outbox (issue #136).
    # Без умолчания `= None` намеренно: «нет данных» — это молчание алерта, и
    # забытое поле выключило бы линию тихо. Теперь оно ошибка mypy.
    worker_heartbeat_age_seconds: float | None
    outbox_pending_events: float | None
    # Расход к лимиту по тенантам (issue #103). Пустой список — «не знаю»
    # (метрик нет: /metrics не ответил, БД недоступна, версия приложения
    # старше): по тем же правилам, что None выше, шаг молчит. Тенант, который
    # сегодня не потратил ничего, в списке ПРИСУТСТВУЕТ с нулём — иначе алерт
    # о вчерашнем расходе некому было бы погасить.
    llm_budget_usage: list[TenantBudgetUsage]
    # Отказы модели по тенантам (issue #374); пустой список — «не знаю», по
    # правилу llm_budget_usage выше. Тенант без отказов присутствует нулями.
    llm_call_outcomes: list[TenantCallOutcomes]
    # Те же серии «Наставника» (issue #911); None — /metrics не ответил, пустой
    # словарь — снимок стёрт (БД): оба — «не знаю».
    mentor_outcomes: dict[str, MentorOutcomes] | None
    # Отказы хода ИИ сотруднику по сериям (issue #1050); None — /metrics не ответил,
    # пустой словарь — ноль, как у эскалаций ниже (tools/alerter_mentor_turns.py).
    mentor_turn_failures: dict[Key, FailureCount] | None
    # Отказы карточки эскалации по тенантам (issue #434); None — /metrics не
    # ответил. Пустой словарь — НЕ «не знаю», а ноль: серия счётчика появляется
    # только с первым отказом (tools/alerter_escalation.py).
    escalation_failures: dict[str, FailedEscalations] | None
    # Эскалации без адресата по сериям (тенант, причина) (issue #1050); None — /metrics
    # не ответил, пустой словарь — ноль, как у отказов карточки выше.
    unaddressed_escalations: dict[SeriesKey, FailedEscalations] | None
    # Невзятые дольше срока команды заявки по тенантам (issue #1050); None — /metrics не
    # ответил, пустой словарь — снимок стёрт (БД): оба — «не знаю».
    forgotten_requests: dict[str, ForgottenRequests] | None
    # Возраст старейшего текста гостя по тенантам (issue #410); None — /metrics
    # не ответил, пустой словарь — снимок стёрт (БД): оба — «не знаю».
    guest_text_ages: dict[str, float] | None
    # Каталог бэкапов (issue #106); None — линия выключена (ALERT_BACKUP_DIR
    # пуст: dev, CI). Здесь, в отличие от полей выше, None НЕ значит «не знаю»:
    # «не знаю» про бэкап — это BackupProbe с readable=False, и он алертит.
    backup: BackupProbe | None
    # Место на диске сервера (issue #414); None — линия выключена
    # (ALERT_DISK_PATH пуст) или «не знаю» (statvfs не прошёл): в обоих
    # случаях линия молчит и состояния не меняет (tools/alerter_disk.py).
    disk: DiskProbe | None
    # Метка копии вне сервера (issue #1061); None — каталог не задан или не
    # открывается: линия молчит (tools/alerter_offsite.py).
    offsite: OffsiteProbe | None
    # Зеркало дисков сервера (issue #1473); None — линия выключена или «не знаю»
    # (нет /proc/mdstat или массивов в нём): линия молчит (tools/alerter_raid.py).
    raid: RaidProbe | None
    # Отказы rate-limit у входа в чат по scope (issue #415); None — /metrics
    # недоступен. Дверь без отказов присутствует нулём.
    guest_door_rejections: dict[str, float] | None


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


def _humanize_seconds(seconds: float) -> str:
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

    consecutive_ready_failures: int = 0
    ready_alert_active: bool = False
    last_server_error_total: float | None = None
    last_spike_alert_at: float | None = None
    heartbeat_alert_active: bool = False
    outbox_depth_alert_active: bool = False
    # Тенанты, о чьём бюджете уже сказано (issue #103): состояние по тенанту,
    # потому что сутки и лимит у каждого отеля свои. Множество не растёт без
    # предела — его размер ограничен числом тенантов инсталляции.
    llm_budget_alerted_tenants: set[str] = field(default_factory=set)
    # Отказы модели (issue #374), состояние тоже по тенанту. У бюджета хранится
    # последняя увиденная серия: ✅ приходит, когда она уже ноль, а сказать
    # «сколько гостей получили заглушку» нужно именно в нём.
    llm_provider_alerted_tenants: set[str] = field(default_factory=set)
    llm_budget_exhausted_tenants: dict[str, int] = field(default_factory=dict)
    backup_alert_active: bool = False
    disk_alert_active: bool = False
    last_guest_door_totals: dict[str, float] | None = None
    last_guest_door_alert_at: float | None = None
    # Линия ERR-OPS-015 (issue #434) со своим состоянием; пауза — общая с 5xx.
    escalation_line: EscalationFailureLine = field(init=False)
    # Линия ERR-OPS-024 (issue #1050); пауза не-ЧП — общая с 5xx, ЧП — без паузы.
    unaddressed_line: UnaddressedEscalationLine = field(init=False)
    # Линия ERR-OPS-007 (issue #264); порог — общий с ERR-OPS-001.
    metrics_scrape: MetricsScrapeLine = field(init=False)
    # Линии ERR-OPS-018/019 (issue #911); порог серии — общий с ERR-OPS-009.
    mentor: MentorLine = field(init=False)
    # Линия ERR-OPS-026 (issue #1473); порогов нет — настраивать нечего.
    raid_line: RaidLine = field(default_factory=RaidLine)
    # Напоминания об открытых алертах состояния (issue #1050) — последняя линия опроса.
    state_repeat: StateAlertRepeater = field(init=False)

    def __post_init__(self) -> None:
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
        self.metrics_scrape = MetricsScrapeLine(failure_threshold=self.ready_failure_threshold)
        self.mentor = MentorLine(failure_streak_threshold=self.llm_failure_streak_threshold)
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
        """Линии алертов по порядку опроса; каждая — сообщения своего шага."""
        return [
            lambda: self._evaluate_ready(probe),
            lambda: self.metrics_scrape.evaluate(
                ready_ok=probe.ready_ok,
                metrics_ok=probe.metrics_ok,
                metrics_detail=probe.metrics_detail,
                environment=self.environment,
                runbook_url=self.runbook_url,
            ),
            lambda: self._evaluate_error_spike(probe, now=now),
            lambda: self._evaluate_worker_heartbeat(probe),
            lambda: self._evaluate_outbox_depth(probe),
            lambda: self._evaluate_llm_budget(probe),
            lambda: self._evaluate_llm_provider_failures(probe),
            lambda: self._evaluate_llm_budget_exhausted(probe),
            lambda: self.mentor.evaluate(
                probe.mentor_outcomes,
                environment=self.environment,
                runbook_url=self.runbook_url,
            ),
            lambda: self.mentor_turns.evaluate(
                probe.mentor_turn_failures,
                now=now,
                environment=self.environment,
                runbook_url=self.runbook_url,
            ),
            lambda: self.escalation_line.evaluate(probe.escalation_failures, now=now),
            lambda: self.unaddressed_line.evaluate(probe.unaddressed_escalations, now=now),
            lambda: self._evaluate_backup_freshness(probe),
            lambda: self.offsite_copy.evaluate(
                probe.offsite,
                environment=self.environment,
                runbook_url=self.runbook_url,
            ),
            lambda: self._evaluate_disk_space(probe),
            lambda: self.raid_line.evaluate(
                probe.raid,
                environment=self.environment,
                runbook_url=self.runbook_url,
            ),
            lambda: self._evaluate_guest_door(probe, now=now),
            lambda: self.login_lockout.evaluate(
                probe.staff_login_rate_limited_total,
                now=now,
                environment=self.environment,
                runbook_url=self.runbook_url,
            ),
            lambda: self.login_guessing.evaluate(
                probe.staff_login_rejected_total,
                now=now,
                environment=self.environment,
                runbook_url=self.runbook_url,
            ),
            lambda: self.guest_text_retention.evaluate(
                probe.guest_text_ages,
                environment=self.environment,
                runbook_url=self.runbook_url,
            ),
            lambda: self.unclaimed_requests.evaluate(
                probe.forgotten_requests,
                environment=self.environment,
                runbook_url=self.runbook_url,
            ),
            # Последней: видит алерты, открытые и закрытые линиями выше на этом опросе.
            lambda: self.state_repeat.evaluate(
                self.active_state_alerts(),
                now=now,
                environment=self.environment,
                runbook_url=self.runbook_url,
            ),
        ]

    def active_state_alerts(self) -> list[ActiveStateAlert]:
        """Открытые алерты состояния — для напоминаний (``tools/alerter_repeat.py``).

        Без ERR-OPS-006: прогноз, а не вред (там же). Заголовок — что сломано,
        без чисел: числа первого сообщения к напоминанию устаревают.
        """
        ready, scrape, worker, outbox = (
            self.ready_alert_active,
            self.metrics_scrape.alert_active,
            self.heartbeat_alert_active,
            self.outbox_depth_alert_active,
        )
        platform: tuple[tuple[bool, str, str], ...] = (
            (ready, ERR_READY_UNAVAILABLE, "/health/ready недоступен"),
            (scrape, ERR_METRICS_UNAVAILABLE, "алертер не видит /metrics"),
            (worker, ERR_WORKER_STALLED, "воркер событий не подаёт признаков жизни"),
            (outbox, ERR_OUTBOX_BACKLOG, "очередь событий растёт"),
            (self.backup_alert_active, ERR_BACKUP_STALE, "свежего бэкапа БД нет"),
            (self.offsite_copy.alert_active, ERR_OFFSITE_STALE, "свежей копии вне сервера нет"),
            (self.disk_alert_active, ERR_DISK_LOW, "на диске сервера кончается место"),
            (self.raid_line.alert_active, ERR_RAID_DEGRADED, "зеркало дисков сервера неполное"),
        )
        guest_llm, guest_budget = (
            self.llm_provider_alerted_tenants,
            self.llm_budget_exhausted_tenants,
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

    def _evaluate_ready(self, probe: ProbeResult) -> list[str]:
        if probe.ready_ok:
            recovered = self.ready_alert_active
            self.ready_alert_active = False
            self.consecutive_ready_failures = 0
            if recovered:
                return [
                    format_alert(
                        error_code=ERR_READY_UNAVAILABLE,
                        title="/health/ready снова отвечает",
                        detail=probe.ready_detail,
                        environment=self.environment,
                        runbook_url=self.runbook_url,
                        emoji="✅",
                    )
                ]
            return []
        self.consecutive_ready_failures += 1
        if (
            self.ready_alert_active
            or self.consecutive_ready_failures < self.ready_failure_threshold
        ):
            return []
        self.ready_alert_active = True
        return [
            format_alert(
                error_code=ERR_READY_UNAVAILABLE,
                title=(
                    f"/health/ready недоступен или нездоров "
                    f"{self.consecutive_ready_failures} опроса(ов) подряд"
                ),
                detail=probe.ready_detail,
                environment=self.environment,
                runbook_url=self.runbook_url,
            )
        ]

    def _evaluate_error_spike(self, probe: ProbeResult, *, now: float) -> list[str]:
        if probe.server_error_total is None:
            return []
        previous_total = self.last_server_error_total
        self.last_server_error_total = probe.server_error_total
        if previous_total is None:
            return []  # первый опрос — только базовая линия
        delta = probe.server_error_total - previous_total
        if delta < 0:
            # Счётчик обнулился (процесс приложения перезапустился) —
            # всплеском считаем накопленное с нуля.
            delta = probe.server_error_total
        if delta < self.error_spike_threshold:
            return []
        if (
            self.last_spike_alert_at is not None
            and now - self.last_spike_alert_at < self.cooldown_seconds
        ):
            return []
        self.last_spike_alert_at = now
        return [
            format_alert(
                error_code=ERR_ERROR_SPIKE,
                title="всплеск ошибок 5xx",
                detail=f"+{delta:g} ответов 5xx за интервал опроса",
                environment=self.environment,
                runbook_url=self.runbook_url,
            )
        ]

    def _evaluate_worker_heartbeat(self, probe: ProbeResult) -> list[str]:
        """Пульс воркера старше порога — ERR-OPS-003 (issue #136).

        Алерт состояния, как ERR-OPS-001: одно сообщение на вход в проблему и
        ✅ на выход. «Возраста нет» (None) — молчим: это либо недоступная БД
        (уже ERR-OPS-001), либо приложение старой версии без метрики.
        """
        age = probe.worker_heartbeat_age_seconds
        if age is None:
            return []
        if age <= self.worker_heartbeat_max_age_seconds:
            if not self.heartbeat_alert_active:
                return []
            self.heartbeat_alert_active = False
            return [
                format_alert(
                    error_code=ERR_WORKER_STALLED,
                    title="воркер событий снова подаёт признаки жизни",
                    detail=f"последний пульс {_humanize_seconds(age)} назад",
                    environment=self.environment,
                    runbook_url=self.runbook_url,
                    emoji="✅",
                )
            ]
        if self.heartbeat_alert_active:
            return []
        self.heartbeat_alert_active = True
        threshold = _humanize_seconds(self.worker_heartbeat_max_age_seconds)
        return [
            format_alert(
                error_code=ERR_WORKER_STALLED,
                title="воркер событий не подаёт признаков жизни",
                detail=(
                    f"последний пульс {_humanize_seconds(age)} назад (порог {threshold}) — "
                    "доставка событий стоит: уведомления службам, напоминания "
                    "и эскалации не идут"
                ),
                environment=self.environment,
                runbook_url=self.runbook_url,
            )
        ]

    def _evaluate_outbox_depth(self, probe: ProbeResult) -> list[str]:
        """Очередь outbox выше порога — ERR-OPS-004 (вторая линия, issue #136)."""
        depth = probe.outbox_pending_events
        if depth is None:
            return []
        if depth <= self.outbox_depth_threshold:
            if not self.outbox_depth_alert_active:
                return []
            self.outbox_depth_alert_active = False
            return [
                format_alert(
                    error_code=ERR_OUTBOX_BACKLOG,
                    title="очередь событий вернулась в норму",
                    detail=f"сейчас в очереди {depth:g} (порог {self.outbox_depth_threshold})",
                    environment=self.environment,
                    runbook_url=self.runbook_url,
                    emoji="✅",
                )
            ]
        if self.outbox_depth_alert_active:
            return []
        self.outbox_depth_alert_active = True
        return [
            format_alert(
                error_code=ERR_OUTBOX_BACKLOG,
                title="очередь событий растёт",
                detail=(
                    f"сейчас в очереди {depth:g} "
                    f"(порог {self.outbox_depth_threshold}) — "
                    "воркер стоит или не успевает"
                ),
                environment=self.environment,
                runbook_url=self.runbook_url,
            )
        ]

    def _evaluate_llm_budget(self, probe: ProbeResult) -> list[str]:
        """Расход тенанта дошёл до доли лимита — ERR-OPS-006 (issue #103).

        Алерт состояния, как ERR-OPS-003/004, но своего на каждый тенант: одно
        сообщение на переход через порог и ✅ на возврат ниже (смена UTC-суток
        или поднятый лимит). Тенант, которого в снимке нет вовсе, состояние не
        меняет: это «не знаю», а не «расход упал».
        """
        if not 0.0 < self.llm_budget_ratio < 1.0:
            return []  # линия выключена страховочным люком
        messages = []
        for usage in probe.llm_budget_usage:
            if usage.budget_usd <= 0:
                continue  # лимит не задан — сравнивать не с чем
            share = usage.spent_usd / usage.budget_usd
            spent = f"${usage.spent_usd:.2f} из ${usage.budget_usd:.2f}"
            if share < self.llm_budget_ratio:
                if usage.tenant_id not in self.llm_budget_alerted_tenants:
                    continue
                self.llm_budget_alerted_tenants.discard(usage.tenant_id)
                messages.append(
                    format_alert(
                        error_code=ERR_LLM_BUDGET_NEAR_LIMIT,
                        title="расход LLM снова ниже порога",
                        detail=(
                            f"{spent} ({share:.0%}). Начались новые UTC-сутки или лимит подняли"
                        ),
                        environment=self.environment,
                        runbook_url=self.runbook_url,
                        emoji="✅",
                        tenant=usage.tenant_id,
                    )
                )
                continue
            if usage.tenant_id in self.llm_budget_alerted_tenants:
                continue
            self.llm_budget_alerted_tenants.add(usage.tenant_id)
            messages.append(
                format_alert(
                    error_code=ERR_LLM_BUDGET_NEAR_LIMIT,
                    title=f"дневной бюджет LLM израсходован на {share:.0%}",
                    detail=(
                        f"{spent} за текущие UTC-сутки "
                        f"(порог {self.llm_budget_ratio:.0%}). На 100% бот "
                        "перестаёт отвечать гостям: каждое сообщение уходит "
                        "в эскалацию к персоналу"
                    ),
                    environment=self.environment,
                    runbook_url=self.runbook_url,
                    tenant=usage.tenant_id,
                )
            )
        return messages

    def _evaluate_llm_provider_failures(self, probe: ProbeResult) -> list[str]:
        """Провайдер LLM отказывает серией — ERR-OPS-009 (issue #374).

        Алерт состояния по тенанту, как ERR-OPS-006: вход — серия неуспешных
        вызовов достигла порога, выход (✅) — серия обнулилась, то есть после
        неё прошёл успешный вызов. Тенанта нет в снимке — «не знаю».
        """
        if self.llm_failure_streak_threshold <= 0:
            return []  # линия выключена страховочным люком
        messages = []
        for outcomes in probe.llm_call_outcomes:
            failed = outcomes.provider_errors + outcomes.provider_timeouts
            alerted = outcomes.tenant_id in self.llm_provider_alerted_tenants
            if failed == 0 and alerted:
                self.llm_provider_alerted_tenants.discard(outcomes.tenant_id)
                messages.append(
                    format_alert(
                        error_code=ERR_LLM_PROVIDER_FAILING,
                        title="модель снова отвечает",
                        detail="последний вызов модели успешен",
                        environment=self.environment,
                        runbook_url=self.runbook_url,
                        emoji="✅",
                        tenant=outcomes.tenant_id,
                    )
                )
                continue
            if alerted or failed < self.llm_failure_streak_threshold:
                continue
            self.llm_provider_alerted_tenants.add(outcomes.tenant_id)
            # Алертер модели не знает (#267): провайдер гостя — по `LLM_MODEL` в .env
            # сервера, поэтому текст называет обоих (#426 §2).
            if outcomes.provider_errors:
                cause = (
                    "Чаще всего кончился баланс или отозван ключ у провайдера модели "
                    "гостя (LLM_MODEL в .env: claude-… — Anthropic, gpt-… — OpenAI): "
                    "Billing и API keys в Console Anthropic или в OpenAI Platform. "
                    "Волна перегрузки провайдера выглядит так же и гаснет сама"
                )
            else:
                cause = (
                    "Провайдер не успевает ответить — сбой у провайдера модели гостя "
                    "или сети сервера: status.claude.com (Anthropic), "
                    "status.openai.com (OpenAI)"
                )
            messages.append(
                format_alert(
                    error_code=ERR_LLM_PROVIDER_FAILING,
                    title=f"модель не отвечает: {failed} вызова(ов) подряд неуспешны",
                    detail=(
                        f"ошибок провайдера: {outcomes.provider_errors}, таймаутов: "
                        f"{outcomes.provider_timeouts}. Бот не отвечает гостям — каждое "
                        f"сообщение уходит в эскалацию персоналу. {cause}"
                    ),
                    environment=self.environment,
                    runbook_url=self.runbook_url,
                    tenant=outcomes.tenant_id,
                )
            )
        return messages

    def _evaluate_llm_budget_exhausted(self, probe: ProbeResult) -> list[str]:
        """Дневной бюджет исчерпан, бот молчит — ERR-OPS-010 (issue #374).

        Продолжение ERR-OPS-006: тот предупреждает на доле лимита, этот говорит,
        что отказы уже идут. Порога нет — первый же отказ значит гостя без
        ответа. Выход (✅) — серия обнулилась: начались новые UTC-сутки или
        после поднятого лимита вызов прошёл.
        """
        spend = {usage.tenant_id: usage for usage in probe.llm_budget_usage}
        messages = []
        for outcomes in probe.llm_call_outcomes:
            tenant_id = outcomes.tenant_id
            rejected = outcomes.budget_rejections
            if rejected > 0:
                alerted = tenant_id in self.llm_budget_exhausted_tenants
                self.llm_budget_exhausted_tenants[tenant_id] = rejected
                if alerted:
                    continue
                usage = spend.get(tenant_id)
                spent = (
                    f" Расход ${usage.spent_usd:.2f} из ${usage.budget_usd:.2f}."
                    if usage is not None
                    else ""
                )
                messages.append(
                    format_alert(
                        error_code=ERR_LLM_BUDGET_EXHAUSTED,
                        title="дневной бюджет LLM исчерпан, бот молчит",
                        detail=(
                            f"шлюз отверг вызовов подряд: {rejected} — каждое такое "
                            "сообщение гостя ушло в эскалацию персоналу без ответа ИИ."
                            f"{spent} Бюджет обнулится в 00:00 UTC; чтобы бот ответил "
                            "раньше — поднять LLM_TENANT_DAILY_BUDGET_USD"
                        ),
                        environment=self.environment,
                        runbook_url=self.runbook_url,
                        tenant=tenant_id,
                    )
                )
                continue
            last_seen = self.llm_budget_exhausted_tenants.pop(tenant_id, None)
            if last_seen is None:
                continue
            messages.append(
                format_alert(
                    error_code=ERR_LLM_BUDGET_EXHAUSTED,
                    title="бюджет LLM снова пропускает вызовы",
                    detail=(
                        "начались новые UTC-сутки или лимит подняли; за время отказа "
                        f"шлюз отверг вызовов: не меньше {last_seen}"
                    ),
                    environment=self.environment,
                    runbook_url=self.runbook_url,
                    emoji="✅",
                    tenant=tenant_id,
                )
            )
        return messages

    def _evaluate_backup_freshness(self, probe: ProbeResult) -> list[str]:
        """Свежего бэкапа БД нет — ERR-OPS-008 (issue #106).

        Алерт состояния, как ERR-OPS-001/003/004: одно сообщение на вход в
        проблему и ✅ на выход. Отличие от линий по метрикам одно, и оно
        намеренное: «не знаю» здесь тоже алерт. У метрик молчание оправдано тем,
        что недоступное приложение уже покрыто ERR-OPS-001; нечитаемый каталог
        бэкапов не покрыт ничем — молчащий watchdog и есть режим отказа #106.
        """
        backup = probe.backup
        if backup is None:
            return []  # ALERT_BACKUP_DIR пуст — линия выключена (dev, CI)
        problem = _backup_problem(backup, max_age_seconds=self.backup_max_age_seconds)
        if problem is None:
            if not self.backup_alert_active:
                return []
            self.backup_alert_active = False
            # `problem is None` уже значит «каталог прочитан и дамп в нём есть»;
            # `or 0.0` стоит ради mypy, недостижимой ветки за ним нет.
            age = _humanize_seconds(backup.latest_age_seconds or 0.0)
            threshold = _humanize_seconds(self.backup_max_age_seconds)
            return [
                format_alert(
                    error_code=ERR_BACKUP_STALE,
                    title="свежий бэкап БД на месте",
                    detail=(
                        f"последний {_BACKUP_FILE_GLOB} в {backup.directory} снят "
                        f"{age} назад (порог {threshold})"
                    ),
                    environment=self.environment,
                    runbook_url=self.runbook_url,
                    emoji="✅",
                )
            ]
        if self.backup_alert_active:
            return []
        self.backup_alert_active = True
        title, detail = problem
        return [
            format_alert(
                error_code=ERR_BACKUP_STALE,
                title=title,
                detail=detail,
                environment=self.environment,
                runbook_url=self.runbook_url,
            )
        ]

    def _evaluate_disk_space(self, probe: ProbeResult) -> list[str]:
        """На диске сервера кончается место — ERR-OPS-012 (issue #414).

        Алерт состояния, как ERR-OPS-008: одно сообщение на вход и ✅ на выход,
        но выход — с запасом над порогом (``is_disk_recovered``), иначе заполнение
        на самой границе мигало бы парой сообщений.
        """
        disk = probe.disk
        if disk is None:
            return []  # линия выключена или «не знаю» — состояние не трогаем
        ratio = self.disk_min_free_ratio
        if self.disk_alert_active:
            if not is_disk_recovered(disk, min_free_ratio=ratio):
                return []
            self.disk_alert_active = False
            title = "на диске сервера снова есть место"
            detail = describe_disk(disk, min_free_ratio=ratio)
            emoji = "✅"
        else:
            if not is_disk_low(disk, min_free_ratio=ratio):
                return []
            self.disk_alert_active = True
            title = "на диске сервера кончается место"
            detail = (
                f"{describe_disk(disk, min_free_ratio=ratio)}. Кончится совсем — Postgres "
                "перестанет писать, и гости получат ошибку; что чистить — по ссылке ниже"
            )
            emoji = "🔴"
        return [
            format_alert(
                error_code=ERR_DISK_LOW,
                title=title,
                detail=detail,
                environment=self.environment,
                runbook_url=self.runbook_url,
                emoji=emoji,
            )
        ]

    def _evaluate_guest_door(self, probe: ProbeResult, *, now: float) -> list[str]:
        """Гости упираются в лимит у входа в чат — ERR-OPS-014 (issue #415).

        Устроен как ERR-OPS-002: первый опрос — базовая линия, дальше прирост
        за интервал ≥ порога — алерт, не чаще cooldown. Порог 0 — линия
        выключена (страховочный люк).
        """
        current = probe.guest_door_rejections
        if current is None:
            return []
        previous = self.last_guest_door_totals
        self.last_guest_door_totals = current
        if previous is None or self.guest_door_threshold <= 0:
            return []
        delta = door_rejections_delta(previous, current)
        if sum(delta.values()) < self.guest_door_threshold:
            return []
        if (
            self.last_guest_door_alert_at is not None
            and now - self.last_guest_door_alert_at < self.cooldown_seconds
        ):
            return []
        self.last_guest_door_alert_at = now
        return [
            format_alert(
                error_code=ERR_GUEST_DOOR_RATE_LIMITED,
                title="гости упираются в лимит у входа в чат",
                detail=describe_door_rejections(delta),
                environment=self.environment,
                runbook_url=self.runbook_url,
            )
        ]


def _backup_problem(backup: BackupProbe, *, max_age_seconds: float) -> tuple[str, str] | None:
    """(заголовок, детали) проблемы с бэкапом — или None, если бэкап свежий."""
    threshold = _humanize_seconds(max_age_seconds)
    if not backup.readable:
        return (
            "каталог бэкапов не виден алертеру",
            f"{backup.directory} не читается из контейнера ({backup.error}) — "
            "свежесть бэкапа не проверяется, и о его пропаже никто не узнает",
        )
    if backup.latest_age_seconds is None:
        return (
            "свежего бэкапа БД нет",
            f"в {backup.directory} нет ни одного {_BACKUP_FILE_GLOB} — ночной бэкап "
            "не создавался ни разу либо retention уже убрал всё старое",
        )
    if backup.latest_age_seconds > max_age_seconds:
        return (
            "свежего бэкапа БД нет",
            f"последний {_BACKUP_FILE_GLOB} в {backup.directory} снят "
            f"{_humanize_seconds(backup.latest_age_seconds)} назад (порог {threshold}). "
            "Ночной бэкап не идёт — восстанавливать в аварии будет нечего; снимки "
            "деплоя (pre-migrate-*) за бэкап не считаются",
        )
    return None


def probe_backups(directory: str, *, now: float) -> BackupProbe | None:
    """Свежайший ночной бэкап в каталоге; None — линия выключена (issue #106).

    ``now`` — стенные секунды (``time.time()``, не monotonic): сравнивается с
    временем изменения файлов. Ошибку чтения каталога возвращает значением, а не
    исключением: watchdog не имеет права падать из-за того, о чём должен
    доложить.
    """
    if not directory:
        return None
    try:
        entries = list(os.scandir(directory))
    except OSError as error:
        return BackupProbe(
            directory=directory,
            readable=False,
            latest_age_seconds=None,
            error=error.strerror or str(error),
        )
    newest_mtime: float | None = None
    for entry in entries:
        if not fnmatch(entry.name, _BACKUP_FILE_GLOB):
            continue
        try:
            mtime = entry.stat().st_mtime
        except PermissionError as error:
            # Имена видны, а даты нет: каталог читается, но не проходится (у чужого
            # uid есть r, нет x). Это та же слепота, что нечитаемый каталог, а не
            # «файлов нет» — иначе алерт назвал бы неверную причину (#290).
            return BackupProbe(
                directory=directory,
                readable=False,
                latest_age_seconds=None,
                error=error.strerror or str(error),
            )
        except OSError:
            continue  # файл мог унести retention между листингом и stat — это не отказ
        newest_mtime = mtime if newest_mtime is None else max(newest_mtime, mtime)
    if newest_mtime is None:
        return BackupProbe(directory=directory, readable=True, latest_age_seconds=None)
    return BackupProbe(
        directory=directory,
        readable=True,
        # Отрицательный возраст (часы сервера ушли назад) — не «бэкап из
        # будущего», а ноль: свежее «только что» ничего не бывает.
        latest_age_seconds=max(0.0, now - newest_mtime),
    )


def probe_application(
    client: httpx.Client,
    base_url: str,
    *,
    backup: BackupProbe | None,
    disk: DiskProbe | None,
    offsite: OffsiteProbe | None,
    raid: RaidProbe | None,
) -> ProbeResult:
    """Один опрос приложения: /health/ready и /metrics.

    ``backup``, ``disk``, ``offsite`` и ``raid`` — уже снятые снимки каталога бэкапов
    (``probe_backups``), места на диске (``probe_disk``), метки копии вне сервера
    (``probe_offsite_copy``) и зеркала дисков (``probe_raid``): они приходят извне,
    потому что читаются не по HTTP, а с диска. Аргументы обязательны намеренно,
    по правилу полей ``ProbeResult``: забытый параметр выключил бы линию молча,
    а так это ошибка mypy.
    """
    try:
        ready_response = client.get(f"{base_url}/health/ready")
        ready_ok = ready_response.status_code == 200
        ready_detail = ready_response.text.strip()
    except httpx.HTTPError as error:  # диагностический путь: сбой — это статус
        ready_ok = False
        ready_detail = f"connection error: {error}"

    metrics_text: str | None = None
    metrics_detail = ""
    try:
        metrics_response = client.get(f"{base_url}/metrics")
        if metrics_response.status_code == 200:
            metrics_text = metrics_response.text
        else:
            metrics_detail = f"HTTP {metrics_response.status_code}"
    except httpx.HTTPError as error:  # диагностический путь: сбой — это статус
        metrics_detail = f"connection error: {error}"

    if metrics_text is None:
        return ProbeResult(
            ready_ok=ready_ok,
            ready_detail=ready_detail,
            metrics_ok=False,
            metrics_detail=metrics_detail,
            server_error_total=None,
            staff_login_rate_limited_total=None,
            staff_login_rejected_total=None,
            worker_heartbeat_age_seconds=None,
            outbox_pending_events=None,
            llm_budget_usage=[],
            llm_call_outcomes=[],
            mentor_outcomes=None,
            mentor_turn_failures=None,
            escalation_failures=None,
            unaddressed_escalations=None,
            forgotten_requests=None,
            guest_text_ages=None,
            backup=backup,
            disk=disk,
            offsite=offsite,
            raid=raid,
            guest_door_rejections=None,
        )
    return probe_from_metrics(
        metrics_text,
        ready_ok=ready_ok,
        ready_detail=ready_detail,
        backup=backup,
        disk=disk,
        offsite=offsite,
        raid=raid,
    )


def probe_from_metrics(
    metrics_text: str,
    *,
    ready_ok: bool,
    ready_detail: str,
    backup: BackupProbe | None,
    disk: DiskProbe | None,
    offsite: OffsiteProbe | None,
    raid: RaidProbe | None,
) -> ProbeResult:
    """Снимок опроса по ответу /metrics (200): его же разбирает учебная тревога сыгранного
    гостя (spec 0090 §6), чтобы проверять теми же правилами, что живой алертер."""
    return ProbeResult(
        ready_ok=ready_ok,
        ready_detail=ready_detail,
        metrics_ok=True,
        metrics_detail="",
        server_error_total=sum_server_errors(metrics_text),
        staff_login_rate_limited_total=read_login_rate_limited(metrics_text),
        staff_login_rejected_total=read_login_rejected(metrics_text),
        worker_heartbeat_age_seconds=read_gauge(metrics_text, "worker_heartbeat_age_seconds"),
        outbox_pending_events=read_gauge(metrics_text, "outbox_pending_events"),
        llm_budget_usage=read_llm_budget_usage(metrics_text),
        llm_call_outcomes=read_llm_call_outcomes(metrics_text),
        mentor_outcomes=read_mentor_outcomes(metrics_text),
        mentor_turn_failures=read_mentor_turn_failures(metrics_text),
        escalation_failures=read_escalation_failures(metrics_text),
        unaddressed_escalations=read_unaddressed_escalations(metrics_text),
        forgotten_requests=read_forgotten_requests(metrics_text),
        guest_text_ages=read_guest_text_ages(metrics_text),
        backup=backup,
        disk=disk,
        offsite=offsite,
        raid=raid,
        guest_door_rejections=read_guest_door_rejections(metrics_text),
    )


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
