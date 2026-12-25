"""Ящик отдела для адаптера `imap_smtp` — завести, проверить, показать, убрать (#1523).

Запуск суперадмином на сервере, внутри контейнера `app`, БЕЗ `-T`: без терминала getpass
не гасит эхо (как `superadmin`).

    python -m hospitality.tools.mailbox_account set <код-отеля> sales@отель.kz \\
        --imap-host imap.отель.kz --smtp-host smtp.отель.kz --username sales@отель.kz
    python -m hospitality.tools.mailbox_account check <код-отеля> sales@отель.kz
    python -m hospitality.tools.mailbox_account list <код-отеля>
    python -m hospitality.tools.mailbox_account remove <код-отеля> sales@отель.kz

Пароль ящика спрашивается дважды без эха: в аргументах и истории shell его нет, в базе он —
шифртекстом (`FILE_ENCRYPTION_KEY`). Порты по умолчанию — 993 и 465 (`ssl`), с `starttls` —
143 и 587. В раздел идут письма, пришедшие с кануна заведения ящика; другой день — `--since`
(повторный `set` без него дату не меняет, уже прочитанное назад не отматывает). `check` входит
в IMAP и SMTP, считает письма во «Входящих» — все и те, что пойдут в раздел, — ищет
«Отправленные» и письма не шлёт. Адрес ящика — тот же, что в `TenantConfig.sales.mailboxes`
отдела или в `prearrival.mailbox` (ящик ресепшена, только отправка — spec 0101 §6): иначе ящиком
никто не пользуется, и команда об этом предупреждает.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import ssl
import sys
import uuid
from datetime import date
from typing import Final

from pydantic import ValidationError
from sqlalchemy import select

from hospitality.integrations.mailbox.imap_smtp import (
    MailboxAccountSettings,
    imap,
    list_accounts,
    load_account,
    remove_account,
    save_account,
    smtp,
)
from hospitality.integrations.mailbox.imap_smtp.adapter import DEFAULT_TIMEOUT_SECONDS
from hospitality.integrations.mailbox.imap_smtp.imap import MailboxAccessError
from hospitality.platform.config import load_tenant_config
from hospitality.platform.models import Tenant
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import configure_logging, get_logger
from hospitality.shared.ports.mailbox import normalize_address

logger = get_logger(module=__name__)

DEFAULT_PORTS: Final = {
    "imap": {"ssl": 993, "starttls": 143},
    "smtp": {"ssl": 465, "starttls": 587},
}
REASONS: Final = {
    "unreachable": "сервер не отвечает или закрыл соединение",
    "timeout": "сервер не ответил вовремя",
    "tls": "TLS не сложился: сертификат сервера не подтверждён или STARTTLS нет",
    "auth": "логин или пароль не подошли",
    "protocol": "сервер ответил не по протоколу",
    "sent_folder": "папка «Отправленные» не найдена — задайте её --sent-folder",
    "not_configured": "ящик не заведён — сначала set",
    "secret": "пароль не расшифровать: FILE_ENCRYPTION_KEY не тот",
}


class MailboxAccountError(Exception):
    """Ошибка ввода оператора: понятный текст вместо трассировки."""


async def tenant_of(slug: str) -> uuid.UUID:
    async with platform_session_scope() as session:
        tenant_id: uuid.UUID | None = await session.scalar(
            select(Tenant.id).where(Tenant.slug == slug)
        )
    if tenant_id is None:
        raise MailboxAccountError(f"Отель с кодом {slug!r} не найден.")
    return tenant_id


async def set_account(slug: str, settings: MailboxAccountSettings, password: str) -> list[str]:
    tenant_id = await tenant_of(slug)
    created = await save_account(tenant_id, settings, password)
    logger.info("mailbox_account_saved", tenant_id=str(tenant_id), created=created)
    lines = [f"Ящик {settings.address} {'заведён' if created else 'обновлён'}."]
    for item in await list_accounts(tenant_id):
        if item.address == settings.address and item.read_since is not None:
            lines.append(f"В раздел идут письма, пришедшие с {_day(item.read_since)}.")
    if not await _in_config(tenant_id, settings.address):
        lines.append(
            "Внимание: этого адреса нет в TenantConfig.sales.mailboxes и prearrival.mailbox — "
            "воркер им не пользуется."
        )
    lines.append("Дальше — check: вход в IMAP и SMTP без отправки письма.")
    return lines


async def check_account(
    slug: str, address: str, *, context: ssl.SSLContext | None = None
) -> tuple[bool, list[str]]:
    """Вход в IMAP и SMTP ящика; письмо не шлётся. Вернуть «всё ли в порядке» и строки."""
    tenant_id = await tenant_of(slug)
    try:
        account = await load_account(tenant_id, address)
    except AppError:
        return False, [f"IMAP: нет — {REASONS['secret']}."]
    if account is None:
        return False, [f"IMAP: нет — {REASONS['not_configured']}."]
    tls = context or ssl.create_default_context()
    lines: list[str] = []
    healthy = True
    try:
        inbox = await asyncio.to_thread(
            imap.probe, account, context=tls, timeout=DEFAULT_TIMEOUT_SECONDS
        )
    except MailboxAccessError as failure:
        healthy = False
        lines.append(f"IMAP: нет — {REASONS.get(failure.reason, failure.reason)}.")
    else:
        since = account.settings.read_since
        lines.append(
            f"IMAP: да, во «Входящих» писем: {inbox.letters}, из них в раздел пойдут "
            f"(пришли с {_day(since) if since else '?'}): {inbox.fresh}."
        )
        if inbox.sent_folder is None:
            healthy = False
            lines.append(f"«Отправленные»: нет — {REASONS['sent_folder']}.")
        else:
            lines.append(f"«Отправленные»: {imap.imap_utf7_decode(inbox.sent_folder)}.")
    try:
        await asyncio.to_thread(smtp.login, account, context=tls, timeout=DEFAULT_TIMEOUT_SECONDS)
    except MailboxAccessError as failure:
        healthy = False
        lines.append(f"SMTP: нет — {REASONS.get(failure.reason, failure.reason)}.")
    else:
        lines.append("SMTP: да, вход прошёл; письмо не отправлялось.")
    logger.info("mailbox_account_checked", tenant_id=str(tenant_id), healthy=healthy)
    return healthy, lines


async def show_accounts(slug: str) -> list[str]:
    accounts = await list_accounts(await tenant_of(slug))
    if not accounts:
        return ["Ящиков нет."]
    return [
        f"{item.address}: IMAP {item.imap.host}:{item.imap.port} {item.imap.security}, "
        f"SMTP {item.smtp.host}:{item.smtp.port} {item.smtp.security}, логин {item.username}, "
        f"копия в «Отправленные» — {'да' if item.save_to_sent else 'нет'}"
        + (f", папка {item.sent_folder}" if item.sent_folder else "")
        + (f", письма с {_day(item.read_since)}" if item.read_since else "")
        for item in accounts
    ]


async def drop_account(slug: str, address: str) -> list[str]:
    tenant_id = await tenant_of(slug)
    removed = await remove_account(tenant_id, address)
    logger.info("mailbox_account_removed", tenant_id=str(tenant_id), removed=removed)
    return [f"Ящик {normalize_address(address)} {'убран' if removed else 'и не был заведён'}."]


def _day(value: date) -> str:
    return value.strftime("%d.%m.%Y")


async def _in_config(tenant_id: uuid.UUID, address: str) -> bool:
    try:
        async with platform_session_scope() as session:
            config = await load_tenant_config(session, tenant_id)
    except AppError:
        return False
    return address == config.prearrival.mailbox or any(
        box.address == address for box in config.sales.mailboxes
    )


def _read_password() -> str:
    password = getpass.getpass("Пароль ящика: ")
    if not password or password != getpass.getpass("Пароль ещё раз: "):
        raise MailboxAccountError("Пароли пусты или не совпали — запустите команду заново.")
    return password


def settings_from(args: argparse.Namespace) -> MailboxAccountSettings:
    try:
        return MailboxAccountSettings.model_validate(
            {
                "address": args.address,
                "imap": {
                    "host": args.imap_host,
                    "port": args.imap_port or DEFAULT_PORTS["imap"][args.imap_security],
                    "security": args.imap_security,
                },
                "smtp": {
                    "host": args.smtp_host,
                    "port": args.smtp_port or DEFAULT_PORTS["smtp"][args.smtp_security],
                    "security": args.smtp_security,
                },
                "username": args.username,
                "save_to_sent": not args.no_save_to_sent,
                "sent_folder": args.sent_folder,
                "read_since": args.since,
            }
        )
    except (ValidationError, ValueError) as error:
        raise MailboxAccountError(f"Параметры ящика не годятся: {error}") from None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m hospitality.tools.mailbox_account",
        description="Ящик отдела для адаптера imap_smtp (spec 0100 §3, #1523).",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    put = commands.add_parser("set", help="Завести ящик или заменить серверы и пароль.")
    check = commands.add_parser("check", help="Войти в IMAP и SMTP, письмо не слать.")
    show = commands.add_parser("list", help="Ящики отеля без паролей.")
    drop = commands.add_parser("remove", help="Убрать ящик отеля.")
    for command in (put, check, show, drop):
        command.add_argument("tenant_slug", help="Код отеля (slug).")
    for command in (put, check, drop):
        command.add_argument("address", help="Адрес ящика, как в sales.mailboxes отдела.")
    for kind in ("imap", "smtp"):
        put.add_argument(f"--{kind}-host", required=True)
        put.add_argument(f"--{kind}-port", type=int, default=None)
        put.add_argument(f"--{kind}-security", choices=("ssl", "starttls"), default="ssl")
    put.add_argument("--username", required=True, help="Логин ящика (обычно его адрес).")
    put.add_argument(
        "--no-save-to-sent",
        action="store_true",
        help="Сервер сам кладёт отправленное в «Отправленные» (Gmail, Microsoft 365).",
    )
    put.add_argument("--sent-folder", default=None, help="Имя папки «Отправленные», если не та.")
    put.add_argument(
        "--since",
        type=date.fromisoformat,
        default=None,
        metavar="ГГГГ-ММ-ДД",
        help="Читать письма, пришедшие с этого дня; без него — с кануна заведения ящика.",
    )
    return parser


async def _run(args: argparse.Namespace) -> tuple[bool, list[str]]:
    if args.command == "set":
        settings = settings_from(args)
        return True, await set_account(args.tenant_slug, settings, _read_password())
    if args.command == "check":
        return await check_account(args.tenant_slug, args.address)
    if args.command == "list":
        return True, await show_accounts(args.tenant_slug)
    return True, await drop_account(args.tenant_slug, args.address)


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI; возвращает код возврата процесса."""
    configure_logging(get_settings().log_level)
    args = _build_parser().parse_args(argv)
    try:
        healthy, lines = asyncio.run(_run(args))
    except MailboxAccountError as error:
        print(str(error), file=sys.stderr)
        return 1
    except AppError as error:
        print(f"{error.message} ({error.code}, docs/runbooks/errors.md)", file=sys.stderr)
        return 1
    for line in lines:
        print(line)
    return 0 if healthy else 1


if __name__ == "__main__":  # pragma: no cover — точка входа; логика покрыта тестами
    raise SystemExit(main())
