"""Оффбординг отеля — команда оператора на сервере (spec 0113, рунбук
`docs/runbooks/tenant-offboarding.md`). Запуск — в контейнере `app`, как `tools/billing`:

    python -m hospitality.tools.offboard_tenant --tenant-slug <код> export --out <папка>
    python -m hospitality.tools.offboard_tenant --tenant-slug <код> erase
    python -m hospitality.tools.offboard_tenant --tenant-slug <код> erase --execute --out <папка>

`export` — архив операционных данных для отеля (§2.1). `erase` без `--execute` — сухой прогон:
сколько строк в какой таблице и сколько файлов уйдёт, ничего не трогает. С `--execute` команда
показывает то же, спрашивает код отеля и, только если он введён верно, удаляет все данные отеля
необратимо (§2.3), затем кладёт в `--out` черновик письменного подтверждения и печатает его
(§2.4): повторить команду уже нельзя. Ничем, кроме рук оператора, команда не вызывается.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Final

from hospitality.integrations.accounting import build_accounting
from hospitality.integrations.file_storage import build_file_storage
from hospitality.platform.offboarding_inventory import FILE_PURPOSES, HOTEL_TABLE_GROUPS
from hospitality.platform.tenant_offboarding import (
    HotelData,
    HotelErasure,
    HotelRef,
    OffboardingIncompleteError,
    count_hotel_data,
    erase_hotel,
    find_hotel,
)
from hospitality.shared.config import get_settings
from hospitality.shared.db import utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import configure_logging, get_logger
from hospitality.shared.ports.accounting.port import set_accounting
from hospitality.shared.ports.file_storage import set_file_storage
from hospitality.tools.offboard_export import build_export

logger = get_logger(module=__name__)

CONFIRM_PROMPT: Final = "Удаление необратимо. Введите код отеля, чтобы удалить: "
CODE_MISMATCH: Final = "Код не совпал — ничего не удалено."
CONFIRMATION_TEXT: Final = """Черновик. Перед отправкой Отелю: сверьте срок ротации резервных
копий по docs/runbooks/restore.md («Устройство бэкапов», Retention) и копии вне сервера по
docs/runbooks/tenant-offboarding.md, шаг 5; отметьте экспорт, подпишите, этот абзац удалите.

ПОДТВЕРЖДЕНИЕ УДАЛЕНИЯ ДАННЫХ

Отель: {hotel}
Дата удаления: {day} ({time} UTC)

По пункту «Прекращение договора» раздела договора об обработке персональных данных Платформа
подтверждает: {day} с Платформы удалены персональные данные гостей и работников Отеля и все
прочие данные Отеля:

{items}

Резервные копии с этими данными удаляются по мере их плановой ротации — в срок, установленный
тем же пунктом договора; копии, снятые после {day}, данных Отеля не содержат.

Экспорт операционных данных: передан Отелю ____________ / Отель от экспорта отказался
(оставьте нужное).

От Платформы: ____________________ / ____________________ /
Дата: ____________
"""


class OffboardCommandError(Exception):
    """Ожидаемый отказ команды — текст для оператора без трассировки."""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--tenant-slug", required=True, help="код отеля")
    commands = parser.add_subparsers(dest="command", required=True)
    export = commands.add_parser("export", help="архив операционных данных для отеля")
    export.add_argument("--out", type=Path, required=True, help="папка для архива")
    erase = commands.add_parser("erase", help="удаление; без --execute — сухой прогон")
    erase.add_argument("--execute", action="store_true", help="удалить по-настоящему")
    erase.add_argument("--out", type=Path, help="папка для черновика подтверждения")
    return parser


def _out_folder(folder: Path) -> Path:
    """Папка под архив или черновик: создаётся 0700; не пишется — отказ до любых действий."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not os.access(folder, os.W_OK | os.X_OK):
        raise OffboardCommandError(f"В папку {folder} нельзя писать.")
    return folder


def _write(path: Path, content: bytes) -> None:
    path.write_bytes(content)
    path.chmod(0o600)


async def _hotel(slug: str) -> HotelRef:
    hotel = await find_hotel(slug)
    if hotel is None:
        raise OffboardCommandError(f"Отель с кодом {slug!r} не найден.")
    return hotel


def describe(hotel: HotelRef, data: HotelData) -> list[str]:
    """Сухой прогон (§2.2): строки по группам и таблицам, файлы по назначениям, учётки."""
    lines = [f"Отель «{hotel.name}» (код {hotel.slug}).", f"Строк данных: {data.total_rows}."]
    for group, tables in HOTEL_TABLE_GROUPS:
        counted = [(name, data.rows.get(name, 0)) for name in tables]
        total = sum(count for _, count in counted)
        lines.append(f"  {group} — {total}")
        if total:
            lines.append("    " + ", ".join(f"{name}: {count}" for name, count in counted if count))
    lines.append(f"Файлов по описи: {data.total_files}.")
    for purpose, label in FILE_PURPOSES.items():
        if data.files.get(purpose):
            lines.append(f"  {label} — {data.files[purpose]}")
    lines.append(f"Учёток к удалению: {data.accounts_to_delete}.")
    if data.accounts_kept:
        lines.append(
            f"Учёток остаётся: {data.accounts_kept} — суперадмин или работают в другом отеле; "
            "у них уйдёт только доступ к этому."
        )
    return lines


def confirmation_text(hotel: HotelRef, erasure: HotelErasure) -> str:
    """Черновик письменного подтверждения (§2.4): дата и перечень удалённого по группам."""
    data = erasure.before
    items = [f"- {group} — записей: {count}" for group, count in data.by_group() if count]
    if data.total_files:
        files = ", ".join(
            f"{FILE_PURPOSES[purpose]} — {count}" for purpose, count in data.files.items() if count
        )
        items.append(f"- Файлы — {data.total_files}: {files}")
    accounts = f"- Учётные записи работников Отеля — {erasure.accounts_deleted}"
    if data.accounts_kept:
        # И суперадмин, и работник другого отеля: что из двух — письмо не утверждает.
        accounts += (
            f"; ещё у {data.accounts_kept} учётных записей, которыми пользуются и вне Отеля, "
            "удалён доступ к Отелю"
        )
    items.append(accounts)
    moment = erasure.erased_at
    return CONFIRMATION_TEXT.format(
        hotel=hotel.name,
        day=f"{moment:%d.%m.%Y}",
        time=f"{moment:%H:%M}",
        items="\n".join(items),
    )


async def run(args: argparse.Namespace, *, ask: Callable[[str], str] = input) -> list[str]:
    """Исполнить команду; вернуть строки для терминала. `ask` — ввод кода (в тестах — свой)."""
    hotel = await _hotel(args.tenant_slug)
    if args.command == "export":
        folder = _out_folder(args.out)
        exported = await build_export(hotel, now=utc_now())
        path = folder / exported.filename
        _write(path, exported.content)
        return [
            f"Архив: {path}",
            f"Заявок: {exported.requests}; месяцев статистики: {exported.months}; "
            f"табелей: {exported.timesheet_months}.",
            "Архив несёт данные гостей и работников: передать отелю и удалить с сервера "
            "(рунбук, шаг 3).",
        ]
    data = await count_hotel_data(hotel.id)
    lines = describe(hotel, data)
    if not args.execute:
        logger.info(
            "tenant_offboarding_dry_run",
            offboarded_tenant_id=str(hotel.id),
            rows=data.total_rows,
            files=data.total_files,
        )
        return [
            *lines,
            "Сухой прогон: ничего не удалено. Удалить — та же команда с --execute --out <папка>.",
        ]
    if args.out is None:
        raise OffboardCommandError("Для --execute нужна папка --out под черновик подтверждения.")
    folder = _out_folder(args.out)
    for line in lines:
        print(line)
    if ask(CONFIRM_PROMPT).strip() != hotel.slug:
        logger.info("tenant_offboarding_refused", offboarded_tenant_id=str(hotel.id))
        raise OffboardCommandError(CODE_MISMATCH)
    erasure = await erase_hotel(hotel.id)
    letter = confirmation_text(hotel, erasure)
    path = folder / f"{hotel.slug}-подтверждение-{erasure.erased_at:%Y-%m-%d}.txt"
    try:
        _write(path, letter.encode())
        saved = f"Черновик подтверждения: {path}"
    except OSError as error:
        saved = f"Черновик в файл не записан ({error}) — сохраните текст ниже."
    # Отеля уже нет, и второй раз команда черновик не соберёт — он весь и в терминале.
    return [
        f"Удалено: строк {data.total_rows}, объектов хранилища {erasure.objects_deleted}, "
        f"учёток {erasure.accounts_deleted}.",
        saved,
        "",
        letter,
    ]


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI; возвращает код возврата процесса."""
    settings = get_settings()
    configure_logging(settings.log_level)
    set_file_storage(build_file_storage(settings))
    set_accounting(build_accounting())
    args = build_parser().parse_args(argv)
    try:
        lines = asyncio.run(run(args))
    except (OffboardCommandError, OffboardingIncompleteError) as error:
        print(str(error), file=sys.stderr)
        return 1
    except AppError as error:
        print(f"{error.message} ({error.code}, docs/runbooks/errors.md)", file=sys.stderr)
        return 1
    for line in lines:
        print(line)
    return 0


if __name__ == "__main__":  # pragma: no cover — точка входа; логика покрыта тестами
    raise SystemExit(main())
