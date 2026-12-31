"""Редакции записки на карточке и печатном листе (spec 0095 §6, §8; PR 4б серии #1397, #1957):
текст последней редакции с выделенными изменениями против предыдущей, строка о ней, «Прежние
редакции» целиком и «ред. k» у каждой подписи. В архиве прежняя редакция — приложение: свой лист
с подписями, поставленными под ней (§5.2, `edition_card`).

Подпись под ранней редакцией не выглядит согласием с поздней (юрпозиция §7): у каждой строки
листа — номер её редакции, внизу листа — строка об этом. «Что исправить» — переписка доработки
(как вопросы): на карточке — участникам, ознакомляемому модуль его не отдаёт, на печать и в
архив не идёт; кто правил и по чьему поручению — идёт.
"""

from __future__ import annotations

import uuid
from datetime import datetime, tzinfo
from typing import Any

from hospitality.modules.memos import api as memos_api
from hospitality.platform.staff_confirm import ConfirmationMethod
from hospitality.staff_portal import memos_deposit, memos_diff
from hospitality.staff_portal import memos_revision_texts as rtexts
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.checkin import format_local
from hospitality.staff_portal.memos import confirmation_line, confirmation_parts
from hospitality.staff_portal.memos_people import Person, participant_name, person_name


def has_revisions(card: memos_api.MemoCard) -> bool:
    """Редакции есть — значит, текст после отправки правили (у прочих записок пусто)."""
    return len(card.revisions) > 1


def row_tag(card: memos_api.MemoCard, row: memos_api.SignatureRead) -> str | None:
    """«ред. k» у ответившей строки листа записки с редакциями; без редакций — None."""
    if not has_revisions(card) or row.signed_at is None:
        return None
    return rtexts.ROW_TAG.format(number=row.revision)


def approval_tags(
    card: memos_api.MemoCard, row: memos_api.SignatureRead, zone: tzinfo
) -> list[str]:
    """Что сказал утверждающий о правках после своей подписи — у его последней подписанной строки
    (§5.2): подтвердил — способом, ещё нет — «не подтверждена». У остальных — пусто."""
    own = [r for r in card.signatures if r.user_id == row.user_id and r.signed_at is not None]
    if not own or row is not own[-1]:
        return []
    return [
        rtexts.AWAITING_TAG.format(number=item.revision)
        if item.method is None or item.signed_at is None
        else rtexts.APPROVED_TAG.format(
            number=item.revision, method=_confirmed(item, item.method, item.signed_at, zone)
        )
        for item in card.approvals
        if item.user_id == row.user_id
    ]


def _editor(people: dict[uuid.UUID, Person], revision: memos_api.MemoRevisionRead) -> str:
    """Правивший — снимком на момент правки, без снимка — нынешним именем."""
    return revision.editor_name or person_name(people, revision.editor_id)


def revision_line(
    card: memos_api.MemoCard,
    revision: memos_api.MemoRevisionRead,
    people: dict[uuid.UUID, Person],
    zone: tzinfo,
) -> str:
    """«Редакция k от … — правил(а) …» (+ «по поручению …»); редакция 1 — отправка автора."""
    when = format_local(revision.edited_at, zone) if revision.edited_at is not None else ""
    if revision.number == 1:
        author = participant_name(people, card.signatures, card.author_id)
        return rtexts.FIRST_LINE.format(when=when, name=author)
    line = rtexts.REVISION_LINE.format(
        number=revision.number, when=when, name=_editor(people, revision)
    )
    if revision.assigned_by_id is not None:
        line += rtexts.BY_ASSIGNMENT.format(name=person_name(people, revision.assigned_by_id))
    return line


def _method(revision: memos_api.MemoRevisionRead, zone: tzinfo) -> str:
    """Способ подтверждения правившего с оговорками — как у строки листа; у редакции 1 —
    пусто: её подтверждение — строка автора в листе."""
    if revision.method is None or revision.edited_at is None:
        return ""
    return _confirmed(revision, revision.method, revision.edited_at, zone)


def _confirmed(
    item: memos_api.MemoRevisionRead | memos_api.RevisionApprovalRead,
    method: ConfirmationMethod,
    moment: datetime,
    zone: tzinfo,
) -> str:
    parts = confirmation_parts(
        method,
        item.proof_status,
        password_reset_at=item.password_reset_at,
        key_reset_revoked_at=item.key_reset_revoked_at,
        key_bound_after_reset_at=item.key_bound_after_reset_at,
        mismatch=texts.BY_MISMATCH,
        zone=zone,
    )
    return confirmation_line(parts, moment, zone)


def _fields(record: memos_api.DepositRecord | None) -> list[tuple[str, str]]:
    return memos_deposit.field_rows(record) if record is not None else []


def field_changes(
    before: memos_api.DepositRecord | None, after: memos_api.DepositRecord | None
) -> list[dict[str, str | None]]:
    """Поля и расчёт последней редакции; изменившееся — с прежним значением (`was`)."""
    old = dict(_fields(before))
    return [
        {"label": label, "value": value, "was": old.get(label) if old.get(label) != value else None}
        for label, value in _fields(after)
    ]


def _previous(
    card: memos_api.MemoCard,
    people: dict[uuid.UUID, Person],
    zone: tzinfo,
    *,
    with_notes: bool,
) -> list[dict[str, Any]]:
    """Прежние редакции целиком, от поздней к ранней."""
    return [
        {
            "number": revision.number,
            "line": revision_line(card, revision, people, zone),
            "method": _method(revision, zone),
            "note": (
                rtexts.TASK_NOTE.format(note=revision.note)
                if with_notes and revision.note
                else None
            ),
            "paragraphs": memos_diff.lines(revision.body),
            "fields": _fields(revision.deposit),
        }
        for revision in reversed(card.revisions[:-1])
    ]


def card_block(
    card: memos_api.MemoCard, people: dict[uuid.UUID, Person], zone: tzinfo
) -> dict[str, Any] | None:
    """Карточка: текст последней редакции с изменениями, поля с прежними значениями, строка
    о редакции и «Прежние редакции»; без редакций — None."""
    if not has_revisions(card):
        return None
    latest, previous = card.revisions[-1], card.revisions[-2]
    return {
        "number": latest.number,
        "line": revision_line(card, latest, people, zone),
        "method": _method(latest, zone),
        "note": rtexts.TASK_NOTE.format(note=latest.note) if latest.note else None,
        "diff_hint": rtexts.DIFF_HINT.format(number=previous.number),
        "paragraphs": memos_diff.paragraphs(previous.body, latest.body),
        "fields": field_changes(previous.deposit, latest.deposit),
        "previous_title": rtexts.PREVIOUS,
        "previous": _previous(card, people, zone, with_notes=True),
    }


def edition_card(card: memos_api.MemoCard, number: int) -> memos_api.MemoCard:
    """Записка, какой она была редакцией `number`: её заголовок, текст, поля и вложения и подписи,
    поставленные под ней (§5.2). Ознакомление и исполнение — о последней редакции, их здесь нет."""
    revision = next(item for item in card.revisions if item.number == number)
    return card.model_copy(
        update={
            "title": revision.title,
            "body": revision.body,
            "deposit": revision.deposit,
            "attachments": revision.attachments,
            "attachments_count": len(revision.attachments),
            "revision": number,
            "revisions": [],
            "approvals": [],
            "signatures": [
                row
                for row in card.signatures
                if row.signed_at is not None and row.revision == number
            ],
            "acknowledgements": [],
            "execution": None,
        }
    )


def attached_editions(card: memos_api.MemoCard, zone: tzinfo) -> list[dict[str, Any]]:
    """Прежние редакции строками «Приложений» — после файлов, по порядку (§5.2)."""
    lines = []
    for place, revision in enumerate(card.revisions[:-1], start=len(card.attachments) + 1):
        day = format_local(revision.edited_at, zone)[:10] if revision.edited_at is not None else ""
        name = rtexts.FIRST_EDITION if revision.number == 1 else rtexts.NEXT_EDITION
        lines.append({"position": place, "name": name.format(number=revision.number, day=day)})
    return lines


def paper_block(
    card: memos_api.MemoCard,
    people: dict[uuid.UUID, Person],
    zone: tzinfo,
    *,
    with_previous: bool,
) -> dict[str, Any] | None:
    """Лист печати и архива: изменения в тексте, строка о редакции, «ПРЕЖНИЕ РЕДАКЦИИ» (в архиве они
    приложены своими листами — `with_previous` False) и строка внизу листа. «Что исправить» на
    бумагу не идёт — это переписка доработки."""
    if not has_revisions(card):
        return None
    latest, previous = card.revisions[-1], card.revisions[-2]
    return {
        "line": revision_line(card, latest, people, zone),
        "diff_hint": rtexts.DIFF_HINT.format(number=previous.number),
        "paragraphs": memos_diff.paragraphs(previous.body, latest.body),
        "previous_title": rtexts.PREVIOUS_PAPER,
        "previous": _previous(card, people, zone, with_notes=False) if with_previous else [],
        "tail": rtexts.PAPER_TAIL,
    }
