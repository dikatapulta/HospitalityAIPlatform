"""Часть проверки в контейнере алертера (#1754): цикл, тракт алертов и бэкапы.

Из контейнера `app` этого не видно: каталог бэкапов смонтирован только алертеру (только
чтение), а цикл живёт в его процессе. Поэтому вторая команда рунбука идёт в контейнере
`alerter` тем же образом. Модуль лёгкий намеренно — предел памяти контейнера 256 МБ, и
приложение сюда не тянется: только настройки, httpx и пробы самого алертера.

Делом: бот алертов спрашивает свой чат (`getChat` — без сообщения), алертер запрашивает
`/health/ready` и `/metrics` приложения, как каждым кругом, возраст отметки круга
(`ALERT_CYCLE_MARKER_PATH`) и свежайшего бэкапа читается с диска. Пульс наружу не шлётся:
его шлёт сам цикл, а живость цикла видна по отметке.
"""

from __future__ import annotations

import os
import time
from typing import Final

import httpx

from hospitality.shared.config import Settings
from hospitality.tools.alerter_backup import probe_backups
from hospitality.tools.alerter_offsite import probe_offsite_copy
from hospitality.tools.release_check_table import Line, fail, guarded, off, ok

ALERTS: Final = "Алерты в Telegram"
CYCLE: Final = "Цикл алертера"
HEARTBEAT: Final = "Пульс алертера наружу"
TARGET: Final = "Алертер видит приложение"
BACKUP: Final = "Резервная копия"
OFFSITE: Final = "Копия вне сервера"

_HTTP_TIMEOUT_SECONDS: Final = 10.0
# Круг — опрос приложения (несколько запросов с таймаутом 5 с) и сон опроса; три круга без
# отметки — цикл стоит.
_CYCLE_OVERHEAD_SECONDS: Final = 30.0
_CYCLES_WITHOUT_MARK: Final = 3


async def alerts_line(settings: Settings, client: httpx.AsyncClient) -> Line:
    token, chat = settings.telegram_alert_bot_token, settings.telegram_alert_chat_id
    if not token and not chat:
        return off(
            ALERTS,
            "TELEGRAM_ALERT_BOT_TOKEN и TELEGRAM_ALERT_CHAT_ID не заданы — о поломке никто "
            "не узнает (secrets.md)",
        )
    if not (token and chat):
        return fail(ALERTS, "задана одна из пары TELEGRAM_ALERT_* — алертер не стартует")
    response = await client.get(
        f"{settings.telegram_api_base_url}/bot{token}/getChat", params={"chat_id": chat}
    )
    if response.status_code != 200:
        return fail(
            ALERTS,
            f"Telegram ответил {response.status_code} — бот не видит чат алертов: "
            "токен или TELEGRAM_ALERT_CHAT_ID (alerts.md)",
        )
    return ok(ALERTS, "бот видит чат алертов (getChat, без сообщения)")


def cycle_line(settings: Settings, now: float) -> Line:
    if not (settings.telegram_alert_bot_token and settings.telegram_alert_chat_id):
        return off(CYCLE, "алерты выключены — алертер не опрашивает приложение")
    path = settings.alert_cycle_marker_path
    if not path:
        return fail(
            CYCLE,
            "ALERT_CYCLE_MARKER_PATH пуст — compose-файл старше #1754: шаг 1 «Обновить копию»",
        )
    try:
        age = max(0.0, now - os.stat(path).st_mtime)
    except FileNotFoundError:
        return fail(
            CYCLE,
            "круг ни разу не отметился — алертер поднялся только что? повторить через минуту; "
            "иначе docker compose logs alerter",
        )
    interval = settings.alert_poll_interval_seconds
    limit = _CYCLES_WITHOUT_MARK * (interval + _CYCLE_OVERHEAD_SECONDS)
    if age > limit:
        return fail(
            CYCLE,
            f"последний круг {age:.0f} с назад, круг — каждые {interval:.0f} с — цикл стоит: "
            "docker compose logs alerter",
        )
    return ok(CYCLE, f"последний круг {age:.0f} с назад")


def heartbeat_line(settings: Settings) -> Line:
    if settings.alert_heartbeat_url:
        return ok(HEARTBEAT, "адрес задан — пульс уходит из того же цикла")
    return off(
        HEARTBEAT,
        "ALERT_HEARTBEAT_URL не задан — смерть алертера никто не заметит (alerts.md, "
        "«Сторож сторожа»)",
    )


async def target_line(settings: Settings, client: httpx.AsyncClient) -> Line:
    base = settings.alert_target_base_url.rstrip("/")
    bad = []
    for path in ("/health/ready", "/metrics"):
        try:
            code = str((await client.get(f"{base}{path}")).status_code)
        except httpx.HTTPError as exc:
            code = type(exc).__name__
        if code != "200":
            bad.append(f"{path} → {code}")
    if bad:
        return fail(TARGET, f"{'; '.join(bad)} — алерты слепы: docker compose ps app (alerts.md)")
    return ok(TARGET, "/health/ready и /metrics отвечают 200")


def backup_line(settings: Settings, now: float) -> Line:
    probe = probe_backups(settings.alert_backup_dir, now=now)
    if probe is None:
        return off(BACKUP, "ALERT_BACKUP_DIR не задан")
    if not probe.readable:
        return fail(BACKUP, f"каталог бэкапов не читается ({probe.error}) — права, backup.sh")
    if probe.latest_age_seconds is None:
        return fail(BACKUP, "ночного бэкапа нет — cron backup.sh (pilot-copy.md, «Ночной бэкап»)")
    hours = probe.latest_age_seconds / 3600
    limit = settings.alert_backup_max_age_hours
    if hours > limit:
        return fail(
            BACKUP,
            f"последний {hours:.0f} ч назад, порог {limit:.0f} ч — cron backup.sh "
            "(pilot-copy.md, «Ночной бэкап»)",
        )
    return ok(BACKUP, f"последний {hours:.1f} ч назад")


def offsite_line(settings: Settings, now: float) -> Line:
    limit = settings.alert_offsite_backup_max_age_hours
    if not limit:
        return off(OFFSITE, "ALERT_OFFSITE_BACKUP_MAX_AGE_HOURS=0")
    probe = probe_offsite_copy(settings.alert_backup_dir, now=now)
    if probe is None:
        return fail(OFFSITE, "каталог бэкапов не читается — права, backup.sh")
    if probe.age_seconds is None:
        return fail(OFFSITE, "метки копии вне сервера нет — pilot-copy.md, «Копия вне сервера»")
    hours = probe.age_seconds / 3600
    if hours > limit:
        return fail(
            OFFSITE,
            f"последняя {hours:.0f} ч назад, порог {limit:.0f} ч — pilot-copy.md, "
            "«Копия вне сервера»",
        )
    return ok(OFFSITE, f"последняя {hours:.1f} ч назад")


async def run_alerter_checks(
    settings: Settings,
    *,
    now: float | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[Line]:
    moment = time.time() if now is None else now
    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_SECONDS, transport=transport) as client:
        lines = await guarded(ALERTS, alerts_line(settings, client))
        lines.append(cycle_line(settings, moment))
        lines.append(heartbeat_line(settings))
        lines += await guarded(TARGET, target_line(settings, client))
    lines.append(backup_line(settings, moment))
    lines.append(offsite_line(settings, moment))
    return lines
