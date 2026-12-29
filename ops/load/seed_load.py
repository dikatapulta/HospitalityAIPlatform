"""Данные нагрузочного стенда (#1753): вымышленные сотрудники и гости демо-отеля.

Запуск — `ops/load/run.sh` внутри контейнера app стенда, после `tools.seed` (демо-отель
с меню). Включает отелю записки и вложения, заводит менеджера и сотрудников по
приглашению (как живой отель), заселяет гостей и пишет логины, пароли и коды
в JSON для клиента нагрузки. Всё вымышленное, стенд локальный и одноразовый.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import select

from hospitality.modules.guests import api as guests_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import TenantConfig, mutate_tenant_config
from hospitality.platform.models import StaffRole, Tenant
from hospitality.platform.staff_invites import accept_invite, create_invite
from hospitality.platform.staff_password_policy import ensure_password_policy, load_hotel_words
from hospitality.platform.staff_services import HOUSEKEEPING_SERVICE_KEY, RECEPTION_SERVICE_KEY
from hospitality.platform.staff_team import list_tenant_members
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import configure_logging
from hospitality.shared.tenancy import tenant_context
from hospitality.tools.staff_bootstrap import bootstrap_manager

SLUG = "demo-hotel"
MANAGER_LOGIN = "LTMGR"


def _password(personal: tuple[str, ...], hotel: tuple[str, ...]) -> str:
    while True:
        candidate = secrets.token_urlsafe(18)
        try:
            ensure_password_policy(candidate, personal=personal, hotel=hotel)
        except AppError:
            continue
        return candidate


def _with_memos(config: TenantConfig) -> TenantConfig:
    return TenantConfig.model_validate(
        {**config.model_dump(mode="json"), "memos_enabled": True, "memo_attachments_enabled": True}
    )


async def _tenant_id() -> uuid.UUID:
    async with platform_session_scope() as session:
        found: uuid.UUID | None = await session.scalar(select(Tenant.id).where(Tenant.slug == SLUG))
    if found is None:
        raise SystemExit("нет демо-отеля: сначала python -m hospitality.tools.seed")
    return found


async def _staff(tenant_id: uuid.UUID, count: int, hotel: tuple[str, ...]) -> list[dict[str, Any]]:
    """Менеджер и `count - 1` сотрудников; этапы подписи записок — у каждого второго."""
    manager_password = _password((MANAGER_LOGIN, "Нагрузка менеджер"), hotel)
    await bootstrap_manager(SLUG, MANAGER_LOGIN, "Нагрузка менеджер", manager_password)
    members = {m.login: m for m in await list_tenant_members(tenant_id)}
    manager = members[MANAGER_LOGIN]
    staff: list[dict[str, Any]] = [
        {"login": MANAGER_LOGIN, "password": manager_password, "user_id": str(manager.user_id)}
    ]
    for n in range(1, count):
        login, name = f"LTS{n:03d}", f"Нагрузка сотрудник {n}"
        stage = 1 + n % 2 if n % 2 == 0 or n <= 20 else None
        grant = await create_invite(
            tenant_id,
            StaffRole.STAFF,
            name,
            login,
            invited_by=manager.user_id,
            service_keys=(HOUSEKEEPING_SERVICE_KEY if n % 3 else RECEPTION_SERVICE_KEY,),
            job_title="Администратор" if stage else None,
            memo_stage=stage,
        )
        password = _password((login, name), hotel)
        await accept_invite(grant.invite_token, password=password)
        staff.append({"login": login, "password": password, "memo_stage": stage})
    members = {m.login: m for m in await list_tenant_members(tenant_id)}
    for row in staff:
        row["user_id"] = str(members[row["login"]].user_id)
    return staff


async def _guests(tenant_id: uuid.UUID, count: int) -> list[dict[str, str]]:
    guests: list[dict[str, str]] = []
    with tenant_context(tenant_id):
        for n in range(count):
            room = str(101 + n)
            stay = await guests_api.check_in(
                guests_api.StayCheckIn(
                    room_number=room,
                    check_out_at=utc_now() + timedelta(days=3),
                    guest_display_name=f"Нагрузка гость {n}",
                )
            )
            guests.append({"room": room, "code": stay.access_code, "stay_id": str(stay.stay.id)})
    return guests


async def seed(staff_count: int, guest_count: int, out: Path) -> None:
    tenant_id = await _tenant_id()
    async with platform_session_scope() as session:
        await mutate_tenant_config(session, tenant_id, _with_memos)
    hotel = await load_hotel_words(SLUG)
    with tenant_context(tenant_id):
        categories = {c.key: str(c.id) for c in await requests_api.list_categories()}
    data = {
        "slug": SLUG,
        "tenant_id": str(tenant_id),
        "housekeeping_category_id": categories[HOUSEKEEPING_SERVICE_KEY],
        "staff": await _staff(tenant_id, staff_count, hotel),
        "guests": await _guests(tenant_id, guest_count),
    }
    out.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"seed: сотрудников {len(data['staff'])}, гостей {len(data['guests'])} → {out}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--staff", type=int, default=50)
    parser.add_argument("--guests", type=int, default=300)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    configure_logging("WARNING")
    asyncio.run(seed(args.staff, args.guests, args.out))


if __name__ == "__main__":
    main()
