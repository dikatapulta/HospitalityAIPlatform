"""Доказательства подписей и проверка без программы — часть файла архива (spec 0088 §4.1).

`доказательства/<номер>.json` — подтверждённое и доказательства листа записки из модуля
(`MemoEvidence`) с нынешними именами, редакции записки с подтверждениями правивших и утверждающих
(spec 0095 §5.2, §6) и вложения: имя, путь в `вложения/`, размер и сумма (spec 0077 §5.2);
`проверка.py` — исходник `memos_archive_verify.py` как есть; `как-проверить.html` — шаги и чего
подпись не доказывает. Состав JSON читает проверка: меняется он — растёт её `FORMAT`.

Путь вложения — `вложения/<номер>/<место> <имя>`: место — номер в «Приложениях» листа и
разводит одинаковые имена, а знаков, которых не примет папка Windows, в имени файла нет.
Подписанное имя — в доказательствах как есть. Прежняя редакция — приложение (spec 0095 §5.2): её
лист с подписями и файлы, которых в последней уже нет, лежат в `вложения/<номер>/редакция <k>/`;
файл, оставшийся в записке, второй раз не кладётся — «editions» называет его путь.
"""

from __future__ import annotations

import json
import re
import uuid
from collections import Counter
from collections.abc import Iterable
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
ATTACHMENTS_DIR: Final = verify.ATTACHMENTS_DIR
EDITION: Final = "редакция {number}"

_UNSAFE_IN_NAME: Final = re.compile(r"[^\w-]+")
# Знаки, которых не примет имя файла в Windows, и управляющие.
_UNSAFE_IN_FILE: Final = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
# Имя файла вложения в папке архива — с запасом под путь распаковки в Windows (260 знаков).
_FILE_NAME_MAX: Final = 100

# Порядок в колонке «Подтверждения» — от крепкого к слабому.
_PROOF_ORDER: Final = (
    ProofStatus.VERIFIED,
    ProofStatus.PASSWORD_ONLY,
    ProofStatus.DISOWNED,
    ProofStatus.MISMATCH,
)


def file_stem(number: str) -> str:
    """«СЗ-2026/14» → «СЗ-2026-14»: имя не уводит из папки архива."""
    return _UNSAFE_IN_NAME.sub("-", number)


def memo_stem(memo: memos_api.MemoCard) -> str:
    # Завершённая записка отправлена, а номер выдаёт отправка (spec 0077 §3.2).
    return file_stem(memo.number or str(memo.id))


def attachment_path(memo: memos_api.MemoCard, attachment: memos_api.MemoAttachmentRead) -> str:
    """`вложения/СЗ-2026-14/1 КП_мебель.pdf` (spec 0088 §4)."""
    return f"{ATTACHMENTS_DIR}/{memo_stem(memo)}/{_file_name(attachment)}"


def _file_name(attachment: memos_api.MemoAttachmentRead) -> str:
    name = _UNSAFE_IN_FILE.sub("_", attachment.name).strip().rstrip(".")
    stem, dot, extension = name.rpartition(".")
    if len(name) > _FILE_NAME_MAX:
        keep = _FILE_NAME_MAX - len(extension) - 1
        name = f"{stem[:keep].rstrip()}.{extension}" if dot and keep > 0 else name[:_FILE_NAME_MAX]
    return f"{attachment.position} {name}"


def edition_dir(memo: memos_api.MemoCard, number: int) -> str:
    return f"{ATTACHMENTS_DIR}/{memo_stem(memo)}/{EDITION.format(number=number)}"


def edition_sheet_path(memo: memos_api.MemoCard, number: int) -> str:
    """`вложения/СЗ-2026-14/редакция 1/СЗ-2026-14 редакция 1.html` — её лист с подписями."""
    name = f"{memo_stem(memo)} {EDITION.format(number=number)}.html"
    return f"{edition_dir(memo, number)}/{name}"


def attachment_paths(memo: memos_api.MemoCard) -> dict[uuid.UUID, str]:
    """Где в архиве лежит каждый файл записки, всех редакций: из последней — на прежнем месте,
    убранный — в папке последней из редакций, где он был."""
    paths = {
        file.id: f"{edition_dir(memo, revision.number)}/{_file_name(file)}"
        for revision in memo.revisions[:-1]
        for file in revision.attachments
    }
    return paths | {file.id: attachment_path(memo, file) for file in memo.attachments}


def _files_json(
    files: Iterable[memos_api.MemoAttachmentRead], paths: dict[uuid.UUID, str]
) -> list[dict[str, Any]]:
    return [
        {
            "position": file.position,
            "name": file.name,
            "path": paths[file.id],
            "size_bytes": file.size_bytes,
            "sha256": file.sha256,
        }
        for file in files
    ]


def evidence_json(memo: memos_api.ArchivedMemo, people: dict[uuid.UUID, Person]) -> bytes:
    """Файл доказательств записки; имена — на день подписи или отметки (#1335), у не
    ответивших и не отметивших — нынешние; ключ подписывает id учётки. Строки доказательств —
    в порядке листа, ознакомление — по id (spec 0077 §13.6)."""
    evidence: dict[str, Any] = memo.evidence.model_dump(mode="json")
    for row, signature in zip(evidence["signatures"], memo.signatures, strict=True):
        row["name"] = row_name(people, signature)
    for row, ack in zip(evidence["acknowledgements"], memo.acknowledgements, strict=True):
        row["name"] = ack.signer_name or person_name(people, ack.user_id)
    # Редакции 2… (spec 0095 §6): кто правил — снимком на день правки, по чьему поручению.
    edited = {revision.number: revision for revision in memo.revisions}
    for row in evidence["revisions"]:
        revision = edited[row["number"]]
        row["name"] = revision.editor_name or person_name(people, revision.editor_id)
        assigned = revision.assigned_by_id
        row["assigned_by_name"] = person_name(people, assigned) if assigned else None
    # Утверждающие (§5.2 там же): имя — снимком на день подтверждения.
    for row, approval in zip(evidence["approvals"], memo.approvals, strict=True):
        row["name"] = approval.signer_name or person_name(people, approval.user_id)
    # Отметки исполнения (spec 0117 §8): имя — снимком на день отметки.
    history = memo.execution.history if memo.execution is not None else []
    for row, mark in zip(evidence["executions"], history, strict=True):
        row["name"] = mark.signer_name
    paths = attachment_paths(memo)
    payload = {
        "format": ARCHIVE_FORMAT,
        "number": memo.number,
        "content_intact": memo.content_intact,
        "execution_intact": memo.execution.intact if memo.execution is not None else None,
        # «Взамен»: сама ссылка подписана в новой записке, здесь — номера, и обратный тоже.
        "based_on_number": memo.based_on_number,
        "replaced_by_number": memo.replaced_by_number,
        **evidence,
        "attachments": _files_json(memo.attachments, paths),
        # Прежние редакции — приложениями: лист с подписями и файлы каждой (spec 0095 §5.2).
        "editions": [
            {
                "number": revision.number,
                "sheet": edition_sheet_path(memo, revision.number),
                "attachments": _files_json(revision.attachments, paths),
            }
            for revision in memo.revisions[:-1]
        ],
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
        oldest_format=verify.OLDEST_FORMAT,
        script=VERIFY_SCRIPT,
        evidence_dir=EVIDENCE_DIR,
        attachments_dir=ATTACHMENTS_DIR,
        checksums=verify.CHECKSUMS,
        answers={
            "ok": verify.OK,
            "bad": verify.BAD,
            "password": verify.BY_PASSWORD,
            "disowned": verify.DISOWNED,
            "no_answer": verify.NO_ANSWER,
            "not_marked": verify.NOT_MARKED,
            "not_approved": verify.NOT_APPROVED,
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
