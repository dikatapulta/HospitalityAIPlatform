"""Открытый ключ устройства и запись о его привязке — для проверки подписи без программы
(spec 0088 §4.1, #1240).

`staff_confirm.verify_proof` проверяет подпись внутри программы и ключа наружу не отдаёт.
Архив записок несёт доказательства вместе с ключом, поэтому здесь ключ читается в виде,
который понимает любая криптобиблиотека: SubjectPublicKeyInfo (DER) и алгоритм COSE
вместо CBOR, в котором его прислал браузер.

Погашенный ключ отдаётся наравне с действующим: им проверяются прошлые подписи. Строки
`staff_passkeys` не удаляет ничто — отвязка, новый пароль, отключение и стирание только
ставят `revoked_at` (`staff_passkeys._revoke`), а учётки не удаляются (ADR-008 §1).
Чей ключ — решает вызывающий: id приходят из доказательств листа, и ключ чужой учётки
подписи не подтверждает.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection

from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from pydantic import AwareDatetime, BaseModel, ConfigDict
from sqlalchemy import select
from webauthn.helpers import bytes_to_base64url, decode_credential_public_key
from webauthn.helpers.decoded_public_key_to_cryptography import decoded_public_key_to_cryptography

from hospitality.platform.staff_passkeys import StaffPasskey
from hospitality.shared.db import platform_session_scope
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


class PasskeyRecord(BaseModel):
    """Ключ устройства сотрудника для внешней проверки; закрытого ключа у сервера нет."""

    model_config = ConfigDict(frozen=True)

    user_id: uuid.UUID
    public_key: str  # SubjectPublicKeyInfo, DER, base64url
    algorithm: int  # COSE: -7 ES256, -8 EdDSA, -257 RS256
    device_label: str
    bound_at: AwareDatetime
    revoked_at: AwareDatetime | None
    revoked_reason: str | None  # `staff_passkeys.PasskeyRevokeReason`


async def passkey_records(passkey_ids: Collection[uuid.UUID]) -> dict[uuid.UUID, PasskeyRecord]:
    """Ключи по id — и погашенные; неизвестный и нечитаемый в ответ не попадают."""
    if not passkey_ids:
        return {}
    async with platform_session_scope() as session:
        rows = list(
            await session.scalars(select(StaffPasskey).where(StaffPasskey.id.in_(set(passkey_ids))))
        )
    records: dict[uuid.UUID, PasskeyRecord] = {}
    for row in rows:
        try:
            decoded = decode_credential_public_key(row.public_key)
            key = decoded_public_key_to_cryptography(decoded)
        except Exception as exc:  # испорченная строка: подпись не сходится и у `verify_proof`
            logger.warning(
                "staff.passkey_unreadable", passkey_id=str(row.id), error_type=type(exc).__name__
            )
            continue
        records[row.id] = PasskeyRecord(
            user_id=row.user_id,
            public_key=bytes_to_base64url(
                key.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
            ),
            algorithm=int(decoded.alg),
            device_label=row.device_label,
            bound_at=row.created_at,
            revoked_at=row.revoked_at,
            revoked_reason=row.revoked_reason,
        )
    return records
