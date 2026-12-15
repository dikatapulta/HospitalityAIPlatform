"""Зеркало дисков сервера неполное — линия алертера (issue #1473, ERR-OPS-026).

Сервер отеля стоит на программном зеркале RAID1 из двух SSD (``md0`` — ``/boot``,
``md1`` — всё остальное; docs/runbooks/hotel-server.md, шаг 2.0.4). Отказ одного диска
сервер переживает молча: ``mdadm`` пишет письмо пользователю ``root``, а почты на
машине нет. Первый отказ без сигнала превращает зеркало в один диск, и отказ второго
останавливает гостевой чат до восстановления из бэкапа. Эта линия говорит о первом.

Состояние зеркал ядро отдаёт файлом ``/proc/mdstat``. Он не принадлежит ни одному
пространству имён контейнера, и docker его не маскирует: алертер в контейнере читает
тот же файл, что хост, без монтирований и прав. Путь задаёт ``ALERT_RAID_MDSTAT_PATH``
(в staging-стеке — ``/proc/mdstat``); пусто — линия выключена (dev, CI).

Неполное — у массива работает меньше дисков, чем положено (``[2/1] [U_]``): диск
выпал или на новый диск идёт восстановление; ✅ — когда все массивы снова полные.
Плановая проверка ``checkarray`` и ``resync`` после сбоя питания идут на полном
массиве (``[2/2] [UU]``) — это не алерт. Файла нет (ядро без md, staging без
зеркала) или в нём ни одного массива — «не знаю»: линия молчит и состояния не
меняет — работающий сервер свои массивы не теряет, и ✅ из пустого файла был бы
неправдой.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from hospitality.shared.alerting import format_alert

# Код каталога (docs/runbooks/errors.md, R-8).
ERR_RAID_DEGRADED = "ERR-OPS-026"

# «md1 : active raid1 sdb3[1](F) sda3[0]» — заголовок массива.
_ARRAY_HEADER = re.compile(r"^(\S+) : ")
# «77920256 blocks super 1.2 [2/1] [U_]» — дисков положено / работает и карта.
_MEMBERS = re.compile(r"\[(\d+)/(\d+)\] \[([U_]+)\]")
# «[=>....]  recovery =  8.5% (…)» — восстановление на новый диск.
_RECOVERY = re.compile(r"recovery\s*=\s*([\d.]+)%")


@dataclass(frozen=True)
class MdArray:
    """Один массив из ``/proc/mdstat``; ``recovery_percent`` — None, если не восстанавливается."""

    name: str
    expected: int
    working: int
    status: str
    recovery_percent: float | None = None

    @property
    def degraded(self) -> bool:
        return self.working < self.expected


def parse_mdstat(text: str) -> tuple[MdArray, ...]:
    """Массивы с картой дисков; без неё (``inactive``, ``raid0``) — пропуск: зеркала там нет."""
    blocks: list[tuple[str, list[str]]] = []
    for line in text.splitlines():
        header = _ARRAY_HEADER.match(line)
        if header and header.group(1) != "Personalities":
            blocks.append((header.group(1), [line]))
        elif blocks:
            blocks[-1][1].append(line)
    arrays: list[MdArray] = []
    for name, lines in blocks:
        body = "\n".join(lines)
        members = _MEMBERS.search(body)
        if members is None:
            continue
        recovery = _RECOVERY.search(body)
        arrays.append(
            MdArray(
                name=name,
                expected=int(members.group(1)),
                working=int(members.group(2)),
                status=members.group(3),
                recovery_percent=float(recovery.group(1)) if recovery else None,
            )
        )
    return tuple(arrays)


@dataclass(frozen=True)
class RaidProbe:
    """Массивы сервера на момент опроса; пустым не бывает — тогда ``probe_raid`` даёт None."""

    arrays: tuple[MdArray, ...]

    @property
    def degraded(self) -> tuple[MdArray, ...]:
        return tuple(array for array in self.arrays if array.degraded)


def probe_raid(path: str) -> RaidProbe | None:
    """Снимок ``/proc/mdstat``; None — линия выключена или «не знаю».

    Ошибку watchdog не поднимает — он не имеет права падать из-за того, о чём должен
    доложить.
    """
    if not path:
        return None
    try:
        with open(path, encoding="utf-8", errors="replace") as mdstat:
            arrays = parse_mdstat(mdstat.read())
    except OSError:
        return None
    return RaidProbe(arrays=arrays) if arrays else None


def _describe(array: MdArray) -> str:
    """«md1 — дисков работает 1 из 2 [U_], идёт восстановление 37%»."""
    text = f"{array.name} — дисков работает {array.working} из {array.expected} [{array.status}]"
    if array.recovery_percent is not None:
        text += f", идёт восстановление {array.recovery_percent:.0f}%"
    return text


@dataclass
class RaidLine:
    """Машина линии ERR-OPS-026 — чистая логика, без I/O."""

    alert_active: bool = False

    def evaluate(self, raid: RaidProbe | None, *, environment: str, runbook_url: str) -> list[str]:
        """Сообщение, если зеркало стало неполным или снова полным с прошлого опроса."""
        if raid is None:
            return []
        degraded = raid.degraded
        if bool(degraded) == self.alert_active:
            return []
        self.alert_active = bool(degraded)
        if degraded:
            title = "диск сервера выпал из зеркала"
            detail = (
                f"{'; '.join(_describe(array) for array in degraded)}. Сервер держится "
                "на одном диске: откажет и он — гостевой чат встанет, а записанное после "
                "ночного бэкапа пропадёт. Какой диск и как заменить — по ссылке ниже"
            )
            emoji = "🔴"
        else:
            title = "зеркало дисков сервера снова полное"
            names = ", ".join(array.name for array in raid.arrays)
            detail = f"{names} — все диски на месте"
            emoji = "✅"
        return [
            format_alert(
                error_code=ERR_RAID_DEGRADED,
                title=title,
                detail=detail,
                environment=environment,
                runbook_url=runbook_url,
                emoji=emoji,
            )
        ]
