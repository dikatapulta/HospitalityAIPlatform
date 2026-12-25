"""Снимок одного опроса алертера: ``/health/ready``, ``/metrics`` и диск (Task 0018, #422).

Сбор снимка — единственный I/O машины алертов (``tools/alerter_monitor.py``): линии
получают готовый ``ProbeResult`` и сети не видят. Что читается с диска (каталог
бэкапов, место, метка копии вне сервера, зеркало дисков), снимает цикл в
``tools/alerter.py`` и передаёт сюда готовым.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from hospitality.tools.alerter_backup import BackupProbe
from hospitality.tools.alerter_disk import DiskProbe
from hospitality.tools.alerter_escalation import FailedEscalations, read_escalation_failures
from hospitality.tools.alerter_guest_door import read_guest_door_rejections
from hospitality.tools.alerter_login import read_login_rate_limited, read_login_rejected
from hospitality.tools.alerter_mentor import MentorOutcomes, read_mentor_outcomes
from hospitality.tools.alerter_mentor_turns import FailureCount, Key, read_mentor_turn_failures
from hospitality.tools.alerter_metrics import (
    TenantBudgetUsage,
    TenantCallOutcomes,
    read_gauge,
    read_llm_budget_usage,
    read_llm_call_outcomes,
    sum_server_errors,
)
from hospitality.tools.alerter_offsite import OffsiteProbe
from hospitality.tools.alerter_operator_login import read_operator_logins
from hospitality.tools.alerter_prearrival import read_form_overdue
from hospitality.tools.alerter_raid import RaidProbe
from hospitality.tools.alerter_retention import read_guest_text_ages
from hospitality.tools.alerter_unaddressed import SeriesKey, read_unaddressed_escalations
from hospitality.tools.alerter_unclaimed import ForgottenRequests, read_forgotten_requests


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
    # Входы оператора платформы по исходу (spec 0097 §2); None — /metrics недоступен,
    # исход без серии — ноль (tools/alerter_operator_login.py).
    operator_logins: dict[str, float] | None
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
    # Просрочка нестёртых анкет до заезда по тенантам (spec 0104 §6) — те же правила.
    prearrival_form_overdue: dict[str, float] | None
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
            operator_logins=None,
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
            prearrival_form_overdue=None,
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
        operator_logins=read_operator_logins(metrics_text),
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
        prearrival_form_overdue=read_form_overdue(metrics_text),
        backup=backup,
        disk=disk,
        offsite=offsite,
        raid=raid,
        guest_door_rejections=read_guest_door_rejections(metrics_text),
    )
