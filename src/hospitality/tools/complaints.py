"""Жалобы гостей у отеля: показать, включить, выключить (spec 0119 §4, #1937).

Путь записи `TenantConfig.complaints`: правка колонки через psql прошла бы мимо проверок.
Включение требует службу жалоб — обычную службу отеля, кроме ресепшена, — и ставит ей сроки
«просрочена» и «долго в работе», если отель не задал своих.

Запуск (локально; в контейнере — префиксом рунбука docs/runbooks/pilot-copy.md):

    python -m hospitality.tools.complaints --tenant-slug <отель>                        # показать
    python -m hospitality.tools.complaints --tenant-slug <отель> --on guest-relations
    python -m hospitality.tools.complaints --tenant-slug <отель> --off

Выключение новых дел не заводит, а открытые остаются: их доводят в кабинете, поэтому служба
в настройке сохраняется, а команда печатает, сколько дел не закрыто. По той же причине
сменить службу, пока есть открытые дела, нельзя: их карточки лежат у прежней. Входы гостя
(чат, форма по QR) включают PR 3 и 4 серии — команда их не трогает.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid

from pydantic import ValidationError
from sqlalchemy import select

from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.requests.api import list_categories
from hospitality.platform.complaints_config import (
    COMPLAINT_REMINDER_MINUTES,
    COMPLAINT_STALLED_MINUTES,
    ComplaintsConfig,
)
from hospitality.platform.config import TenantConfig, load_tenant_config, mutate_tenant_config
from hospitality.platform.models import Tenant
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import configure_logging, get_logger
from hospitality.shared.tenancy import tenant_context

logger = get_logger(module=__name__)


class ComplaintsInputError(Exception):
    """Ошибка ввода оператора: понятный текст вместо трассировки."""


async def find_tenant(tenant_slug: str) -> uuid.UUID:
    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == tenant_slug))
    if tenant_id is None:
        raise ComplaintsInputError(f"Тенант со slug {tenant_slug!r} не найден.")
    return tenant_id


async def switch_on(tenant_id: uuid.UUID, service_key: str) -> TenantConfig:
    """Включить дела со службой `service_key`; незнакомая служба или смена при открытых
    делах — отказ."""
    with tenant_context(tenant_id):
        known = {category.key for category in await list_categories()}
        open_count = await feedback_api.count_open_complaints()
    if service_key not in known:
        raise ComplaintsInputError(
            f"Нет такой службы: {service_key}. Есть: {', '.join(sorted(known)) or '(ни одной)'}. "
            "Новую службу заводит онбординг — строкой категорий в профиле отеля."
        )

    def mutate(config: TenantConfig) -> TenantConfig:
        current = config.complaints
        if open_count and current.service_key not in (None, service_key):
            raise ComplaintsInputError(
                f"Не закрыто дел: {open_count}, их карточки в службе {current.service_key}. "
                "Сначала закройте их, потом меняйте службу."
            )
        try:
            complaints = ComplaintsConfig.model_validate(
                {**current.model_dump(), "enabled": True, "service_key": service_key}
            )
        except ValidationError as error:
            raise ComplaintsInputError(
                f"Служба {service_key} не подходит: ресепшен вести жалобы не может — "
                "жалуются и на стойку."
            ) from error
        reminders = {service_key: COMPLAINT_REMINDER_MINUTES}
        stalled = {service_key: COMPLAINT_STALLED_MINUTES}
        return config.model_copy(
            update={
                "complaints": complaints,
                "request_reminder_minutes_by_category": {
                    **reminders,
                    **config.request_reminder_minutes_by_category,
                },
                "request_stalled_minutes_by_category": {
                    **stalled,
                    **config.request_stalled_minutes_by_category,
                },
            }
        )

    async with platform_session_scope() as session:
        updated = await mutate_tenant_config(session, tenant_id, mutate)
    logger.info("complaints_switched", tenant_id=str(tenant_id), enabled=True)
    return updated


async def switch_off(tenant_id: uuid.UUID) -> TenantConfig:
    def mutate(config: TenantConfig) -> TenantConfig:
        complaints = config.complaints.model_copy(update={"enabled": False})
        return config.model_copy(update={"complaints": complaints})

    async with platform_session_scope() as session:
        updated = await mutate_tenant_config(session, tenant_id, mutate)
    logger.info("complaints_switched", tenant_id=str(tenant_id), enabled=False)
    return updated


async def describe(tenant_id: uuid.UUID, config: TenantConfig) -> str:
    complaints = config.complaints
    lines = ["Жалобы включены." if complaints.enabled else "Жалобы выключены."]
    if complaints.service_key is not None:
        reminder = config.reminder_delay_for(complaints.service_key)
        stalled = config.stalled_delay_for(complaints.service_key)
        lines.append(f"Служба жалоб: {complaints.service_key}")
        lines.append(f"Просрочена через: {reminder or 'выключено'}")
        lines.append(f"Долго в работе через: {stalled or 'выключено'}")
    with tenant_context(tenant_id):
        open_count = await feedback_api.count_open_complaints()
    lines.append(f"Не закрыто дел: {open_count}")
    return "\n".join(lines)


async def run(tenant_slug: str, *, service_key: str | None = None, off: bool = False) -> str:
    tenant_id = await find_tenant(tenant_slug)
    if service_key is not None:
        config = await switch_on(tenant_id, service_key)
    elif off:
        config = await switch_off(tenant_id)
    else:
        async with platform_session_scope() as session:
            config = await load_tenant_config(session, tenant_id)
    return await describe(tenant_id, config)


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI; возвращает код возврата процесса."""
    configure_logging(get_settings().log_level)
    parser = argparse.ArgumentParser(
        prog="python -m hospitality.tools.complaints",
        description="Дела о жалобах гостей у отеля (spec 0119).",
    )
    parser.add_argument("--tenant-slug", required=True, help="Код отеля.")
    switch = parser.add_mutually_exclusive_group()
    switch.add_argument("--on", metavar="служба", help="Включить; ключ службы жалоб.")
    switch.add_argument("--off", action="store_true", help="Выключить: новых дел не будет.")
    args = parser.parse_args(argv)
    try:
        print(asyncio.run(run(args.tenant_slug, service_key=args.on, off=args.off)))
    except ComplaintsInputError as error:
        print(str(error), file=sys.stderr)
        return 1
    except AppError as error:
        print(f"{error.message} ({error.code}, docs/runbooks/errors.md)", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
