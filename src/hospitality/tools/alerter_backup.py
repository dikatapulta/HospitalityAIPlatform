"""Свежего ночного бэкапа нет — линия алертера (issue #106, ERR-OPS-008).

Единственная линия, которая читает не ``/metrics``, а каталог ``ALERT_BACKUP_DIR``
(в staging-стеке — каталог хоста, смонтированный только для чтения): возраст
свежайшего ночного дампа. Старше ``ALERT_BACKUP_MAX_AGE_HOURS``, каталог пуст или не
читается — алерт состояния: одно сообщение на вход и ✅ на выход. С fail-closed
шифрованием (issue #81) бэкап не создаётся вовсе, если на сервере нет ключа age или
самого бинарника, и до issue #106 узнать об этом было неоткуда до дня аварии.

Правило «не знаю» здесь обратное линиям по метрикам: нечитаемый каталог — тоже
алерт. У метрик молчание оправдано тем, что недоступное приложение уже покрыто
ERR-OPS-001; нечитаемый каталог бэкапов не покрыт ничем — молчащий watchdog и есть
режим отказа #106.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from fnmatch import fnmatch

from hospitality.shared.alerting import format_alert
from hospitality.tools.alerter_app import humanize_seconds

# Код каталога (docs/runbooks/errors.md, R-8).
ERR_BACKUP_STALE = "ERR-OPS-008"

# Имена файлов ночного бэкапа; формат задаёт `ops/backup/backup.sh` (метка по
# умолчанию — `hospitality`), он же владелец этого факта. Маска намеренно узкая:
# в том же каталоге лежат снимки перед миграцией `pre-migrate-*` (issue #135), и
# считать их бэкапом нельзя — тогда умерший ночной cron маскировался бы снимками
# деплоя (решение PR #284, docs/runbooks/restore.md), то есть ровно той тишиной,
# ради которой заведена issue #106.
_BACKUP_FILE_GLOB = "hospitality-*.dump.age"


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


@dataclass
class BackupLine:
    """Машина линии ERR-OPS-008 — чистая логика, без I/O."""

    max_age_seconds: float
    alert_active: bool = False

    def evaluate(
        self, backup: BackupProbe | None, *, environment: str, runbook_url: str
    ) -> list[str]:
        """Сообщение на вход в проблему и ✅ на выход; None — линия выключена."""
        if backup is None:
            return []  # ALERT_BACKUP_DIR пуст — линия выключена (dev, CI)
        problem = _backup_problem(backup, max_age_seconds=self.max_age_seconds)
        if problem is None:
            if not self.alert_active:
                return []
            self.alert_active = False
            # `problem is None` уже значит «каталог прочитан и дамп в нём есть»;
            # `or 0.0` стоит ради mypy, недостижимой ветки за ним нет.
            age = humanize_seconds(backup.latest_age_seconds or 0.0)
            threshold = humanize_seconds(self.max_age_seconds)
            return [
                format_alert(
                    error_code=ERR_BACKUP_STALE,
                    title="свежий бэкап БД на месте",
                    detail=(
                        f"последний {_BACKUP_FILE_GLOB} в {backup.directory} снят "
                        f"{age} назад (порог {threshold})"
                    ),
                    environment=environment,
                    runbook_url=runbook_url,
                    emoji="✅",
                )
            ]
        if self.alert_active:
            return []
        self.alert_active = True
        title, detail = problem
        return [
            format_alert(
                error_code=ERR_BACKUP_STALE,
                title=title,
                detail=detail,
                environment=environment,
                runbook_url=runbook_url,
            )
        ]


def _backup_problem(backup: BackupProbe, *, max_age_seconds: float) -> tuple[str, str] | None:
    """(заголовок, детали) проблемы с бэкапом — или None, если бэкап свежий."""
    threshold = humanize_seconds(max_age_seconds)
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
            f"{humanize_seconds(backup.latest_age_seconds)} назад (порог {threshold}). "
            "Ночной бэкап не идёт — восстанавливать в аварии будет нечего; снимки "
            "деплоя (pre-migrate-*) за бэкап не считаются",
        )
    return None
