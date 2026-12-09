"""Доказательства подписей и проверка без программы — часть файла архива (spec 0088 §4.1).

`доказательства/<номер>.json` — подтверждённое и доказательства листа записки из модуля
(`MemoEvidence`) с нынешними именами; `проверка.py` — исходник `memos_archive_verify.py`
как есть; `как-проверить.html` — шаги и чего подпись не доказывает. Состав JSON читает
проверка: меняется он — растёт её `FORMAT`.
"""

from __future__ import annotations

import json
import uuid
from collections import Counter
from pathlib import Path
from typing import Any, Final

from hospitality.modules.memos import api as memos_api
from hospitality.platform.staff_confirm import ProofStatus
from hospitality.staff_portal import memos_archive_verify as verify
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.memos_people import Person, person_name, row_name
from hospitality.staff_portal.rendering import render_page

ARCHIVE_FORMAT: Final = verify.FORMAT
EVIDENCE_DIR: Final = verify.EVIDENCE_DIR
VERIFY_SCRIPT: Final = "проверка.py"
VERIFY_GUIDE: Final = "как-проверить.html"

# Порядок в колонке «Подтверждения» — от крепкого к слабому.
_PROOF_ORDER: Final = (
    ProofStatus.VERIFIED,
    ProofStatus.PASSWORD_ONLY,
    ProofStatus.DISOWNED,
    ProofStatus.MISMATCH,
)


def evidence_json(memo: memos_api.ArchivedMemo, people: dict[uuid.UUID, Person]) -> bytes:
    """Файл доказательств записки; имена — на день подписи или отметки (#1335), у не
    ответивших и не отметивших — нынешние; ключ подписывает id учётки. Строки доказательств —
    в порядке листа, ознакомление — по id (spec 0077 §13.6)."""
    evidence: dict[str, Any] = memo.evidence.model_dump(mode="json")
    for row, signature in zip(evidence["signatures"], memo.signatures, strict=True):
        row["name"] = row_name(people, signature)
    for row, ack in zip(evidence["acknowledgements"], memo.acknowledgements, strict=True):
        row["name"] = ack.signer_name or person_name(people, ack.user_id)
    payload = {
        "format": ARCHIVE_FORMAT,
        "number": memo.number,
        "content_intact": memo.content_intact,
        **evidence,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2).encode()


def verify_script() -> bytes:
    """Исходник проверки — тот самый, который гоняют тесты."""
    return Path(verify.__file__).read_bytes()


def guide_page(*, hotel: str, title: str) -> bytes:
    """`как-проверить.html`: ответы и имена файлов — из самой проверки."""
    return render_page(
        "memo_archive_verify.html",
        hotel=hotel,
        title=title,
        format=ARCHIVE_FORMAT,
        script=VERIFY_SCRIPT,
        evidence_dir=EVIDENCE_DIR,
        checksums=verify.CHECKSUMS,
        answers={
            "ok": verify.OK,
            "bad": verify.BAD,
            "password": verify.BY_PASSWORD,
            "disowned": verify.DISOWNED,
            "no_answer": verify.NO_ANSWER,
            "not_marked": verify.NOT_MARKED,
        },
    ).encode()


def confirmations_cell(memo: memos_api.ArchivedMemo) -> str:
    """Ячейка реестра: сколько подписей чем подтверждено и привязано ли это к тексту."""
    counts = Counter(row.proof_status for row in memo.signatures)
    return "; ".join(
        f"{texts.ARCHIVE_PROOFS[status]}: {counts[status]}"
        for status in _PROOF_ORDER
        if counts[status]
    )
