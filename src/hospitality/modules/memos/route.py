"""Маршрут записки по этапам подписи (spec 0077 §3, #1278).

Правило одно и живёт здесь (не конструктор, NG-8): записка идёт к получателям по
возрастанию номера этапа, проставленного в «Сотрудниках» (`platform/staff_memo_stages`).
Обязательные встают в маршрут сами — только с этапом выше этапа автора (автор без
этапа — все): руководитель не отправляет записку на проверку своему заместителю.

Маршрут собирается из нынешних этапов дважды: сохранением черновика (что видит автор)
и отправкой (что он подтверждает и что дальше не меняется — этап ложится в строку
листа). Идёт записка по строкам листа, а не по «Сотрудникам»: правка этапов после
отправки её не трогает.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from hospitality.modules.memos.access import acks_issued, active_members, invalid_input
from hospitality.modules.memos.models import (
    Memo,
    MemoQuestion,
    MemoSignature,
    MemoStatus,
    SignatureResponse,
    SignatureRole,
)
from hospitality.modules.memos.schemas import MAX_RECIPIENTS

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext


@dataclass(frozen=True, order=True)
class Stop:
    """Получатель и его этап; порядок — этап, затем id: так же их кладёт хэш содержимого."""

    stage: int
    user_id: uuid.UUID


async def plan_route(staff: StaffContext, selected: Collection[uuid.UUID]) -> list[Stop]:
    """Выбранные автором и обязательные — по нынешним этапам. Выбранный ушёл из отеля, это
    сам автор или у него нет этапа — ERR-PLATFORM-002: черновик проверить заново."""
    active = await active_members(staff.tenant_id)
    own = active.get(staff.user_id)
    own_stage = own.memo_stage if own is not None else None
    stops: dict[uuid.UUID, int] = {}
    for user_id in selected:
        member = active.get(user_id)
        if member is None or user_id == staff.user_id:
            raise invalid_input("recipient_ids", "not_a_member")
        if member.memo_stage is None:
            raise invalid_input("recipient_ids", "no_stage")
        stops[user_id] = member.memo_stage
    for user_id, member in active.items():
        if (
            member.memo_stage_required
            and member.memo_stage is not None
            and user_id != staff.user_id
            and (own_stage is None or member.memo_stage > own_stage)
        ):
            stops.setdefault(user_id, member.memo_stage)
    if len(stops) > MAX_RECIPIENTS:
        raise invalid_input("recipient_ids", "too_many")
    return sorted(Stop(stage=stage, user_id=user_id) for user_id, stage in stops.items())


def route_of(rows: Iterable[MemoSignature]) -> list[Stop]:
    """Маршрут из строк листа: получатели с этапом (у черновика — этап на день сохранения)."""
    return sorted(
        Stop(stage=row.stage, user_id=row.user_id)
        for row in rows
        if row.role is SignatureRole.SIGNER and row.stage is not None
    )


def waiting_rows(rows: Iterable[MemoSignature], stage: int | None) -> list[MemoSignature]:
    """Не ответившие получатели этапа `stage` — те, чья сейчас очередь."""
    return [
        row
        for row in rows
        if row.role is SignatureRole.SIGNER and row.stage == stage and row.response is None
    ]


def signed_ids(rows: Iterable[MemoSignature]) -> list[uuid.UUID]:
    """Подписавшие получатели, каждый один раз: в шаблоне один человек бывает на двух шагах."""
    signed = (
        row.user_id
        for row in rows
        if row.role is SignatureRole.SIGNER and row.response is SignatureResponse.SIGNED
    )
    return list(dict.fromkeys(signed))


def next_stage(rows: Iterable[MemoSignature], after: int) -> int | None:
    """Ближайший этап маршрута после `after`; None — `after` был последним."""
    later = [
        row.stage
        for row in rows
        if row.role is SignatureRole.SIGNER and row.stage is not None and row.stage > after
    ]
    return min(later, default=None)


def stage_done(rows: Iterable[MemoSignature], stage: int) -> bool:
    """Подписали все получатели этапа (§3.3)."""
    return all(
        row.response is SignatureResponse.SIGNED
        for row in rows
        if row.role is SignatureRole.SIGNER and row.stage == stage
    )


def waiting_since(
    memo: Memo, rows: Iterable[MemoSignature], questions: Iterable[MemoQuestion]
) -> datetime | None:
    """С какого времени запись стоит на нынешнем шаге (§14.1). На этапе — с последней подписи
    предыдущих этапов (этап меняет она, §3.3), на первом — с отправки; на вопросе — с открытого
    вопроса. Вопрос часы этапа не останавливает: после ответа возраст прежний. Ознакомление —
    с выдачи списка (§13.3): последняя подпись, без подписантов — отправка. На доработке
    записки о возврате (spec 0095 §5) — с того, как очередь в цепочке дошла до исполнителя:
    она у него в «Ждут меня»."""
    if memo.status is MemoStatus.REVISING:
        return memo.revision_locked_at
    if memo.status is MemoStatus.QUESTION:
        return max(
            (question.asked_at for question in questions if question.answered_at is None),
            default=None,
        )
    if acks_issued(memo):
        if not (memo.ack_service_keys or memo.ack_user_ids):
            return None
        return max(
            (
                row.signed_at
                for row in rows
                if row.role is SignatureRole.SIGNER and row.signed_at is not None
            ),
            default=memo.sent_at,
        )
    if memo.status is not MemoStatus.SIGNING or memo.current_stage is None:
        return None
    current = memo.current_stage
    earlier = [
        row.signed_at
        for row in rows
        if row.role is SignatureRole.SIGNER
        and row.stage is not None
        and row.stage < current
        and row.signed_at is not None
    ]
    return max(earlier, default=memo.sent_at)


def step_started(
    memo: Memo,
    rows: Iterable[MemoSignature],
    questions: Iterable[MemoQuestion],
    executing_since: datetime | None = None,
) -> datetime | None:
    """С какого времени идёт нынешний шаг для «Напомнить» (§14.4): на вопросе — с вопроса, на
    этапе — с прихода на него или с последнего ответа автора, что позже: напоминание автору
    о вопросе не отнимает у него напоминание подписантам после ответа. На исполнении — с
    открытия шага, `executing_since` (spec 0117 §5). Иначе — None."""
    if executing_since is not None:
        return executing_since
    if memo.status not in (MemoStatus.SIGNING, MemoStatus.QUESTION):
        return None
    questions = list(questions)
    since = waiting_since(memo, rows, questions)
    if since is None or memo.status is MemoStatus.QUESTION:
        return since
    return max([since, *(q.answered_at for q in questions if q.answered_at is not None)])


def step_reminded_at(
    memo: Memo,
    rows: Iterable[MemoSignature],
    questions: Iterable[MemoQuestion],
    executing_since: datetime | None = None,
) -> datetime | None:
    """Последнее «Напомнить» нынешнего шага; раньше его начала — не в счёт (§14.4)."""
    started = step_started(memo, rows, questions, executing_since)
    reminded = memo.reminded_at
    if started is None or reminded is None or reminded < started:
        return None
    return reminded


def signer_rows(tenant_id: uuid.UUID, memo_id: uuid.UUID, route: list[Stop]) -> list[MemoSignature]:
    """Строки листа маршрута без ответа: черновик и отправка пишут их одинаково."""
    return [
        MemoSignature(
            tenant_id=tenant_id,
            memo_id=memo_id,
            user_id=stop.user_id,
            role=SignatureRole.SIGNER,
            stage=stop.stage,
        )
        for stop in route
    ]
