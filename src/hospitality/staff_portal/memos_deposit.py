"""«Возврат депозита за банкет» в кабинете (spec 0095 §3, §4, §6, §8; PR 4а серии #1397): поля
и расчёт в черновике, карточке и на печати, шаги вместо этапов, решение ГМ и «Принять к
исполнению».

Порядок шагов, маршрут и расчёт — модуль `memos` (`deposit_template`, `calculate_deposit`):
здесь только показ. Право кнопки — подсказка, действие проверяет модуль ещё раз. Деньги
программа не двигает (P-9): «По инструкции» — вариант для ГМ, решает он.

Что лист печати несёт в `memo-paper-deposit` и `memo-paper-decision`, сверяет с доказательствами
проверка архива без программы (`memos_archive_verify.deposit_problems`): значения ячеек здесь
и там собираются одинаково — даты `ДД.ММ.ГГГГ`, суммы `45 000,00 ₸`.
"""

from __future__ import annotations

import uuid
from datetime import date, tzinfo
from decimal import Decimal
from typing import Any, Final

from hospitality.modules.memos import api as memos_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.memo_deposit_config import (
    DEFAULT_DEPOSIT_REFUND_TITLE,
    DEPOSIT_REFUND_TEMPLATE_KEY,
)
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal import memos_deposit_texts as dtexts
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.checkin import format_local
from hospitality.staff_portal.memos_people import Person, picker_row, row_titled_name

Status = memos_api.MemoStatus
Decision = memos_api.DepositDecision
KEY: Final = DEPOSIT_REFUND_TEMPLATE_KEY
STEP_DECIDE: Final = 2
STEP_EXECUTE: Final = 3
_NBSP: Final = " "


def is_deposit(memo: memos_api.MemoSummary) -> bool:
    return memo.kind is memos_api.MemoKind.MEMO and memo.template_key == KEY


def money_text(value: Decimal) -> str:
    """«45 000,00 ₸» — как «Итого» АВР (`work_completion_acts.money`)."""
    return f"{value:,.2f}".replace(",", _NBSP).replace(".", ",") + f"{_NBSP}₸"


def day_text(value: date) -> str:
    return value.strftime("%d.%m.%Y")


def status_text(memo: memos_api.MemoSummary) -> str:
    """Статус записи: у записки о возврате — шаг и «Принята к исполнению» (§8), у прочих —
    `memos_texts.status_text`."""
    if not is_deposit(memo):
        named = memo.route_titles.get(memo.current_stage or 0)  # шаг порядка (spec 0117 §4)
        if memo.status is Status.SIGNING and named is not None:
            return dtexts.STATUS_AT_STEP.format(name=named)
        return texts.status_text(memo.kind, memo.status, memo.current_stage)
    if memo.status is Status.APPROVED:
        return dtexts.STATUS_APPROVED
    name = dtexts.STEP_NAMES.get(memo.current_stage or 0)
    if memo.status is Status.SIGNING and name is not None:
        return dtexts.STATUS_AT_STEP.format(name=name)
    return texts.STATUS[memo.status]


def stage_title(memo: memos_api.MemoSummary, stage: int) -> str:
    """«Шаг 2. Решение» у записки о возврате, «Этап 2» — у прочих, название шага — у порядка
    денежной записки (spec 0117 §4)."""
    name = dtexts.STEP_NAMES.get(stage) if is_deposit(memo) else None
    if name is None:
        return memo.route_titles.get(stage) or texts.STAGE.format(stage=stage)
    return dtexts.STEP_TITLE.format(stage=stage, name=name)


def signed_text(card: memos_api.MemoCard, row: memos_api.SignatureRead) -> str:
    """Ответ подписанной строки: у ГМ — «Решил(а)», у исполнителя — «Принял(а) к исполнению»."""
    if is_deposit(card) and row.decision is not None:
        return dtexts.DECIDED
    if is_deposit(card) and row.stage == STEP_EXECUTE:
        return dtexts.EXECUTED
    return texts.SIGNED


def step_push(who: memos_api.MemoParticipants) -> str | None:
    """Пуш шага «Решение» записки о возврате (§8); у других шагов и записок — None."""
    if who.template_key == KEY and who.current_stage == STEP_DECIDE:
        return dtexts.PUSH_DECIDE
    return None


def calc_line(calc: memos_api.DepositCalc) -> str:
    """Строка расчёта (§8): «По инструкции отеля: отмена за 5 дн. …»."""
    if calc.percent == 0:
        return dtexts.CALC_NONE.format(days=calc.days, refund=money_text(calc.refund))
    return dtexts.CALC_RULE.format(
        days=calc.days,
        percent=calc.percent,
        retained=money_text(calc.retained),
        refund=money_text(calc.refund),
    )


def field_rows(record: memos_api.DepositRecord) -> list[tuple[str, str]]:
    """Поля и расчёт — карточке и листу печати; порядок ячеек читает проверка архива."""
    fields = record.fields
    return [
        (dtexts.EVENT_DATE, day_text(fields.event_date)),
        (dtexts.CANCEL_DATE, day_text(fields.cancel_date)),
        (dtexts.PREPAYMENT_SHORT, money_text(fields.prepayment)),
        (dtexts.CALC_TITLE, calc_line(record.calc)),
    ]


def decision_row(card: memos_api.MemoCard) -> memos_api.SignatureRead | None:
    return next((row for row in card.signatures if row.decision is not None), None)


def decision_label(record: memos_api.DepositRecord, decision: memos_api.DepositDecision) -> str:
    calc = record.calc
    return dtexts.DECISION_LABELS[decision].format(
        percent=calc.percent, retained=money_text(calc.retained), refund=money_text(calc.refund)
    )


def decision_cells(
    record: memos_api.DepositRecord, row: memos_api.SignatureRead
) -> list[tuple[str, str]]:
    """Блок «РЕШЕНИЕ» листа (§6): вариант, суммы только этого варианта — у «Другого» они
    в комментарии (later pr1403-decision-sums-other) — и комментарий. Порядок и вид ячеек
    читает проверка архива."""
    assert row.decision is not None  # `decision_row` отдаёт только строку с решением
    if row.decision is Decision.BY_RULES:
        retained, refund = money_text(record.calc.retained), money_text(record.calc.refund)
    elif row.decision is Decision.NO_RETENTION:
        retained, refund = money_text(Decimal(0)), money_text(record.fields.prepayment)
    else:
        retained = refund = dtexts.IN_COMMENT
    cells = [
        (dtexts.DECISION_KIND, dtexts.DECISION_SHORT[row.decision]),
        (dtexts.RETAIN, retained),
        (dtexts.REFUND, refund),
    ]
    if row.comment:
        cells.append((dtexts.COMMENT, row.comment))
    return cells


def _when(row: memos_api.SignatureRead, zone: tzinfo) -> str:
    return format_local(row.signed_at, zone) if row.signed_at is not None else ""


def paper_block(
    card: memos_api.MemoCard, people: dict[uuid.UUID, Person], zone: tzinfo
) -> dict[str, Any] | None:
    """Поля, расчёт и решение на листе печати и в архиве (§6); не записка о возврате — None.
    Под решением — строки собственноручных подписей ГМ и исполнителей: распечатка — основание
    выплаты (п. 4.2 положения)."""
    if not is_deposit(card) or card.deposit is None:
        return None
    decided = decision_row(card)
    decision = None
    if decided is not None:
        executors = [row for row in card.signatures if row.stage == STEP_EXECUTE]
        decision = {
            "title": dtexts.DECISION_TITLE,
            "cells": decision_cells(card.deposit, decided),
            "by": f"{dtexts.DECIDED_BY}: {row_titled_name(people, decided)}, "
            f"{_when(decided, zone)}",
            "signs_title": dtexts.PAPER_SIGNS,
            "signs": [row_titled_name(people, row) for row in (decided, *executors)],
            "line": dtexts.PAPER_LINE,
        }
    return {"fields": field_rows(card.deposit), "decision": decision}


def card_block(
    staff: StaffContext,
    card: memos_api.MemoCard,
    people: dict[uuid.UUID, Person],
    zone: tzinfo,
    *,
    can_sign: bool,
) -> dict[str, Any] | None:
    """Карточка записки о возврате (§6, §8): поля и расчёт, решение ГМ строкой; ГМ на своём
    шаге — форма «Решить» с вариантами, исполнителю — «Принять к исполнению»."""
    if not is_deposit(card) or card.deposit is None:
        return None
    record = card.deposit
    decided = decision_row(card)
    decision_line = None
    if decided is not None and decided.decision is not None:
        decision_line = dtexts.DECISION_LINE.format(
            decision=decision_label(record, decided.decision),
            who=row_titled_name(people, decided),
            when=_when(decided, zone),
        )
    deciding = can_sign and card.current_stage == STEP_DECIDE
    options = [
        {"value": decision.value, "label": decision_label(record, decision)}
        for decision in Decision
        if decision is not Decision.BY_RULES or record.calc.percent > 0
    ]
    return {
        # Номер показанной редакции — в намерения подписи и решения (§5, sec#45).
        "revision": card.revision,
        "fields": field_rows(record),
        "decision_line": decision_line,
        "decide": (
            {
                "options": options,
                "button": dtexts.DECIDE,
                "hint": dtexts.DECIDE_HINT,
                "reject_hint": dtexts.REJECT_HINT,
                "other_hint": dtexts.OTHER_HINT,
                "pick": dtexts.PICK_DECISION,
                "other": Decision.OTHER.value,
            }
            if deciding
            else None
        ),
        "sign_label": (dtexts.EXECUTE if can_sign and card.current_stage == STEP_EXECUTE else None),
        "request": dtexts.DECIDE_REQUEST if deciding else None,
    }


def template_names(config: TenantConfig, *, always: bool = True) -> dict[str, str]:
    """Название шаблона по ключу: ключ `deposit_refund` занят этим шаблоном, поэтому архив
    называет записку о возврате и при снятом флаге (later pr1410); `always=False` — отбор
    выгрузки, где шаблон есть, только если отель его настраивал. Порядки выплат (spec 0117) —
    тоже виды записок: ключ порядка стоит на месте ключа шаблона."""
    names = {item.key: item.title for item in config.memo_templates}
    names |= {route.key: route.title for route in config.memo_routes if route.title is not None}
    template = config.memo_deposit_refund
    if template is None and not always:
        return names
    title = template.title if template is not None else DEFAULT_DEPOSIT_REFUND_TITLE
    return {**names, KEY: title}


def _people_text(people: dict[uuid.UUID, Person], ids: tuple[uuid.UUID, ...]) -> str:
    """Кто — должностью, без неё — именем (§8, #1368)."""
    return ", ".join(
        picker_row(people, user_id, people[user_id])["main"] if user_id in people else "—"
        for user_id in ids
    )


def draft_block(
    staff: StaffContext,
    config: TenantConfig,
    people: dict[uuid.UUID, Person],
    card: memos_api.MemoCard | None,
) -> dict[str, Any] | None:
    """Черновик (§3, §8): шаблон в списке, поля и порядок шагов; шаблона нет (флаг, правило,
    люди) — None, и черновик прежней записки о возврате показывает «Свободную форму»."""
    template = memos_api.deposit_template(config)
    if template is None:
        return None
    fields = card.deposit.fields if card is not None and card.deposit is not None else None
    steps = (
        (1, template.check_ids),
        (STEP_DECIDE, (template.decider_id,)),
        (STEP_EXECUTE, template.execute_ids),
    )
    route = " · ".join(
        dtexts.ROUTE_STEP.format(
            stage=stage, name=dtexts.STEP_NAMES[stage], people=_people_text(people, ids)
        )
        for stage, ids in steps
    )
    return {
        "option": {"key": KEY, "title": template.title, "body": template.body},
        "calc_api": f"/staff/{staff.tenant_slug}/api/memos/deposit/calc",
        "event_date": fields.event_date.isoformat() if fields else "",
        "cancel_date": fields.cancel_date.isoformat() if fields else "",
        "prepayment": str(fields.prepayment) if fields else "",
        "calc": calc_line(card.deposit.calc) if card is not None and card.deposit else "",
        "route": dtexts.ROUTE.format(steps=route),
        "texts": {
            "event_date": dtexts.EVENT_DATE,
            "cancel_date": dtexts.CANCEL_DATE,
            "prepayment": dtexts.PREPAYMENT,
            "no_card": dtexts.NO_CARD,
            "fill": dtexts.FILL_FIELDS,
        },
    }
