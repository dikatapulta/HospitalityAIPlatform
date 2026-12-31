"""Страница печати записки (spec 0077 §5.1, §9; #936, #1225): лист A4 как бумажная записка.

PDF делает браузер («Сохранить как PDF» в окне печати) — серверной генерации и новой
зависимости нет; макет бумаги — `static/memo_print.css`. Печатается только отправленная
запись: у черновика нет номера и подписей, и на бумаге его легко принять за настоящую
записку (черновик — 404, как неизвестный адрес). Данные и право — те же, что у карточки
(`memos_api.get_memo`, чужая — ERR-MEMO-001): открытие печати — тоже просмотр, строку
журнала пишет модуль. Сами просмотры на бумагу не идут — это журнал кабинета.

Чего лист не скрывает: правку текста или вложений в базе после отправки, способ
подтверждения каждой подписи с оговорками (положение о записках, п. 2.2) и статус
записки — отозванная или остановленная на этапе на бумаге не должна выглядеть согласованной.
Вложения (§5.2) — «Приложения» после текста: имя, размер и полная сумма SHA-256, по которой
любой сверит файл в руках с подписанным. Сами файлы печатаются за листом отдельной кнопкой
(`memos_print_files.py`, #1879) и в лист не входят.
Записка о возврате депозита (spec 0095 §6) — ещё поля и расчёт после текста и «РЕШЕНИЕ» ГМ
со строками собственноручных подписей (`memos_deposit.paper_block`); комментарий ГМ стоит
в решении, а не в строке листа. С редакциями (§6) — текст последней с выделенными изменениями,
«ред. k» у каждой подписи и строка о них внизу листа (`memos_revision_history.paper_block`); прежняя
редакция — приложением, своим листом с подписями под ней (§5.2 там же, `edition_context`): в архиве
файлом, здесь — за запиской в «Печать с приложениями» и отдельной страницей (`?edition=k`).
Денежная записка с порядком (spec 0117 §8) — способ после текста, названия шагов вместо номеров и
«ИСПОЛНЕНИЕ» со строками собственноручных подписей после согласующих
(`memos_execution.paper_block`). Записка банкета (§6) — ещё мероприятие с расчётом после текста и
строка об отказе по другой записке того же банкета или о том, что мероприятие изменили или отменили
(`memos_banquets`).
Согласующие — по этапам (#1278), после них у выданной записки — «ЛИСТ ОЗНАКОМЛЕНИЯ» (§13.6,
#1371); ознакомляемому печати нет — лист несёт чужие отметки. Вопросов и ответов на листе нет:
это переписка рядом с запиской, а не её часть (слово основателя 03.12, PR #1280).
"""

from __future__ import annotations

import uuid
from datetime import datetime, tzinfo
from typing import Any, Final

from fastapi import HTTPException

from hospitality.modules.memos import api as memos_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import utc_now
from hospitality.staff_portal import (
    memos_acks,
    memos_banquet_event,
    memos_banquets,
    memos_card,
    memos_deposit,
    memos_execution,
    memos_logo,
    memos_print_files,
    memos_revision_history,
)
from hospitality.staff_portal import memos_banquet_texts as btexts
from hospitality.staff_portal import memos_revision_texts as rtexts
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.checkin import format_local
from hospitality.staff_portal.memos import card_href, sample_view
from hospitality.staff_portal.memos_attachments import content_changed_text, size_text
from hospitality.staff_portal.memos_people import (
    Person,
    directory,
    participant_name,
    participant_titled_name,
    row_name,
    row_position,
    titled_name,
)

Role = memos_api.SignatureRole
Kind = memos_api.MemoKind

# Поле вокруг штрихов и наименьшая рамка рисунка — в единицах образца (0…1000): точка
# или черта не должны растянуться на всю строку.
_INK_PADDING: Final = 12
_INK_MIN_WIDTH: Final = 240
_INK_MIN_HEIGHT: Final = 120


async def print_context(
    staff: StaffContext, memo_id: uuid.UUID, config: TenantConfig, edition: int | None = None
) -> dict[str, Any]:
    """Контекст `memo_print.html`: шапка, поля, текст, подписи по этапам и строка §9; `edition` —
    лист одной прежней редакции с её файлами (spec 0095 §5.2), такой нет — 404."""
    card = await memos_api.get_memo(staff, memo_id)
    if not memos_acks.can_print(staff, card):  # черновик и ознакомляемый (§13.4)
        raise HTTPException(status_code=404)
    people, zone, now = await directory(staff), config.tzinfo, utc_now()
    common: dict[str, Any] = {
        "tenant_name": staff.tenant_name,
        "logo": memos_logo.print_logo(staff, config),
        "tail": texts.PRINT_TAIL.format(day=format_local(now, zone)[:10]),
        "printed_at": now,
    }
    previous = [revision.number for revision in card.revisions[:-1]]
    if edition is None:
        sheet = sheet_context(card, people, zone, **common)
        # Номер записки внизу страницы печатает лист самой записки — один на всю стопку.
        attached = {
            number: {**edition_context(card, number, people, zone, **common), "running": None}
            for number in previous
        }
        files = memos_print_files.print_block(staff, card, attached)
    elif edition in previous:
        sheet = edition_context(card, edition, people, zone, **common)
        shown = memos_revision_history.edition_card(card, edition)
        files = memos_print_files.print_block(staff, shown, {})
    else:
        raise HTTPException(status_code=404)
    return {
        **sheet,
        "card_href": card_href(staff, card.id),
        "print_button": texts.PRINT_BUTTON,
        "print_hint": texts.PRINT_HINT,
        "files": files,
    }


def sheet_context(
    card: memos_api.MemoCard,
    people: dict[uuid.UUID, Person],
    zone: tzinfo,
    *,
    tenant_name: str,
    logo: dict[str, str] | None,
    tail: str,
    printed_at: datetime,
) -> dict[str, Any]:
    """Лист `_memo_paper.html` отправленной записи — один на страницу печати и на файл
    архива (`memos_archive_file.py`, spec 0088 §4); `tail` — хвост строки внизу листа,
    `printed_at` — на какой день показано исполнение (spec 0117 §8). Прежние редакции названы в
    «Приложениях», их листы идут отдельно (`edition_context`, spec 0095 §5.2)."""
    to_whom = _to_whom(card, people)
    return {
        "tenant_name": tenant_name,
        "logo": logo,
        "kind": texts.KIND[card.kind],
        "number": card.number,
        "heading": texts.PRINT_HEADING.format(
            kind=texts.KIND[card.kind].upper(), number=card.number
        ),
        # Внизу каждой страницы: длинный лист без номера на 2-й странице не опознать (§5.1).
        "running": texts.PRINT_HEADING.format(kind=texts.KIND[card.kind], number=card.number),
        # «Кому» нет у записки без подписантов — она только на ознакомление (§13.3).
        "fields": [
            *([(texts.PRINT_TO, to_whom)] if to_whom else []),
            (texts.PRINT_FROM, participant_titled_name(people, card.signatures, card.author_id)),
            (texts.PRINT_DATE, format_local(card.sent_at, zone)[:10] if card.sent_at else ""),
            (texts.PRINT_SUBJECT, card.title),
        ],
        "based_on": (
            f"{texts.BASED_ON[card.kind]} {card.based_on_number}" if card.based_on_number else None
        ),
        # Записки, отправленной взамен этой, на бумаге иначе не видно: ссылка стоит только в новой.
        "replaced_by": (
            f"{btexts.REPLACED_BY} {card.replaced_by_number}" if card.replaced_by_number else None
        ),
        # Абзац — строка автора: красная строка ставится у каждого, пустые не печатаются.
        "paragraphs": [line.strip() for line in card.body.splitlines() if line.strip()],
        "attachments_title": texts.PRINT_ATTACHMENTS,
        "attachments": [
            {
                "position": attachment.position,
                "name": attachment.name,
                "size": size_text(attachment.size_bytes),
                "sha256": attachment.sha256,
            }
            for attachment in card.attachments
        ],
        "editions": memos_revision_history.attached_editions(card, zone),
        "content_changed": None if card.content_intact else content_changed_text(card),
        "deposit": memos_deposit.paper_block(card, people, zone),
        "payment_method": memos_execution.method_line(card),
        # Мероприятие и расчёт банкета (spec 0117 §8); отказ соседней и закрытие
        # мероприятия — на печати, в архиве их нет.
        "banquet": memos_banquets.paper_rows(card),
        "banquet_rejected": memos_banquets.rejected_line(card),
        "banquet_closed": memos_banquet_event.closed_line(card, zone),
        "execution": memos_execution.paper_block(card, people, zone, printed_at),
        "revision": memos_revision_history.paper_block(card, people, zone),
        "author": _author_line(card, people, zone),
        "signers_title": texts.PRINT_SIGNERS,
        "stages": [
            {
                "title": memos_deposit.stage_title(card, stage),
                "named": memos_execution.step_title(card, stage) is not None,
                "rows": [_signer_line(card, row, people, zone) for row in rows],
            }
            for stage, rows in memos_card.stage_groups(card.signatures)
            if stage is not None
        ],
        "acks": memos_acks.paper_block(card, people, zone),
        "status": _status_line(card),
        "footer": texts.PRINT_FOOTER.format(
            kind=texts.KIND[card.kind], number=card.number, tail=tail
        ),
    }


def edition_context(
    card: memos_api.MemoCard,
    number: int,
    people: dict[uuid.UUID, Person],
    zone: tzinfo,
    *,
    tenant_name: str,
    logo: dict[str, str] | None,
    tail: str,
    printed_at: datetime,
) -> dict[str, Any]:
    """Лист прежней редакции — приложение к записке (spec 0095 §5.2): тот же лист, каким он был, с
    подписями под этой редакцией, номером редакции в заголовке и словами, чем она заменена."""
    sheet = sheet_context(
        memos_revision_history.edition_card(card, number),
        people,
        zone,
        tenant_name=tenant_name,
        logo=logo,
        tail=tail,
        printed_at=printed_at,
    )
    revision = next(item for item in card.revisions if item.number == number)
    line = memos_revision_history.revision_line(card, revision, people, zone)
    method = memos_revision_history.revision_method(revision, zone)
    place = next(
        item["position"]
        for item in memos_revision_history.attached_editions(card, zone)
        if item["number"] == number
    )
    return {
        **sheet,
        "edition_mark": rtexts.EDITION_MARK.format(position=place, number=card.number),
        "heading": rtexts.EDITION_HEADING.format(heading=sheet["heading"], number=number),
        "running": rtexts.EDITION_RUNNING.format(running=sheet["running"], number=number),
        "edition_line": " · ".join(part for part in (line, method) if part) if number > 1 else None,
        "status": rtexts.EDITION_STATUS.format(number=number + 1),
    }


def signature_ink(drawing: memos_api.SignatureDrawing) -> dict[str, Any]:
    """Рисунок подписи без пустого поля вокруг: `box` — viewBox по самим штрихам, чтобы на
    бумаге подпись стояла рядом с именем, а не посреди прямоугольника. Только целые числа.
    Снимок (§4.1) обрезан по чернилам ещё при сохранении — рамка ему не нужна."""
    if isinstance(drawing, memos_api.SignatureImage):
        return sample_view(drawing)
    xs = [x for stroke in drawing.strokes for x, _ in stroke]
    ys = [y for stroke in drawing.strokes for _, y in stroke]
    left, top = min(xs) - _INK_PADDING, min(ys) - _INK_PADDING
    width = max(max(xs) + _INK_PADDING - left, _INK_MIN_WIDTH)
    height = max(max(ys) + _INK_PADDING - top, _INK_MIN_HEIGHT)
    return {**sample_view(drawing), "box": f"{left} {top} {width} {height}"}


def _mark(row: memos_api.SignatureRead | None, zone: tzinfo) -> dict[str, Any]:
    """Подпись в строке: рисунок, дата и время, способ подтверждения мелко; нет — пусто."""
    if row is None or row.signed_at is None:
        return {"ink": None, "when": "", "method": ""}
    return {
        "ink": signature_ink(row.sample.drawing) if row.sample else None,
        "when": format_local(row.signed_at, zone),
        "method": "; ".join(part for part in memos_card.method_parts(row, zone) if part),
    }


def _tag(card: memos_api.MemoCard, row: memos_api.SignatureRead | None, zone: tzinfo) -> str | None:
    if row is None:
        return None
    return "; ".join(memos_revision_history.row_tags(card, row, zone)) or None


def _row_of(
    card: memos_api.MemoCard, role: memos_api.SignatureRole
) -> memos_api.SignatureRead | None:
    return next((row for row in card.signatures if row.role is role), None)


def _to_whom(card: memos_api.MemoCard, people: dict[uuid.UUID, Person]) -> str:
    """«Кому»: у объяснительной — адресат, у записки — получатели последнего этапа (§5.1);
    подписавший — с должностью и именем на день подписи (#1335)."""
    if card.addressee_id is not None:
        return titled_name(people, card.addressee_id)
    return ", ".join(
        participant_titled_name(people, card.signatures, user_id)
        for user_id in card.final_recipient_ids
    )


def _author_line(
    card: memos_api.MemoCard, people: dict[uuid.UUID, Person], zone: tzinfo
) -> dict[str, Any]:
    return {
        "label": texts.PRINT_AUTHOR[card.kind],
        "name": participant_name(people, card.signatures, card.author_id),
        "revision": _tag(card, _row_of(card, Role.AUTHOR), zone),
        **_mark(_row_of(card, Role.AUTHOR), zone),
    }


def _signer_line(
    card: memos_api.MemoCard,
    row: memos_api.SignatureRead,
    people: dict[uuid.UUID, Person],
    zone: tzinfo,
) -> dict[str, Any]:
    return {
        "name": row_name(people, row),
        "position": row_position(people, row),
        "response": memos_card.response_text(card, row),
        # Комментарий ГМ — в «РЕШЕНИИ»: `memo-paper-remark` проверка архива ждёт только у
        # «на переделку» и отказа (later pr1410-archive-decision-remark).
        "remark": row.comment if row.decision is None else None,
        "revision": _tag(card, row, zone),
        **_mark(row, zone),
    }


def _status_line(card: memos_api.MemoCard) -> str | None:
    """Статус записки — всегда: согласованная, закрытая или стоящая на этапе (§5.1);
    объяснительная решения не ждёт — строки нет."""
    if card.kind is Kind.EXPLANATION:
        return None
    return texts.PRINT_STATUS.format(status=memos_deposit.status_text(card))
