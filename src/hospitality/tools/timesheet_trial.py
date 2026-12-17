"""Пробный месяц табеля отеля: показать или переключить (spec 0096 §8; #1481).

В пробном месяце (`TimesheetConfig.trial`, умолчание — да) табель ведётся параллельно с ручным:
на экране месяца и в файле Excel — пометка. Выход — по слову основателя, когда выполнены условия
spec 0096 §8 (потерянных отметок нет две недели, расхождения разобраны, акт сверки подписан);
шаги — docs/runbooks/timesheet.md. Команда пишет конфиг тенанта каноническим путём
(`mutate_tenant_config`), остальные правила табеля не трогает.

Запуск (локально; в контейнере — префиксом рунбука docs/runbooks/pilot-copy.md):

    python -m hospitality.tools.timesheet_trial --tenant-slug <отель>          # показать
    python -m hospitality.tools.timesheet_trial --tenant-slug <отель> --end    # выйти из пробного
    python -m hospitality.tools.timesheet_trial --tenant-slug <отель> --start  # снова пробный
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from sqlalchemy import select

from hospitality.platform.config import TenantConfig, load_tenant_config, mutate_tenant_config
from hospitality.platform.models import Tenant
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import configure_logging, get_logger

logger = get_logger(module=__name__)

TRIAL_ON = "Табель в пробном месяце: ведётся параллельно с ручным, на экране и в Excel — пометка."
TRIAL_OFF = "Пробный месяц закончен: табель ведётся без пометки."
DISABLED = (
    "Раздел «Табель» у отеля выключен (timesheet_enabled): переключение вступит с включением."
)


class TrialInputError(Exception):
    """Ошибка ввода оператора: понятный текст вместо трассировки."""


async def apply_trial(tenant_slug: str, trial: bool | None) -> TenantConfig:
    """Показать (`None`) или записать пробный режим; вернуть итоговый конфиг."""
    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == tenant_slug))
        if tenant_id is None:
            raise TrialInputError(f"Тенант со slug {tenant_slug!r} не найден.")
        if trial is None:
            return await load_tenant_config(session, tenant_id)

        def switch(config: TenantConfig) -> TenantConfig:
            timesheet = config.timesheet.model_copy(update={"trial": trial})
            return config.model_copy(update={"timesheet": timesheet})

        updated = await mutate_tenant_config(session, tenant_id, switch)
    logger.info("timesheet.trial_set", tenant_id=str(tenant_id), trial=trial)
    return updated


def describe(config: TenantConfig) -> str:
    lines = [TRIAL_ON if config.timesheet.trial else TRIAL_OFF]
    if not config.timesheet_enabled:
        lines.append(DISABLED)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI; возвращает код возврата процесса."""
    configure_logging(get_settings().log_level)
    parser = argparse.ArgumentParser(
        prog="python -m hospitality.tools.timesheet_trial",
        description="Пробный месяц табеля отеля (spec 0096 §8).",
    )
    parser.add_argument("--tenant-slug", required=True, help="Код отеля.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--end", action="store_false", dest="trial", default=None, help="Выйти из пробного."
    )
    mode.add_argument("--start", action="store_true", dest="trial", help="Снова пробный месяц.")
    parser.set_defaults(trial=None)
    args = parser.parse_args(argv)
    try:
        config = asyncio.run(apply_trial(args.tenant_slug, args.trial))
    except TrialInputError as error:
        print(str(error), file=sys.stderr)
        return 1
    except AppError as error:
        print(f"{error.message} ({error.code}, docs/runbooks/errors.md)", file=sys.stderr)
        return 1
    print(describe(config))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
