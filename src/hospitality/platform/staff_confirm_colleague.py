"""Подтверждение коллеги — паролем другого сотрудника на общем экране (ADR-008 §8, ADR-034 п. 4).

На стойке сессия одна, а подписывают двое: вход второго погасил бы сессию стойки. Поэтому
подписант вводит свой пароль в чужой сессии: она остаётся как была, новой не появляется,
браузер знакомым устройством подписанта не становится. Предмет, одноразовый вызов
на 5 минут и доказательство — те же, что у `staff_confirm.py`; в доказательстве — способ
`password` и `session_user_id`: в чьей сессии пароль введён. Ключа устройства здесь нет:
его предъявляют на своём телефоне, в своей сессии.

Чего здесь нельзя:
- подтвердить действие, которое модуль не объявил допускающим общий экран
  (`ConfirmationSubject.shared_screen`), — по умолчанию нельзя любое;
- подтвердить за себя: у вошедшего свой путь, под бюджетами входа;
- назвать подписантом того, кто не работает в этом отеле, отключён, без логина здесь, или
  суперадмина — один ответ на все случаи.

Попытки считаются по учётке подписанта и по сессии, где вводят
(`staff_credentials.reserve_colleague_attempt`), и бюджетов входа не касаются. Пароль
подошёл — вызывающий шлёт подписанту `announce_colleague_confirmation`: пароль на стойке
подсматривают, и о каждом таком вводе его владелец должен узнать — и когда само действие
не записалось (`recorded=False`).

Вызов гасится первым же ответом, до сверки: чужой пароль проверяется только в открытом
подтверждении и один раз. Неверный — ещё и в счётчике отказов входа (`record_staff_login`,
алерт ERR-OPS-020).

В логах — id учёток, действие и id записи; ни содержимого, ни имён.
"""

from __future__ import annotations

import secrets
import uuid
from typing import TYPE_CHECKING, Final

from sqlalchemy import select

from hospitality.platform.models import (
    MembershipStatus,
    TenantMembership,
    User,
    UserIdentity,
    UserIdentityKind,
    UserStatus,
)
from hospitality.platform.staff_account_push import (
    format_moment,
    hotel_timezone,
    push_to_account,
)
from hospitality.platform.staff_confirm import (
    ConfirmationMethod,
    ConfirmationProof,
    ConfirmationRequest,
    ConfirmationSubject,
    log_confirmed,
    put_challenge,
    require_own_tenant,
    take_challenge,
)
from hospitality.platform.staff_credentials import (
    LoginAttempt,
    parse_password_external_id,
    reserve_colleague_attempt,
)
from hospitality.platform.staff_passkeys import confirmation_refused, prove_password
from hospitality.platform.staff_password_reset import password_set_by_link_at
from hospitality.platform.staff_push import PushMessage
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_staff_login
from hospitality.shared.ports.web_push import web_push_or_none

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

COLLEAGUE_PUSH_TITLE: Final = "Подтверждено вашим паролем"
COLLEAGUE_UNRECORDED_PUSH_TITLE: Final = "Введён ваш пароль"


def colleague_notice_text(what: str, moment: str, *, recorded: bool = True) -> str:
    """Текст пуша подписанту; `what` — что подтверждали, без имён и сумм: пуш видно
    на заблокированном экране."""
    outcome = "" if recorded else " Действие не записано."
    return (
        f"{what} — на общем экране, {moment}.{outcome} "
        "Это не вы? Скажите менеджеру и попросите новый пароль."
    )


def _refused(reason: str, staff: StaffContext, signer_user_id: uuid.UUID) -> AppError:
    logger.warning(
        "staff.colleague_confirmation_refused",
        reason=reason,
        user_id=str(signer_user_id),
        session_user_id=str(staff.user_id),
    )
    return confirmation_refused(reason)


async def _signer_login(
    staff: StaffContext, subject: ConfirmationSubject, signer_user_id: uuid.UUID
) -> str:
    """Можно ли этому сотруднику подтвердить это здесь — и его логин в этом отеле."""
    require_own_tenant(staff, subject)
    if not subject.shared_screen:
        raise _refused("shared_screen", staff, signer_user_id)
    if signer_user_id == staff.user_id:
        raise _refused("signer", staff, signer_user_id)
    async with platform_session_scope() as session:
        external_ids = list(
            await session.scalars(
                select(UserIdentity.external_id)
                .join(User, User.id == UserIdentity.user_id)
                .join(TenantMembership, TenantMembership.user_id == User.id)
                .where(
                    User.id == signer_user_id,
                    User.status == UserStatus.ACTIVE,
                    User.is_platform_admin.is_(False),
                    TenantMembership.tenant_id == staff.tenant_id,
                    TenantMembership.status == MembershipStatus.ACTIVE,
                    UserIdentity.kind == UserIdentityKind.PASSWORD,
                )
            )
        )
    for external_id in external_ids:
        parsed = parse_password_external_id(external_id)
        if parsed is not None and parsed[0] == staff.tenant_id:
            return parsed[1]
    raise _refused("signer", staff, signer_user_id)


async def begin_colleague_confirmation(
    staff: StaffContext, subject: ConfirmationSubject, signer_user_id: uuid.UUID
) -> ConfirmationRequest:
    """Вызов для подписанта в сессии `staff` — на 5 минут, только паролем.

    Отказы — ERR-AUTH-017: `shared_screen` — действие не для общего экрана, `signer` — этот
    человек подтвердить здесь не может; Redis недоступен — `unavailable` (503)."""
    await _signer_login(staff, subject, signer_user_id)
    challenge_id = await put_challenge(
        subject, secrets.token_bytes(32), user_id=signer_user_id, session_id=staff.session_id
    )
    return ConfirmationRequest(challenge_id=challenge_id, options_json=None)


async def confirm_with_colleague_password(
    staff: StaffContext,
    subject: ConfirmationSubject,
    *,
    signer_user_id: uuid.UUID,
    challenge_id: str,
    password: str,
) -> ConfirmationProof:
    """Подтвердить паролем подписанта в чужой сессии `staff`; сессия не меняется.

    Вызов гасится до сверки, как у ключа устройства: нет его — `expired`, каким бы ни был
    пароль. Ошибся — новый вызов (окно берёт его на каждую отправку). Не подошёл —
    ERR-AUTH-017 (`password`), исчерпан бюджет — ERR-AUTH-006."""
    login = await _signer_login(staff, subject, signer_user_id)
    await take_challenge(subject, challenge_id, user_id=signer_user_id, session_id=staff.session_id)

    async def reserve() -> LoginAttempt:
        return await reserve_colleague_attempt(staff.tenant_id, signer_user_id, staff.session_id)

    if not await prove_password(signer_user_id, staff.tenant_id, login, password, reserve):
        record_staff_login("rejected")
        raise _refused("password", staff, signer_user_id)
    proof = ConfirmationProof(
        method=ConfirmationMethod.PASSWORD,
        nonce=challenge_id,
        confirmed_at=utc_now(),
        password_reset_at=await password_set_by_link_at(signer_user_id, staff.tenant_id, login),
        session_user_id=staff.user_id,
    )
    log_confirmed(signer_user_id, subject, proof)
    return proof


async def announce_colleague_confirmation(
    tenant_id: uuid.UUID, signer_user_id: uuid.UUID, what: str, *, url: str, recorded: bool = True
) -> int:
    """Пуш подписанту на все его телефоны; число доставленных. `recorded=False` — пароль
    подошёл, а действие не записалось.

    Сбой не поднимается выше: исход действия он не меняет. Пуша на контуре нет — ничего."""
    if web_push_or_none() is None:
        return 0
    try:
        moment = format_moment(utc_now(), await hotel_timezone(tenant_id))
        message = PushMessage(
            title=COLLEAGUE_PUSH_TITLE if recorded else COLLEAGUE_UNRECORDED_PUSH_TITLE,
            body=colleague_notice_text(what, moment, recorded=recorded),
            url=url,
            # Метка на каждое подтверждение своя: второе не прячет первое.
            tag=f"colleague-confirm-{uuid.uuid4()}",
        )
        result = await push_to_account(signer_user_id, message)
    except Exception:
        # WARNING, а не ERROR: ERROR унёс бы в Sentry тело запроса (#433).
        logger.warning("staff.colleague_notice_failed", user_id=str(signer_user_id), exc_info=True)
        return 0
    logger.info(
        "staff.colleague_notice_sent",
        user_id=str(signer_user_id),
        recorded=recorded,
        subscriptions=result.subscriptions,
        delivered=result.delivered,
    )
    return result.delivered
