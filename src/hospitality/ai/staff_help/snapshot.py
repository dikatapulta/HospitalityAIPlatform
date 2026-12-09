"""Снимок учётки сотрудника для «Помощника» (spec 0094 §2).

Сервер собирает его до вызова модели, только чтением: уровень, доступные страницы
каталога, задан ли образец подписи, сколько устройств привязано для подписи, сколько
телефонов получают уведомления этого отеля (#1362), сколько записок и требований ждут
сотрудника. Имени, логина и названия отеля в снимке нет — они в Anthropic не уходят (§6).
Числа раздела, выключенного у отеля, — `None`: модель о нём не спрашивают.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from hospitality.ai.staff_help.catalog import CatalogPage
from hospitality.modules.memos import api as memos_api
from hospitality.platform import staff_passkeys, staff_push
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.ports.web_push import web_push_or_none

SUPERADMIN: Final = "superadmin"


@dataclass(frozen=True)
class AccountSnapshot:
    # `staff`, `senior`, `manager` или `superadmin`.
    level: str
    pages: tuple[str, ...]
    signature_sample: bool | None
    signing_devices: int | None
    push_phones: int | None
    memos_waiting: int | None


async def build_snapshot(
    staff: StaffContext, config: TenantConfig, pages: Sequence[CatalogPage]
) -> AccountSnapshot:
    """Снимок вошедшего в его отеле (внутри `tenant_context`, P-4)."""
    level = SUPERADMIN if staff.is_platform_admin else staff.role_key.value
    sample: bool | None = None
    devices: int | None = None
    waiting: int | None = None
    if config.memos_enabled:
        sample = await memos_api.current_signature_sample(staff) is not None
        devices = len(await staff_passkeys.list_passkeys(staff.user_id))
        box = memos_api.MemoBox.WAITING
        waiting = len(await memos_api.list_memos(staff, box)) + len(
            await memos_api.list_demands(staff, box)
        )
    phones = None
    if web_push_or_none() is not None:
        phones = await staff_push.member_subscription_count(staff.user_id)
    return AccountSnapshot(
        level=level,
        pages=tuple(page.key for page in pages),
        signature_sample=sample,
        signing_devices=devices,
        push_phones=phones,
        memos_waiting=waiting,
    )


def render_snapshot(snapshot: AccountSnapshot) -> str:
    """Снимок в реплике сотрудника — строками `поле: значение`."""
    lines = [
        f"level: {snapshot.level}",
        f"pages available to this employee: {', '.join(snapshot.pages) or 'none'}",
    ]
    if snapshot.signature_sample is not None:
        lines.append(f"signature sample set: {'yes' if snapshot.signature_sample else 'no'}")
    if snapshot.signing_devices is not None:
        lines.append(f"devices bound for signing: {snapshot.signing_devices}")
    if snapshot.memos_waiting is not None:
        lines.append(f"memos and demands waiting for this employee: {snapshot.memos_waiting}")
    if snapshot.push_phones is not None:
        lines.append(f"phones receiving notifications of this hotel: {snapshot.push_phones}")
    return "\n".join(lines)
