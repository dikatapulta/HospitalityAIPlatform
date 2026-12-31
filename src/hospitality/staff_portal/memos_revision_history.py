"""Редакции записки на карточке и печатном листе (spec 0095 §5.2, §6, §8; #1397, #1957):
последняя редакция с выделенными изменениями — заголовок и текст по словам, поля, файлы, — строка
о ней, «Прежние редакции» и «ред. k» у каждой подписи. На карточке изменения — с той редакции, под
которой стоит подпись вошедшего (`base_edition`): утверждающему и подписавшим раньше видно всё, что
сделали после них, а не только последнюю правку. На печати и в архиве прежняя редакция — приложение:
свой лист с подписями, поставленными под ней (`edition_card`).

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
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_confirm import ConfirmationMethod
from hospitality.staff_portal import memos_acks, memos_attachments, memos_deposit, memos_diff
from hospitality.staff_portal import memos_revision_texts as rtexts
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.checkin import format_local
from hospitality.staff_portal.memos import card_href, confirmation_line, confirmation_parts
from hospitality.staff_portal.memos_people import Person, participant_name, person_name


def has_revisions(card: memos_api.MemoCard) -> bool:
    """Редакции есть — значит, текст после отправки правили (у прочих записок пусто)."""
    return len(card.revisions) > 1


def _approval_tags(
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


def row_tags(card: memos_api.MemoCard, row: memos_api.SignatureRead, zone: tzinfo) -> list[str]:
    """«ред. k» у ответившей строки листа записки с редакциями и ответ утверждающего о правках
    после неё; без редакций — пусто."""
    if not has_revisions(card) or row.signed_at is None:
        return []
    return [rtexts.ROW_TAG.format(number=row.revision), *_approval_tags(card, row, zone)]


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


def revision_method(revision: memos_api.MemoRevisionRead, zone: tzinfo) -> str:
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


def _confirmed_numbers(card: memos_api.MemoCard, user_id: uuid.UUID) -> list[int]:
    """Под какими редакциями стоит его имя: подписи, подтверждения правок и свои правки."""
    return [
        *(r.revision for r in card.signatures if r.user_id == user_id and r.signed_at is not None),
        *(a.revision for a in card.approvals if a.user_id == user_id and a.signed_at is not None),
        *(e.number for e in card.revisions[1:] if e.editor_id == user_id),
    ]


def base_edition(card: memos_api.MemoCard, user_id: uuid.UUID) -> memos_api.MemoRevisionRead:
    """С какой редакцией сравнивать последнюю для вошедшего: с последней, что он подтвердил;
    поручившему — с той, какую он отдал на доработку, хоть бы её правили трое; остальным — с
    предыдущей."""
    earlier = card.revisions[:-1]
    seen = max(_confirmed_numbers(card, user_id), default=card.revision)
    if seen >= card.revision:
        seen = card.revision - 1
        for revision in reversed(card.revisions[1:]):
            if revision.assigned_by_id != user_id:
                break
            seen = revision.number - 1
    return next((item for item in reversed(earlier) if item.number <= seen), earlier[0])


def changed_notice(card: memos_api.MemoCard, user_id: uuid.UUID) -> str | None:
    """«В записку … внесены изменения. Ваша подпись осталась под …» — подписавшему раньше, кроме
    утверждающего, которого ещё ждут: у него своя просьба (`memos_revisions.approval_block`)."""
    signed = [r.revision for r in card.signatures if r.user_id == user_id and r.signed_at]
    if (
        not signed
        or user_id in card.unapproved_ids
        or max(_confirmed_numbers(card, user_id)) >= card.revision
    ):
        return None
    return f"{rtexts.changed_after(card.number, max(signed))}."


def _edition_name(revision: memos_api.MemoRevisionRead, zone: tzinfo) -> str:
    """«Первая редакция от 31.12.2026, с подписями» — строка «Приложений» (§5.2)."""
    day = format_local(revision.edited_at, zone)[:10] if revision.edited_at is not None else ""
    name = rtexts.FIRST_EDITION if revision.number == 1 else rtexts.NEXT_EDITION
    return name.format(number=revision.number, day=day)


def _edition_href(staff: StaffContext, card: memos_api.MemoCard, number: int) -> str | None:
    """Лист редакции с подписями — страницей печати; ознакомляемому печати нет (§13.4)."""
    if not memos_acks.can_print(staff, card):
        return None
    return f"{card_href(staff, card.id)}/print?edition={number}"


def _previous(
    staff: StaffContext, card: memos_api.MemoCard, people: dict[uuid.UUID, Person], zone: tzinfo
) -> list[dict[str, Any]]:
    """Прежние редакции целиком, от поздней к ранней; файлы — ссылками."""
    return [
        {
            "number": revision.number,
            "line": revision_line(card, revision, people, zone),
            "method": revision_method(revision, zone),
            "note": rtexts.TASK_NOTE.format(note=revision.note) if revision.note else None,
            "title": revision.title if revision.title != card.title else None,
            "paragraphs": memos_diff.lines(revision.body),
            "fields": _fields(revision.deposit),
            "files": [
                memos_attachments.card_row(staff, card, file) for file in revision.attachments
            ],
            "href": _edition_href(staff, card, revision.number),
        }
        for revision in reversed(card.revisions[:-1])
    ]


def card_block(
    staff: StaffContext, card: memos_api.MemoCard, people: dict[uuid.UUID, Person], zone: tzinfo
) -> dict[str, Any] | None:
    """Карточка: последняя редакция с изменениями, строка о ней и «Прежние редакции»; без
    редакций — None."""
    if not has_revisions(card):
        return None
    latest, base = card.revisions[-1], base_edition(card, staff.user_id)
    return {
        "number": latest.number,
        "notice": changed_notice(card, staff.user_id),
        "line": revision_line(card, latest, people, zone),
        "method": revision_method(latest, zone),
        "note": rtexts.TASK_NOTE.format(note=latest.note) if latest.note else None,
        "diff_hint": rtexts.DIFF_HINT.format(number=base.number),
        "title_label": rtexts.TITLE_CHANGED,
        "title": (
            [{"gone": False, "parts": memos_diff.words(base.title, latest.title)}]
            if base.title != latest.title
            else None
        ),
        "paragraphs": memos_diff.paragraphs(base.body, latest.body),
        "fields": field_changes(base.deposit, latest.deposit),
        "previous_title": rtexts.PREVIOUS,
        "previous": _previous(staff, card, people, zone),
        "open_label": rtexts.EDITION_OPEN,
    }


def card_files(
    staff: StaffContext, card: memos_api.MemoCard, zone: tzinfo
) -> dict[str, Any] | None:
    """«Вложения» карточки: файлы последней редакции, что из них добавили и убрали с редакции
    вошедшего, и прежние редакции — приложениями сами (§5.2)."""
    if not has_revisions(card):
        return memos_attachments.card_block(staff, card)
    base = base_edition(card, staff.user_id)
    before = {file.id for file in base.attachments}
    now = {file.id for file in card.attachments}
    return memos_attachments.card_block(
        staff,
        card,
        tags={file_id: rtexts.FILE_ADDED for file_id in now - before},
        gone=[
            {**memos_attachments.card_row(staff, card, file), "gone": rtexts.FILE_REMOVED}
            for file in base.attachments
            if file.id not in now
        ],
        editions=[
            {
                "name": _edition_name(revision, zone),
                "href": _edition_href(staff, card, revision.number),
            }
            for revision in card.revisions[:-1]
        ],
    )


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
    return [
        {"position": place, "number": revision.number, "name": _edition_name(revision, zone)}
        for place, revision in enumerate(card.revisions[:-1], start=len(card.attachments) + 1)
    ]


def paper_block(
    card: memos_api.MemoCard, people: dict[uuid.UUID, Person], zone: tzinfo
) -> dict[str, Any] | None:
    """Лист печати и архива: изменения в тексте, кто, когда и по чьему поручению внёс каждую
    редакцию (положение о записках, пункт о редакциях), и строка внизу листа; прежние редакции
    приложены своими листами (`edition_card`). «Что исправить» на бумагу не идёт — это
    переписка доработки."""
    if not has_revisions(card):
        return None
    latest, previous = card.revisions[-1], card.revisions[-2]
    return {
        "line": ". ".join(
            revision_line(card, revision, people, zone) for revision in reversed(card.revisions[1:])
        ),
        "diff_hint": rtexts.DIFF_HINT.format(number=previous.number),
        "paragraphs": memos_diff.paragraphs(previous.body, latest.body),
        "tail": rtexts.PAPER_TAIL,
    }
