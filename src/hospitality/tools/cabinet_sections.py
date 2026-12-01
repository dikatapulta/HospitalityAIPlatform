"""Набор разделов кабинета отеля: показать или задать (spec 0087, #1215).

Путь записи `TenantConfig.cabinet_sections` рядом с экраном суперадмина «Разделы отеля». Правка
колонки через psql набор тоже задаст, но мимо проверок: команда не пишет опечатку в ключе
и не скрывает раздел, куда включённая функция пишет работу для людей (`ERR-PLATFORM-013`).

Запуск (локально; в контейнере — префиксом рунбука docs/runbooks/pilot-copy.md):

    python -m hospitality.tools.cabinet_sections --tenant-slug <отель>                # показать
    python -m hospitality.tools.cabinet_sections --tenant-slug <отель> handover memos ideas
    python -m hospitality.tools.cabinet_sections --tenant-slug <отель> --all          # снова все

Набор задаётся ЦЕЛИКОМ. «Обзор» и «Сотрудники» открыты всегда, называть их не нужно.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence

from sqlalchemy import select

from hospitality.platform.cabinet_sections import (
    ALWAYS_OPEN,
    CabinetSection,
    open_sections,
    required_sections,
    store_sections,
)
from hospitality.platform.config import TenantConfig, load_tenant_config
from hospitality.platform.models import Tenant
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import configure_logging


class SectionsInputError(Exception):
    """Ошибка ввода оператора: понятный текст вместо трассировки."""


def parse_sections(keys: Sequence[str]) -> frozenset[CabinetSection]:
    """Ключи команды; незнакомый — отказ со списком: опечатка молча скрыла бы раздел."""
    known = {section.value for section in CabinetSection}
    unknown = sorted(set(keys) - known)
    if unknown:
        raise SectionsInputError(
            f"Нет таких разделов: {', '.join(unknown)}. Есть: {', '.join(sorted(known))}"
        )
    return frozenset(CabinetSection(key) for key in keys)


async def apply_sections(
    tenant_slug: str, *, keys: Sequence[str] = (), show_all: bool = False
) -> TenantConfig:
    """Показать (без аргументов правки) или записать набор; вернуть итоговый конфиг."""
    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == tenant_slug))
        if tenant_id is None:
            raise SectionsInputError(f"Тенант со slug {tenant_slug!r} не найден.")
        config = await load_tenant_config(session, tenant_id)
    if not keys and not show_all:
        return config
    return await store_sections(tenant_id, None if show_all else parse_sections(keys))


def describe(config: TenantConfig) -> str:
    """Набор словами: ключи и то, что открыто сверх него."""
    if config.cabinet_sections is None:
        return "Набора нет: отель показывает все включённые разделы."
    lines = ["Набор: " + (", ".join(config.cabinet_sections) or "(пусто)")]
    lines.append("Открыты всегда: " + ", ".join(sorted(ALWAYS_OPEN)))
    chosen = set(config.cabinet_sections)
    lines += [
        f"Открыт сверх набора: {section.value} — туда приходят {', '.join(texts)}."
        for section, texts in required_sections(config).items()
        if section.value not in chosen
    ]
    unknown = sorted(chosen - {section.value for section in CabinetSection})
    if unknown:
        lines.append("Эта версия не знает ключей: " + ", ".join(unknown))
    hidden = sorted(set(CabinetSection) - open_sections(config))
    lines.append("Скрыты: " + ", ".join(hidden))
    lines.append("Раздел виден, только если включён и его собственный выключатель.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI; возвращает код возврата процесса."""
    configure_logging(get_settings().log_level)
    parser = argparse.ArgumentParser(
        prog="python -m hospitality.tools.cabinet_sections",
        description="Какие разделы кабинета показывает отель (spec 0087).",
    )
    parser.add_argument(
        "keys", nargs="*", metavar="раздел", help="Ключи разделов; без них — показать набор."
    )
    parser.add_argument(
        "--all", action="store_true", dest="show_all", help="Снять набор: снова все разделы."
    )
    parser.add_argument("--tenant-slug", required=True, help="Код отеля.")
    args = parser.parse_args(argv)
    if args.show_all and args.keys:
        print("--all нельзя совмещать с разделами: это два разных намерения.", file=sys.stderr)
        return 2
    try:
        config = asyncio.run(
            apply_sections(args.tenant_slug, keys=args.keys, show_all=args.show_all)
        )
    except SectionsInputError as error:
        print(str(error), file=sys.stderr)
        return 1
    except AppError as error:
        print(f"{error.message} ({error.code}, docs/runbooks/errors.md)", file=sys.stderr)
        return 1
    print(describe(config))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
