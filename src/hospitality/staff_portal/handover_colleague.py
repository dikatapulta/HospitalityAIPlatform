"""Подтверждение коллеги на общем экране стойки (spec 0103 §6, ADR-034 п. 4, #1565): вид окна
`_colleague_confirm.html`, тексты и уведомление подписанту.

Кнопка «Подписать здесь паролем» — на «Кассе» у зафиксированной передачи, пока есть кого
ждать из состава, кроме вошедшего; «Возвращено гостю — подтвердит коллега» — у открытого
хвоста. Обе — при флаге отеля `shift_handover.colleague_confirm_enabled`. Правила и отказы —
модуль и ядро; вошедший не меняется. Пуш подписанту уходит после ответа (`BackgroundTasks`),
а когда пароль подошёл, но действие не записалось, — до него; без имён, номеров и сумм:
его видно на заблокированном экране.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from hospitality.modules.shift_handover import api as handover_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_confirm_colleague import announce_colleague_confirmation

SIGN_HERE: Final = "Подписать здесь паролем"
RETURN_HERE: Final = "Возвращено гостю — подтвердит коллега"

# Ответы окна — показывает JS по коду и причине отказа (`data-msg-*`).
MESSAGES: Final = {
    "pick": "Выберите, кто подтверждает.",
    "password": "Пароль не подошёл.",
    "attempts": (
        "Слишком много попыток. Подождите 10 минут или подтвердите со своего телефона, "
        "в своём кабинете."
    ),
    "signer": "Этот сотрудник не может подтвердить здесь — обновите страницу.",
    "changed": "Запись уже изменилась — обновите страницу.",
    "failed": "Не получилось. Попробуйте ещё раз.",
}
_HINT: Final = (
    "Пароль вводит сам сотрудник. Вход на этом компьютере не меняется, пароль здесь не "
    "сохраняется. На его телефон придёт уведомление, если они у него включены."
)


def enabled(config: TenantConfig) -> bool:
    return config.shift_handover.colleague_confirm_enabled


def _dialog(
    title: str, who: str, submit: str, options: list[dict[str, Any]], *, remark: bool
) -> dict[str, Any]:
    return {
        "title": title,
        "who": who,
        "submit": submit,
        "hint": _HINT,
        "options": options,
        "remark_limit": handover_api.MAX_REMARK_CHARS if remark else None,
        "messages": MESSAGES,
    }


def sign_dialog(
    handover: handover_api.HandoverRead, staff: StaffContext, config: TenantConfig
) -> dict[str, Any] | None:
    """Окно подписи смены: кто из состава ещё не подписал, кроме вошедшего; некому — None."""
    roster = handover.revision.roster
    if (
        not enabled(config)
        or roster is None
        or handover.signed_revision != handover.revision.number
    ):
        return None
    signed = {signature.user_id for signature in handover.signatures}
    sides = (
        (roster.out, handover.revision.signers_out, "сдаёт смену", False),
        (roster.into, handover.revision.signers_in, "принимает смену", True),
    )
    options = [
        {"id": str(user_id), "label": f"{names[index]} — {what}", "accept": accept}
        for ids, names, what, accept in sides
        for index, user_id in enumerate(ids)
        if user_id is not None and user_id not in signed and user_id != staff.user_id
    ]
    if not options:
        return None
    return _dialog(SIGN_HERE, "Кто подписывает", "Подписать", options, remark=True)


async def return_dialog(staff: StaffContext, config: TenantConfig) -> dict[str, Any] | None:
    """Окно «Возвращено гостю»: выдавший деньги — из ресепшена и менеджеров, кроме вошедшего."""
    if not enabled(config):
        return None
    options = [
        {
            "id": str(option.user_id),
            "label": f"{option.name} · {option.job_title}" if option.job_title else option.name,
            "accept": False,
        }
        for option in await handover_api.colleague_options(staff)
    ]
    if not options:
        return None
    return _dialog("Возвращено гостю", "Кто выдал деньги", "Подтвердить", options, remark=False)


async def notify_signature(
    staff: StaffContext, signer_user_id: uuid.UUID, handover: handover_api.HandoverRead
) -> None:
    """Пуш подписавшему смену: сдал или принял, какая смена и когда."""
    roster = handover.revision.roster
    accepted = roster is not None and (
        roster.side_of(signer_user_id) is handover_api.SignatureSide.IN
    )
    what = "Смена принята" if accepted else "Смена сдана"
    await announce_colleague_confirmation(
        staff.tenant_id,
        signer_user_id,
        f"{what}: {handover.shift_label}, {handover.shift_date:%d.%m.%Y}",
        url=f"/staff/{staff.tenant_slug}/handover",
    )


async def notify_signature_unrecorded(staff: StaffContext, signer_user_id: uuid.UUID) -> None:
    """Пуш тому, чей пароль подошёл, а подпись смены не записалась."""
    await announce_colleague_confirmation(
        staff.tenant_id,
        signer_user_id,
        "Подпись смены",
        url=f"/staff/{staff.tenant_slug}/handover",
        recorded=False,
    )


async def notify_return(
    staff: StaffContext, signer_user_id: uuid.UUID, *, recorded: bool = True
) -> None:
    """Пуш выдавшему деньги гостю; без номера и суммы."""
    await announce_colleague_confirmation(
        staff.tenant_id,
        signer_user_id,
        "Возврат гостю по хвосту",
        url=f"/staff/{staff.tenant_slug}/handover?tab=tails",
        recorded=recorded,
    )
