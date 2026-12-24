"""Касса смены: черновик по полю и фиксация (spec 0103 §3–§4, ADR-034 §2–§3).

Передача открывается на смену (дата начала и ключ) с черновиком — редакцией 1. Черновик
правится по одному полю: двое на стойке вписывают разные поля, и ни одно не теряется — строка
пишется upsert'ом под замком передачи. «Зафиксировать» убирает поля чужого вида бланка, считает
проверки и хэш и замораживает редакцию. Остаток «не объяснено» фиксации не мешает (§10).

Права и смена — `access.py`, расчёт — `calc.py`, «Исправить» и закрытие — `closing.py`,
исправление после закрытия — `correction.py`, «Подтянуть из Opera» — `pms_pull.py`, вид бланка
по отчёту — `pms_kind.py`. В логах — id, номер редакции, вид и исход проверок, без сумм, имён
и текстов.
"""

from __future__ import annotations

import uuid
from datetime import date
from functools import partial
from typing import TYPE_CHECKING

from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert

from hospitality.modules.shift_handover.access import Desk, is_future, load_desk, shift_at
from hospitality.modules.shift_handover.blank import (
    FIELD_KIND,
    FIELD_NOTE,
    MAX_NAME_CHARS,
    MAX_NOTE_CHARS,
    clean_text,
    number_field,
    on_blank,
    parse_kind,
    parse_sum,
    signer_slot,
)
from hospitality.modules.shift_handover.calc import compute
from hospitality.modules.shift_handover.errors import bad_value, not_found, wrong_state
from hospitality.modules.shift_handover.models import (
    HandoverLine,
    HandoverRevision,
    HandoverStatus,
    LineOrigin,
    SheetKind,
    ShiftHandover,
)
from hospitality.modules.shift_handover.pms_kind import server_kind
from hospitality.modules.shift_handover.reading import (
    Texts,
    blank_of,
    content_digest,
    latest_revision,
    line_value,
    lines_of,
    store_texts,
    texts_of,
)
from hospitality.modules.shift_handover.roster import prefill, save_slot, seal_roster
from hospitality.modules.shift_handover.schemas import FieldChange, HandoverRead
from hospitality.modules.shift_handover.store import ensure, locked, read_in_session
from hospitality.modules.shift_handover.tail_snapshot import snapshot_tails
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_shift_handover, record_shift_handover_unexplained
from hospitality.shared.tenancy import current_tenant_id

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

_EDITABLE = (HandoverStatus.DRAFT, HandoverStatus.CLOSED)


def checked_shift(desk: Desk, shift_date: date, shift_key: str) -> None:
    """Смена из конфига отеля и уже начавшаяся; иначе ERR-HANDOVER-004 (`shift`)."""
    shift = desk.shift(shift_key)
    if is_future(desk.config, shift_date, shift, utc_now().astimezone(desk.tzinfo)):
        raise bad_value("shift")


async def open_current(staff: StaffContext) -> HandoverRead:
    """Передача идущей сейчас смены — с черновиком, если её ещё не открывали."""
    desk = await load_desk(staff)
    shift_date, shift = shift_at(desk.config, utc_now().astimezone(desk.tzinfo))
    return await _open(staff, desk, shift_date, shift.key)


async def open_handover(staff: StaffContext, shift_date: date, shift_key: str) -> HandoverRead:
    """Передача прошедшей или идущей смены; будущая или не из конфига — ERR-HANDOVER-004."""
    desk = await load_desk(staff)
    checked_shift(desk, shift_date, shift_key)
    return await _open(staff, desk, shift_date, shift_key)


async def _open(staff: StaffContext, desk: Desk, shift_date: date, shift_key: str) -> HandoverRead:
    # Подписи в программе (§6): новый черновик получает «Сдают» — принявших прошлую смену.
    on_create = (
        partial(prefill, desk.config, shift_date, shift_key)
        if desk.config.signatures_enabled
        else None
    )
    async with session_scope() as session:
        handover = await ensure(session, staff, shift_date, shift_key, on_create)
        return await read_in_session(session, desk, handover)


async def get_handover(staff: StaffContext, handover_id: uuid.UUID) -> HandoverRead:
    desk = await load_desk(staff)
    async with session_scope() as session:
        handover = await session.get(ShiftHandover, handover_id)
        if handover is None:
            raise not_found()
        return await read_in_session(session, desk, handover)


async def editable_draft(
    session: AsyncSession, desk: Desk, handover: ShiftHandover
) -> HandoverRevision:
    """Черновик, который правят и фиксируют; исправление закрытой передачи — только старший."""
    revision = await latest_revision(session, handover.id)
    if revision.frozen_at is not None or handover.status not in _EDITABLE:
        raise wrong_state()
    if revision.after_close:
        desk.require_senior()
    return revision


async def save_field(
    staff: StaffContext, handover_id: uuid.UUID, change: FieldChange
) -> HandoverRead:
    """Записать одно поле черновика и вернуть бланк с посчитанными ячейками; черновика нет
    (зафиксирован, передан на бумаге) — ERR-HANDOVER-002, исправление закрытой правит не
    старший — ERR-HANDOVER-005."""
    desk = await load_desk(staff)
    async with session_scope() as session:
        handover = await locked(session, handover_id)
        revision = await editable_draft(session, desk, handover)
        name, value = change.name, change.value
        slot = signer_slot(name)
        if name == FIELD_KIND:
            if revision.pms_taken_at is not None:
                # Суммы Opera пришли отчётом — вид ставит сервер (ADR-034 §3); страница устарела.
                raise wrong_state()
            revision.kind = parse_kind(value)
        elif name == FIELD_NOTE:
            texts = texts_of(revision)
            store_texts(revision, Texts(clean_text(value, MAX_NOTE_CHARS), texts.out, texts.into))
        elif slot is not None and desk.config.signatures_enabled:
            await save_slot(revision, *slot, value)
        elif slot is not None:
            side, index = slot
            text = clean_text(value, MAX_NAME_CHARS)
            store_texts(revision, texts_of(revision).with_signer(side, index, text))
        else:
            await _save_number(session, staff, desk, revision, name, value)
        revision.updated_at = utc_now()
        return await read_in_session(session, desk, handover)


async def _save_number(
    session: AsyncSession,
    staff: StaffContext,
    desk: Desk,
    revision: HandoverRevision,
    name: str,
    value: str,
) -> None:
    field = number_field(name, desk.config.banks, desk.config.denominations)
    parsed = parse_sum(value, whole=field.whole)
    if parsed is None:
        await session.execute(
            delete(HandoverLine).where(
                HandoverLine.revision_id == revision.id,
                HandoverLine.source == field.source,
                HandoverLine.key == field.key,
            )
        )
        return
    amount = None if field.whole else parsed
    quantity = int(parsed) if field.whole else None
    now = utc_now()
    await session.execute(
        insert(HandoverLine)
        .values(
            id=uuid.uuid4(),
            tenant_id=current_tenant_id(),
            revision_id=revision.id,
            source=field.source,
            key=field.key,
            amount=amount,
            quantity=quantity,
            currency=desk.config.currency,
            origin=LineOrigin.MANUAL,
            updated_by_user_id=staff.user_id,
            updated_at=now,
        )
        .on_conflict_do_update(
            constraint="uq_handover_lines_revision_id_source_key",
            set_={
                "amount": amount,
                "quantity": quantity,
                "origin": LineOrigin.MANUAL.value,
                "updated_by_user_id": staff.user_id,
                "updated_at": now,
            },
        )
    )


async def freeze(staff: StaffContext, handover_id: uuid.UUID) -> HandoverRead:
    """«Зафиксировать и напечатать»: проверки и хэш — на сервере, строки больше не меняются.
    «Другое» с суммой без примечания — ERR-HANDOVER-004 (`note_required`), исправление
    закрытой фиксирует не старший — ERR-HANDOVER-005."""
    desk = await load_desk(staff)
    async with session_scope() as session:
        handover = await locked(session, handover_id)
        revision = await editable_draft(session, desk, handover)
        texts = texts_of(revision)
        lines = await lines_of(session, revision.id)
        pulled = revision.pms_taken_at is not None
        if pulled:
            revision.kind = server_kind(desk.config, texts, lines)
        kind = revision.kind
        if kind is SheetKind.MATCH:
            texts = Texts(note="", out=texts.out, into=texts.into)
        # Подтянутая из Opera хранит всё вписанное: суммы Opera — основание вида бланка.
        stale = [
            line.id for line in lines if not pulled and not on_blank(line.source, line.key, kind)
        ]
        if stale:
            # До заморозки редакции: после неё строки удалить не даст триггер (миграция 0134).
            await session.execute(delete(HandoverLine).where(HandoverLine.id.in_(stale)))
            lines = [line for line in lines if line.id not in stale]
        blank = blank_of(desk.config, lines)
        numbers = compute(
            kind,
            {(line.source, line.key): line_value(line) for line in lines},
            banks=blank.banks,
            denominations=blank.denominations,
        )
        if numbers.other != 0 and not texts.note:
            raise bad_value("note_required")
        if desk.config.signatures_enabled:
            texts = await seal_roster(revision, texts)
        else:
            revision.roster = None
        store_texts(revision, texts)
        revision.card_unexplained = numbers.card_check.amount if numbers.card_check else None
        revision.cash_difference = numbers.cash_check.amount if numbers.cash_check else None
        tails = await snapshot_tails(session, desk, handover, revision)
        revision.content_sha256 = content_digest(handover, revision, kind, texts, lines, tails)
        revision.frozen_at = utc_now()
        revision.frozen_by_user_id = staff.user_id
        if handover.status is HandoverStatus.DRAFT:
            handover.status = HandoverStatus.FROZEN
        result = await read_in_session(session, desk, handover)
    checks = (numbers.card_check, numbers.cash_check)
    unexplained = any(check is not None and not check.ok for check in checks)
    record_shift_handover("frozen")
    if unexplained:
        record_shift_handover_unexplained()
    logger.info(
        "shift_handover.frozen",
        handover_id=str(handover_id),
        revision=result.revision.number,
        kind=kind.value,
        kind_by_server=pulled,
        unexplained=unexplained,
        actor_user_id=str(staff.user_id),
    )
    return result
