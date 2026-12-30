"""Жалобы гостей у отеля: показать, включить, выключить (spec 0119 §4, #1937).

Путь записи `TenantConfig.complaints`: правка колонки через psql прошла бы мимо проверок.
Включение требует службу жалоб — обычную службу отеля, кроме ресепшена, — и ставит ей сроки
«просрочена» и «долго в работе», если отель не задал своих.

Запуск (локально; в контейнере — префиксом рунбука docs/runbooks/pilot-copy.md):

    python -m hospitality.tools.complaints --tenant-slug <отель>                        # показать
    python -m hospitality.tools.complaints --tenant-slug <отель> --on guest-relations
    python -m hospitality.tools.complaints --tenant-slug <отель> --chat on              # или off
    python -m hospitality.tools.complaints --tenant-slug <отель> --form on              # или off
    python -m hospitality.tools.complaints --tenant-slug <отель> --place lift "Lift" "Лифт" "Лифт"
    python -m hospitality.tools.complaints --tenant-slug <отель> --remove-place lift
    python -m hospitality.tools.complaints --tenant-slug <отель> --off

Выключение новых дел не заводит, а открытые остаются: их доводят в кабинете, поэтому служба
в настройке сохраняется, а команда печатает, сколько дел не закрыто. По той же причине
сменить службу, пока есть открытые дела, нельзя: их карточки лежат у прежней. `--chat` — вход
гостя через чат (spec 0119 §5): отдельным шагом, когда люди службы уже ведут дела; `--on` и
`--off` его не трогают. Бот принимает жалобы только при `ENABLE_SERVICE_REQUESTS`.

`--form` — вход без кода заселения (spec 0119 §6): форма `/c/<отель>/<место>`. `--place` заводит
место для QR или меняет его названия: ключ, затем английское, русское и казахское. Листы QR
печатает кабинет, «Жалобы» → «Листы QR».
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid

from pydantic import ValidationError
from sqlalchemy import select

from hospitality.channels.web.complaint.hotel import form_photos_on, form_url
from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.requests.api import list_categories
from hospitality.platform.complaints_config import (
    COMPLAINT_REMINDER_MINUTES,
    COMPLAINT_STALLED_MINUTES,
    MAX_COMPLAINT_PLACES,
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


async def switch_chat(tenant_id: uuid.UUID, *, is_on: bool) -> TenantConfig:
    """Вход гостя через чат; при выключенных жалобах не включается — записывать некуда."""

    def mutate(config: TenantConfig) -> TenantConfig:
        if is_on and not config.complaints.enabled:
            raise ComplaintsInputError("Жалобы выключены. Сначала --on <служба>, потом --chat on.")
        complaints = config.complaints.model_copy(update={"chat_enabled": is_on})
        return config.model_copy(update={"complaints": complaints})

    async with platform_session_scope() as session:
        updated = await mutate_tenant_config(session, tenant_id, mutate)
    logger.info("complaints_chat_switched", tenant_id=str(tenant_id), enabled=is_on)
    return updated


async def switch_form(tenant_id: uuid.UUID, *, is_on: bool) -> TenantConfig:
    """Форма без кода; при выключенных жалобах не включается — записывать некуда."""

    def mutate(config: TenantConfig) -> TenantConfig:
        if is_on and not config.complaints.enabled:
            raise ComplaintsInputError("Жалобы выключены. Сначала --on <служба>, потом --form on.")
        complaints = config.complaints.model_copy(update={"form_enabled": is_on})
        return config.model_copy(update={"complaints": complaints})

    async with platform_session_scope() as session:
        updated = await mutate_tenant_config(session, tenant_id, mutate)
    logger.info("complaints_form_switched", tenant_id=str(tenant_id), enabled=is_on)
    return updated


async def set_place(tenant_id: uuid.UUID, key: str, names: tuple[str, str, str]) -> TenantConfig:
    """Завести место QR или заменить названия прежнего — на том же месте списка."""
    english, russian, kazakh = names

    def mutate(config: TenantConfig) -> TenantConfig:
        place = {"key": key, "names": {"en": english, "ru": russian, "kk": kazakh}}
        places = [p.model_dump() for p in config.complaints.places]
        known = [p["key"] for p in places]
        if key in known:
            places[known.index(key)] = place
        else:
            places.append(place)
        try:
            complaints = ComplaintsConfig.model_validate(
                {**config.complaints.model_dump(), "places": places}
            )
        except ValidationError as error:
            raise ComplaintsInputError(
                f"Место {key!r} не подходит: ключ — латиницей строчными, с буквы, до 32 знаков "
                f"(lift, spa-zone); английское название обязательно; мест — до "
                f"{MAX_COMPLAINT_PLACES}."
            ) from error
        return config.model_copy(update={"complaints": complaints})

    async with platform_session_scope() as session:
        updated = await mutate_tenant_config(session, tenant_id, mutate)
    logger.info("complaints_place_set", tenant_id=str(tenant_id))
    return updated


async def remove_place(tenant_id: uuid.UUID, key: str) -> TenantConfig:
    """Убрать место: его QR ответит «форма здесь не работает», дела остаются с ключом места."""

    def mutate(config: TenantConfig) -> TenantConfig:
        kept = tuple(p for p in config.complaints.places if p.key != key)
        if len(kept) == len(config.complaints.places):
            raise ComplaintsInputError(f"Нет такого места: {key}.")
        complaints = config.complaints.model_copy(update={"places": kept})
        return config.model_copy(update={"complaints": complaints})

    async with platform_session_scope() as session:
        updated = await mutate_tenant_config(session, tenant_id, mutate)
    logger.info("complaints_place_removed", tenant_id=str(tenant_id))
    return updated


async def describe(tenant_id: uuid.UUID, tenant_slug: str, config: TenantConfig) -> str:
    complaints = config.complaints
    lines = ["Жалобы включены." if complaints.enabled else "Жалобы выключены."]
    if complaints.service_key is not None:
        reminder = config.reminder_delay_for(complaints.service_key)
        stalled = config.stalled_delay_for(complaints.service_key)
        lines.append(f"Служба жалоб: {complaints.service_key}")
        lines.append(f"Просрочена через: {reminder or 'выключено'}")
        lines.append(f"Долго в работе через: {stalled or 'выключено'}")
    if not complaints.chat_enabled:
        chat = "выключены"
    elif not complaints.enabled:
        chat = "ждут включения жалоб"
    elif not get_settings().enable_service_requests:
        chat = "включены, но бот их не примет: ENABLE_SERVICE_REQUESTS=false"
    else:
        chat = "включены"
    lines.append(f"Жалобы в чате: {chat}")
    lines.append(f"Форма без кода: {_form_state(config)}")
    lines.extend(
        f"  {place.key} — {place.names.text_for('ru')}: {form_url(tenant_slug, place.key)}"
        for place in complaints.places
    )
    with tenant_context(tenant_id):
        open_count = await feedback_api.count_open_complaints()
    lines.append(f"Не закрыто дел: {open_count}")
    return "\n".join(lines)


def _form_state(config: TenantConfig) -> str:
    complaints = config.complaints
    if not complaints.form_enabled:
        return "выключена"
    if not complaints.enabled:
        return "ждёт включения жалоб"
    notes = []
    if not complaints.places:
        notes.append("мест нет — задайте --place")
    if not config.reception_phone:
        notes.append("телефона ресепшена в профиле нет — форма его не назовёт")
    if not form_photos_on():
        notes.append("фото не принимаются: ENABLE_GUEST_REQUEST_PHOTOS=false")
    return "; ".join(["включена", *notes])


async def run(
    tenant_slug: str,
    *,
    service_key: str | None = None,
    off: bool = False,
    chat: bool | None = None,
    form: bool | None = None,
    place: tuple[str, str, str, str] | None = None,
    removed_place: str | None = None,
) -> str:
    tenant_id = await find_tenant(tenant_slug)
    if service_key is not None:
        config = await switch_on(tenant_id, service_key)
    elif off:
        config = await switch_off(tenant_id)
    elif chat is not None:
        config = await switch_chat(tenant_id, is_on=chat)
    elif form is not None:
        config = await switch_form(tenant_id, is_on=form)
    elif place is not None:
        config = await set_place(tenant_id, place[0], place[1:])
    elif removed_place is not None:
        config = await remove_place(tenant_id, removed_place)
    else:
        async with platform_session_scope() as session:
            config = await load_tenant_config(session, tenant_id)
    return await describe(tenant_id, tenant_slug, config)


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
    switch.add_argument("--chat", choices=("on", "off"), help="Жалобы гостя в чате.")
    switch.add_argument("--form", choices=("on", "off"), help="Форма по QR без кода заселения.")
    switch.add_argument(
        "--place",
        nargs=4,
        metavar=("ключ", "en", "ru", "kk"),
        help="Место для QR: завести или переименовать.",
    )
    switch.add_argument("--remove-place", metavar="ключ", help="Убрать место.")
    args = parser.parse_args(argv)
    switched = run(
        args.tenant_slug,
        service_key=args.on,
        off=args.off,
        chat=None if args.chat is None else args.chat == "on",
        form=None if args.form is None else args.form == "on",
        place=tuple(args.place) if args.place else None,
        removed_place=args.remove_place,
    )
    try:
        print(asyncio.run(switched))
    except ComplaintsInputError as error:
        print(str(error), file=sys.stderr)
        return 1
    except AppError as error:
        print(f"{error.message} ({error.code}, docs/runbooks/errors.md)", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
