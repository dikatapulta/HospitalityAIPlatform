"""Отказ от писем до заезда по обращению гостя (spec 0101 §7).

Запуск на сервере, внутри контейнера `app`, без `-T` (адрес спрашивается с клавиатуры):

    python -m hospitality.tools.arrival_optout add <код-отеля>
    python -m hospitality.tools.arrival_optout remove <код-отеля>

`add` — гость попросил на ресепшене не присылать писем; `remove` — гость просит удалить его
отказ (в базе только HMAC адреса, запросом SQL его не найти). Адрес — не аргументом: иначе
он остался бы в истории shell. В лог адрес не пишется. Процедура —
`docs/runbooks/subject-requests.md`, 3.9.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid

from sqlalchemy import select

from hospitality.modules.prearrival import api as prearrival_api
from hospitality.platform.models import Tenant
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import configure_logging, get_logger
from hospitality.shared.tenancy import tenant_context

logger = get_logger(module=__name__)


class ArrivalOptoutError(Exception):
    """Ошибка ввода оператора: понятный текст вместо трассировки."""


async def change_optout(command: str, tenant_slug: str, address: str) -> str:
    """Записать или удалить отказ; вернуть строку оператору."""
    async with platform_session_scope() as session:
        tenant_id: uuid.UUID | None = await session.scalar(
            select(Tenant.id).where(Tenant.slug == tenant_slug)
        )
    if tenant_id is None:
        raise ArrivalOptoutError(f"Отель с кодом {tenant_slug!r} не найден.")
    try:
        with tenant_context(tenant_id):
            if command == "add":
                changed = await prearrival_api.add_letter_optout(address)
                text = "Отказ записан." if changed else "Отказ уже был записан."
            else:
                changed = await prearrival_api.remove_letter_optout(address)
                text = "Отказ удалён." if changed else "Отказа с этим адресом нет."
    except ValueError:
        raise ArrivalOptoutError("Это не адрес почты — запустите команду заново.") from None
    except AppError as error:
        raise ArrivalOptoutError(
            f"Ключа шифрования на контуре нет или он негоден ({error.code})."
        ) from None
    logger.info(
        "arrival_optout_changed", tenant_id=str(tenant_id), command=command, changed=changed
    )
    return text


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI; возвращает код возврата процесса."""
    configure_logging(get_settings().log_level)
    parser = argparse.ArgumentParser(
        prog="python -m hospitality.tools.arrival_optout",
        description="Отказ гостя от писем до заезда: записать или удалить.",
    )
    parser.add_argument("command", choices=("add", "remove"), help="Записать или удалить отказ.")
    parser.add_argument("tenant_slug", help="Код отеля (slug).")
    args = parser.parse_args(argv)
    try:
        print(asyncio.run(change_optout(args.command, args.tenant_slug, input("Адрес почты: "))))
    except ArrivalOptoutError as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover — точка входа; логика покрыта тестами
    raise SystemExit(main())
