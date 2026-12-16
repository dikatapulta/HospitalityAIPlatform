"""Учёт подписки отеля — команда оператора (spec 0097 §2.5, ADR-029).

Платформа денег не принимает: команда считает, сколько выставить, а счёт оператор выставляет
сам. Панели оператора ещё нет (#1194) — запуск на сервере, в контейнере `app` (на staging —
префиксом `docker compose -f /opt/hospitality/docker-compose.staging.yml exec app`):

    python -m hospitality.tools.billing plan                     # тарифы отеля
    python -m hospitality.tools.billing plan --from 2027-01 --currency KZT --rooms 40 \\
        --price-per-room 1000 --included-llm-usd 20 --price-per-extra-llm-usd 500
    python -m hospitality.tools.billing usage --month 2026-12    # счётчики, без записи
    python -m hospitality.tools.billing compose --month 2026-12 [--reason "…"]
    python -m hospitality.tools.billing list
    python -m hospitality.tools.billing mark --month 2026-12 --issued [--note "счёт 12"]
    python -m hospitality.tools.billing export --month 2026-12 > statement.csv

`export` из контейнера — с `exec -T`, иначе терминал испортит байты файла. Выключатель
`ENABLE_BILLING_LEDGER` (§2.6): выключен — каждая команда отказывает и ничего не пишет.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid
from datetime import date
from decimal import Decimal

from pydantic import ValidationError
from sqlalchemy import select

from hospitality.modules.billing import api as billing_api
from hospitality.platform.models import Tenant
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import configure_logging
from hospitality.shared.tenancy import tenant_context
from hospitality.tools.billing_usage import collect_usage

DISABLED_MESSAGE = (
    "Учёт подписки выключен (ENABLE_BILLING_LEDGER=false): команда ничего не делает. "
    "Включение — spec 0097 §2.6."
)
_MARKS = {
    "issued": billing_api.StatementMarkKind.ISSUED,
    "paid": billing_api.StatementMarkKind.PAID,
}
_MARK_WORDS = {
    billing_api.StatementMarkKind.ISSUED: "выставлен",
    billing_api.StatementMarkKind.PAID: "оплачен",
}


class BillingCommandError(Exception):
    """Ошибка ввода оператора: понятный текст вместо трассировки (канон `daily_summary`)."""


def parse_month(text: str) -> date:
    """«2026-12» → 1 декабря 2026: месяц ведомости и тарифа — его первое число."""
    year, _, month = text.partition("-")
    try:
        if len(year) != 4 or len(month) != 2:
            raise ValueError(text)
        return date(int(year), int(month), 1)
    except ValueError as error:
        raise BillingCommandError(
            f"Месяц — в виде ГГГГ-ММ, например 2026-12, а не {text!r}."
        ) from error


async def run(args: argparse.Namespace) -> str | bytes:
    """Выполнить команду; вернуть текст оператору или байты файла (`export`).

    Месяц разбирается до обращения к базе: опечатка в нём — отказ без подключения.
    """
    month = parse_month(args.month) if getattr(args, "month", None) else None
    tenant_id, hotel_name = await _tenant(args.tenant_slug)
    with tenant_context(tenant_id):
        if args.command == "plan":
            return await _plan(args)
        if args.command == "list":
            return _statements_text(await billing_api.list_statements())
        if month is None:
            raise BillingCommandError("Нужен --month ГГГГ-ММ.")
        if args.command == "usage":
            return _usage_text(await collect_usage(month))
        if args.command == "compose":
            return await _compose(month, args.reason)
        if args.command == "mark":
            return await _mark(month, _MARKS[args.kind], args.note)
        statement = await _existing(month)
        return billing_api.statement_csv(statement, hotel_name=hotel_name)


async def _tenant(tenant_slug: str) -> tuple[uuid.UUID, str]:
    async with platform_session_scope() as session:
        row = (
            await session.execute(select(Tenant.id, Tenant.name).where(Tenant.slug == tenant_slug))
        ).first()
    if row is None:
        raise BillingCommandError(f"Отель с кодом {tenant_slug!r} не найден.")
    return row[0], row[1]


async def _plan(args: argparse.Namespace) -> str:
    if args.starts is None:
        plans = await billing_api.list_plans()
        return "\n".join(_plan_line(plan) for plan in plans) or "Тарифов нет."
    try:
        plan = billing_api.BillingPlanCreate(
            starts_on=parse_month(args.starts),
            currency=args.currency,
            room_count=args.rooms,
            price_per_room=args.price_per_room,
            included_llm_usd=args.included_llm_usd,
            price_per_extra_llm_usd=args.price_per_extra_llm_usd,
            included_stays=args.included_stays,
            price_per_stay=args.price_per_stay,
            note=args.note,
        )
    except ValidationError as error:
        raise BillingCommandError(_validation_text(error)) from error
    return "Тариф записан: " + _plan_line(await billing_api.add_plan(plan))


async def _compose(month: date, reason: str | None) -> str:
    previous = await billing_api.current_statement(month)
    statement = await billing_api.compose_statement(
        month, await collect_usage(month), reason=reason
    )
    text = "Ведомость записана:\n" + _statement_text(statement)
    if previous is not None and previous.marks:
        text += (
            f"\nВнимание: редакция {previous.revision} уже отмечена "
            f"«{_MARK_WORDS[previous.marks[0].kind]}» — счёт по ней замените."
        )
    return text


async def _mark(month: date, kind: billing_api.StatementMarkKind, note: str | None) -> str:
    statement, written = await billing_api.mark_statement(month, kind, note=note)
    word = _MARK_WORDS[kind]
    head = f"Отметка «{word}» записана." if written else f"Отметка «{word}» уже стояла."
    return head + "\n" + _statement_text(statement)


async def _existing(month: date) -> billing_api.StatementRead:
    statement = await billing_api.current_statement(month)
    if statement is None:
        raise BillingCommandError(f"Ведомости за {month:%Y-%m} нет: сначала compose.")
    return statement


def _money(value: Decimal) -> str:
    return f"{value:.2f}"


def _plan_line(plan: billing_api.BillingPlanRead) -> str:
    parts = [
        f"с {plan.starts_on:%Y-%m}",
        plan.currency,
        f"номеров {plan.room_count} × {_money(plan.price_per_room)}",
        f"включено ${_money(plan.included_llm_usd)}, сверх — "
        f"{_money(plan.price_per_extra_llm_usd)} за $1",
    ]
    if plan.price_per_stay > 0:
        parts.append(f"проживания сверх {plan.included_stays} × {_money(plan.price_per_stay)}")
    if plan.note:
        parts.append(plan.note)
    return " · ".join(parts)


def _usage_text(usage: billing_api.UsageCounts) -> str:
    lines = [
        f"Проживания: {usage.stays}",
        f"Диалоги гостей: {usage.guest_dialogues}",
        f"Заявки: {usage.requests}",
        f"Учётки персонала: {usage.staff_accounts}",
        f"Расход на модель: ${usage.llm_usd:.2f}",
    ]
    lines += [
        f"  {purpose}: ${amount:.2f}"
        for purpose, amount in sorted(usage.llm_usd_by_purpose.items())
        if amount > 0
    ]
    return "\n".join(lines)


def _statement_text(statement: billing_api.StatementRead) -> str:
    lines = [
        f"{line.label}: {line.quantity} × {_money(line.unit_price)} = {_money(line.amount)}"
        for line in statement.lines
    ]
    return "\n".join(
        [
            _statement_head(statement),
            *lines,
            f"Итого: {_money(statement.total)} {statement.currency}",
            _usage_text(statement.usage),
        ]
    )


def _statement_head(statement: billing_api.StatementRead) -> str:
    marks = ", ".join(
        f"{_MARK_WORDS[mark.kind]} {mark.marked_at:%Y-%m-%d}" for mark in statement.marks
    )
    head = f"{statement.month:%Y-%m}, редакция {statement.revision}"
    if statement.reason:
        head += f" ({statement.reason})"
    return f"{head} · {marks}" if marks else head


def _statements_text(statements: list[billing_api.StatementRead]) -> str:
    if not statements:
        return "Ведомостей нет."
    return "\n".join(
        f"{_statement_head(statement)} · итого {_money(statement.total)} {statement.currency}"
        for statement in statements
    )


def _validation_text(error: ValidationError) -> str:
    return "Тариф не записан:\n" + "\n".join(
        f"- {'.'.join(str(part) for part in item['loc'])}: {item['msg']}" for item in error.errors()
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m hospitality.tools.billing",
        description="Учёт подписки отеля: тариф, счётчики, ведомость за месяц (spec 0097).",
    )
    parser.add_argument(
        "--tenant-slug",
        default=get_settings().telegram_tenant_slug,
        help="Отель (по умолчанию — TELEGRAM_TENANT_SLUG).",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", help="Тарифы отеля; с --from — записать новый.")
    plan.add_argument("--from", dest="starts", help="Месяц начала, ГГГГ-ММ.")
    plan.add_argument("--currency", default="KZT", help="Валюта тарифа, ISO 4217.")
    plan.add_argument("--rooms", type=int, default=0, help="Номеров по договору.")
    plan.add_argument("--price-per-room", default="0", help="Ставка за номер в месяц.")
    plan.add_argument("--included-llm-usd", default="0", help="Включённый расход на модель, $.")
    plan.add_argument("--price-per-extra-llm-usd", default="0", help="Цена за $1 сверх.")
    plan.add_argument("--included-stays", type=int, default=0, help="Включено проживаний.")
    plan.add_argument("--price-per-stay", default="0", help="Цена проживания сверх.")
    plan.add_argument("--note", help="Заметка: номер договора.")
    for name, help_text in (
        ("usage", "Счётчики месяца без записи."),
        ("compose", "Составить ведомость месяца (следующую редакцию)."),
        ("export", "CSV текущей редакции в stdout."),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--month", required=True, help="ГГГГ-ММ.")
        if name == "compose":
            command.add_argument("--reason", help="Причина исправления (со второй редакции).")
    commands.add_parser("list", help="Все ведомости отеля.")
    mark = commands.add_parser("mark", help="Отметка «выставлен» или «оплачен».")
    mark.add_argument("--month", required=True, help="ГГГГ-ММ.")
    kind = mark.add_mutually_exclusive_group(required=True)
    kind.add_argument("--issued", dest="kind", action="store_const", const="issued")
    kind.add_argument("--paid", dest="kind", action="store_const", const="paid")
    mark.add_argument("--note", help="Номер счёта или платёжки.")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI; возвращает код возврата процесса."""
    configure_logging(get_settings().log_level)
    args = build_parser().parse_args(argv)
    if not get_settings().enable_billing_ledger:
        print(DISABLED_MESSAGE, file=sys.stderr)
        return 1
    try:
        output = asyncio.run(run(args))
    except (BillingCommandError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1
    except AppError as error:
        print(f"{error.message} ({error.code}, docs/runbooks/errors.md)", file=sys.stderr)
        return 1
    if isinstance(output, bytes):
        sys.stdout.buffer.write(output)
        sys.stdout.flush()
    else:
        print(output)
    return 0


if __name__ == "__main__":  # pragma: no cover — точка входа; логика покрыта тестами
    raise SystemExit(main())
