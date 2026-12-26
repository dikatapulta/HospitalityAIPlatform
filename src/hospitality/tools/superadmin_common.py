"""Общее команд суперадмина и оператора платформы (`tools/superadmin`, spec 0044 §8, spec 0097 §2).

Ошибка ввода, подтверждение второго фактора кодом из приложения и гашение сессий —
одни у обеих учёток. Отдельным модулем, чтобы `superadmin_operator` не импортировал
CLI по кругу.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.platform.models import StaffSession
from hospitality.platform.totp import generate_secret, matching_step, provisioning_uri
from hospitality.shared.db import utc_now

# Показать QR и ключ, вернуть введённый код. Инъекция — тесты подставляют
# «приложение», которое само считает код из секрета.
AskCode = Callable[[str, str], str]


class SuperadminError(Exception):
    """Ошибка ввода оператора: понятный текст вместо трассировки (канон checkin)."""


def confirmed_factor(login: str, scope: str, ask_code: AskCode) -> tuple[str, int]:
    """Новый секрет, показ QR и подтверждение кодом; (секрет, принятый шаг).
    `scope` — подпись учётки в приложении: код отеля или «operator». Код не подошёл —
    ничего не записано: неправильно отсканированный QR не запирает основателя."""
    secret = generate_secret()
    uri = provisioning_uri(secret, account=f"{login} ({scope})")
    step = matching_step(secret, ask_code(secret, uri), now=utc_now(), last_used_step=None)
    if step is None:
        raise SuperadminError(
            "Код не подошёл — ничего не записано. Проверьте, что время на телефоне "
            "ставится автоматически, и запустите команду заново."
        )
    return secret, step


async def revoke_sessions(session: AsyncSession, user_id: uuid.UUID) -> None:
    """Погасить все живые сессии учётки (потеря телефона, новый пароль)."""
    await session.execute(
        update(StaffSession)
        .where(StaffSession.user_id == user_id, StaffSession.revoked_at.is_(None))
        .values(revoked_at=utc_now())
    )
