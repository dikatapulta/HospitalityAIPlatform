"""«Стереть данные человека» в «Продажах» — команда суперадмина на сервере (spec 0108 §5,
рунбук `docs/runbooks/subject-requests.md` §3.8).

    python -m hospitality.tools.sales_erase_person --tenant-slug <код> --email <почта>
    python -m hospitality.tools.sales_erase_person --tenant-slug <код> --email <почта> --confirm 3

Без `--confirm` команда только показывает найденное: контакты с клиентом, частных заказчиков,
поступления, где человек — плательщик, письма с его адресом, ручные задачи, в тексте которых
он назван, и число запросов. Ключи поиска — `--email`, `--phone`, `--name`, `--iin`.
С `--confirm N` обезличивает, если найдено ровно N записей — то, что суперадмин видел; иначе
ERR-SALES-002 и ничего не тронуто. Найденное — ПД: печатается в
терминал, в лог не пишется (в логе — только счётчики).
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid

from sqlalchemy import select

from hospitality.modules.sales import api as sales_api
from hospitality.platform.models import Tenant
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import configure_logging
from hospitality.shared.tenancy import tenant_context


class EraseError(Exception):
    """Ожидаемый отказ команды — текст для суперадмина без трассировки."""


async def _tenant_id(tenant_slug: str) -> uuid.UUID:
    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == tenant_slug))
    if tenant_id is None:
        raise EraseError(f"Отель с кодом {tenant_slug!r} не найден.")
    return tenant_id


def _describe(found: sales_api.PersonMatches) -> list[str]:
    lines = [f"Найдено записей: {found.total}."]
    for contact in found.contacts:
        lines.append(
            f"  контакт {contact.full_name} — {contact.client_name}; "
            f"почта {contact.email or '—'}, телефон {contact.phone or '—'}"
        )
    for client in found.clients:
        lines.append(f"  частный заказчик {client.name}")
    for receipt in found.receipts:
        lines.append(
            f"  поступление от {receipt.received_on:%d.%m.%Y} на {receipt.amount} — "
            f"плательщик {receipt.payer_name or '—'}"
        )
    for message in found.messages:
        where = "во «Входящих»" if message.inquiry_id is None else "в запросе"
        way = "входящее от" if message.direction.value == "in" else "исходящее от"
        lines.append(
            f"  письмо {message.occurred_at:%d.%m.%Y} {where}, {way} "
            f"{message.from_address or 'ящика отдела'}"
        )
    for task in found.tasks:
        lines.append(f"  задача «{task.text}»")
    for row in found.guest_rows:
        lines.append(
            f"  гость {row.full_name} — список П-{row.inquiry_number}, версия {row.version}"
        )
    for note in found.notes:
        lines.append(
            f"  запись разговора {note.happened_at:%d.%m.%Y}"
            + (f" — с кем: {note.with_whom}" if note.with_whom else "")
        )
    lines.append(
        f"Запросов частных заказчиков, чья лента будет обезличена: {len(found.inquiry_ids)}."
    )
    return lines


async def _run(args: argparse.Namespace) -> list[str]:
    query = sales_api.PersonQuery(email=args.email, phone=args.phone, name=args.name, iin=args.iin)
    with tenant_context(await _tenant_id(args.tenant_slug)):
        if args.confirm is None:
            found = await sales_api.find_person(query)
            return [
                *_describe(found),
                f"Обезличить: та же команда с --confirm {found.total}.",
            ]
        done = await sales_api.erase_person(query, confirm=args.confirm)
    return [
        f"Удалено контактов: {done.contacts_deleted}; обезличено частных заказчиков: "
        f"{done.clients_anonymized}, запросов: {done.inquiries_anonymized}, "
        f"поступлений: {done.receipts_anonymized}, писем: {done.messages_anonymized}, "
        f"текстов задач: {done.tasks_scrubbed}, "
        f"строк списков гостей: {done.guest_rows_anonymized}, "
        f"записей разговоров: {done.notes_anonymized}."
    ]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--tenant-slug", required=True)
    parser.add_argument("--email")
    parser.add_argument("--phone")
    parser.add_argument("--name")
    parser.add_argument("--iin")
    parser.add_argument("--confirm", type=int)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI; возвращает код возврата процесса."""
    configure_logging(get_settings().log_level)
    args = _build_parser().parse_args(argv)
    try:
        lines = asyncio.run(_run(args))
    except EraseError as error:
        print(str(error), file=sys.stderr)
        return 1
    except ValueError as error:  # пустой запрос или короткий телефон — до базы
        print(f"Запрос не принят: {error}", file=sys.stderr)
        return 1
    except AppError as error:
        print(f"{error.message} ({error.code}, docs/runbooks/errors.md)", file=sys.stderr)
        return 1
    for line in lines:
        print(line)
    return 0


if __name__ == "__main__":  # pragma: no cover — точка входа; логика покрыта тестами
    raise SystemExit(main())
