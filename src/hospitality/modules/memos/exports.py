"""Строки журнала выгрузок архива для показа (spec 0088 §5): хранителю во вкладке и
участнику на карточке его записки.

Доказательство расшифровано и проверено против отеля и месяца строки (у выгрузки за
период — против её дат и отбора, §3.1): показ называет
способ подтверждения и сброс пароля, как лист подписей (spec 0077 §4). Выгрузку суперадмина
(#1358) строка помечает: в списке сотрудников его нет, и кабинет назвал бы его ушедшим.
"""

from __future__ import annotations

from collections.abc import Sequence

from hospitality.modules.memos.codec import export_proof, export_subject
from hospitality.modules.memos.models import MemoArchiveExport
from hospitality.modules.memos.proofs import proof_fields, proof_keys
from hospitality.modules.memos.schemas import ArchiveExportDetail
from hospitality.platform.staff_memo_archive import superadmin_ids


async def read_exports(rows: Sequence[MemoArchiveExport]) -> list[ArchiveExportDetail]:
    """Выгрузки в порядке строк; зовётся после транзакции чтения — проверка открывает свои."""
    proofs = [export_proof(row) for row in rows]
    keys = await proof_keys(proofs)
    superadmins = await superadmin_ids({row.user_id for row in rows})
    return [
        ArchiveExportDetail.model_validate(
            {
                "month": row.month,
                "user_id": row.user_id,
                "exported_at": row.exported_at,
                "memo_count": row.memo_count,
                "sha256": row.sha256,
                "method": stored.method,
                "by_superadmin": row.user_id in superadmins,
                "selection": row.selection,
                **await proof_fields(export_subject(row), stored, row.user_id, keys),
            }
        )
        for row, stored in zip(rows, proofs, strict=True)
    ]
