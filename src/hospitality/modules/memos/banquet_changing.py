"""«Изменить мероприятие» и «Отменить мероприятие» (spec 0117 §6, #1902): одно подтверждение автора
закрывает все три записки нынешней версии.

Дата, гости и зал стоят в каждой, поэтому по одной их не меняют: неутверждённые отзываются,
утверждённые снимаются с исполнения, у изменения взамен появляются три черновика — подписи
собираются заново. По любой из трёх деньги уже выданы — `payout_done`, и ничего не меняется:
разницу оформляют запиской о выплате.

Два шага, как подпись (`signing.py`): `begin_banquet_change` проверяет право и состояние
(`banquet_change_plan.py`) и открывает вызов `staff_confirm`; `complete_banquet_change` принимает
ответ и сверяет под блокировкой, что подтверждённое не изменилось, — иначе ERR-MEMO-002.
Подтверждение одно, а отметка «снята с исполнения» есть у каждой записки: предмет подтверждения
перечисляет их все (`MarkEvent`), и каждая отметка проверяется сама.

Неотправленный черновик отзывается вместе со своими файлами: его никто, кроме автора, не видел,
файлы уже скопированы в новый черновик (у отмены — не нужны), а из отозванного их не убрать, и до
срока они занимали бы потолок неотправленных автора (`attachments.py`, sec#62). Строки вложений
уходят той же транзакцией, сами файлы — после неё; не удалился файл — WARNING.

Порядок блокировок: мероприятие, затем все записки версии по id. Подпись и «Исполнено» держат одну
записку и мероприятия не трогают, «на основе этой» держит мероприятие: идущее раньше доходит до
конца, и его видно здесь. Право — только у автора мероприятия: он же автор записок.

В логах — id, вид, версия и числа записок; без названия, гостей, сумм и причины.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.access import reached, signature_rows, wrong_state
from hospitality.modules.memos.attachments import (
    CopiedAttachment,
    attachment_rows,
    copied_rows,
    copy_attachments,
    delete_copies,
    delete_file_quietly,
)
from hospitality.modules.memos.banquet_change_plan import (
    CHANGED_REASON,
    ChangePlan,
    plan_change,
)
from hospitality.modules.memos.banquet_change_schemas import (
    BanquetIntent,
    BanquetOutcome,
    ChangeBanquetIntent,
    ClosedMemo,
)
from hospitality.modules.memos.banquet_closing import seal_change
from hospitality.modules.memos.banquet_models import BanquetChangeKind, MemoBanquetChange
from hospitality.modules.memos.banquet_schemas import BanquetInput
from hospitality.modules.memos.banquets import draft_memos, write_event
from hospitality.modules.memos.execution_models import ExecutionKind, MemoExecution
from hospitality.modules.memos.execution_state import seal_mark
from hospitality.modules.memos.executors import StepPeople, step_people
from hospitality.modules.memos.models import Memo, MemoStatus
from hospitality.modules.memos.revision_tasks import close_task
from hospitality.modules.memos.schemas import PasskeyAnswer, PasswordAnswer
from hospitality.modules.memos.service import hotel_config
from hospitality.modules.memos.signing import confirm_answer
from hospitality.platform.staff_confirm import (
    ConfirmationProof,
    ConfirmationRequest,
    begin_confirmation,
)
from hospitality.platform.staff_job_titles import signer_identity
from hospitality.shared.db import session_scope
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.config import TenantConfig
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)


async def begin_banquet_change(
    staff: StaffContext, memo_id: uuid.UUID, intent: BanquetIntent
) -> ConfirmationRequest:
    """Открыть окно подтверждения: право, деньги и новые данные — до вызова. `memo_id` — любая
    записка нынешней версии мероприятия."""
    config = await hotel_config(staff.tenant_id)
    async with session_scope() as session:
        prepared = await plan_change(session, staff, memo_id, intent, config)
    return await begin_confirmation(staff, prepared.event.subject(staff.tenant_id))


async def _copies(prepared: ChangePlan) -> dict[int, list[CopiedAttachment]]:
    """Файлы записок — в новые черновики, как у «на основе этой» (spec 0077 §5.2); не скопировался
    один — уже скопированные удаляются."""
    copies: dict[int, list[CopiedAttachment]] = {}
    try:
        for place, rows in prepared.attached.items():
            copies[place] = await copy_attachments(rows)
    except BaseException:
        await _drop(copies)
        raise
    return copies


async def _drop(copies: Mapping[int, list[CopiedAttachment]]) -> None:
    for items in copies.values():
        await delete_copies(items)


async def _close_memos(
    session: AsyncSession,
    prepared: ChangePlan,
    proof: ConfirmationProof,
    signer: tuple[str, str | None],
    reason: str,
    people: StepPeople,
) -> list[ClosedMemo]:
    """Отозвать неутверждённые и снять с исполнения утверждённые; вернуть отправленные — кому из
    участников о них сказать."""
    now, author_id = proof.confirmed_at, prepared.banquet.author_id
    closed: list[ClosedMemo] = []

    async def tell(memo: Memo, executors: set[uuid.UUID], *, taken_off: bool) -> None:
        if memo.number is None:  # черновика никто, кроме автора, не видел
            return
        rows = await signature_rows(session, memo.id)
        told = {row.user_id for row in rows if reached(memo, row)} | executors
        closed.append(
            ClosedMemo(
                memo_id=memo.id,
                number=memo.number,
                taken_off=taken_off,
                user_ids=sorted(told - {author_id}),
            )
        )

    for memo in prepared.places.values():
        off = prepared.taken_off.get(memo.id)
        if off is not None:
            mark = MemoExecution(
                id=uuid.uuid4(),
                tenant_id=memo.tenant_id,
                memo_id=memo.id,
                seq=off.seq,
                step_key=off.step.key,
                kind=ExecutionKind.CANCELLED.value,
                user_id=author_id,
                method=proof.method.value,
                signer_name=signer[0],
                signer_job_title=signer[1],
                marked_at=now,
            )
            confirmed = prepared.event.subject(memo.tenant_id)
            seal_mark(mark, None, reason, proof, confirmed, prepared.event)
            session.add(mark)
            memo.execution_step, memo.updated_at = None, now
            executors = {*people.get(off.step.key, ()), *(row.user_id for row in off.state.rows)}
            await tell(memo, executors, taken_off=True)
        elif memo in prepared.withdrawn:
            if memo.status is MemoStatus.REVISING:
                await close_task(session, memo, now)
            memo.status = MemoStatus.WITHDRAWN
            memo.withdrawn_at = memo.updated_at = now
            await tell(memo, set(), taken_off=False)
    return closed


async def _unsent_files(session: AsyncSession, withdrawn: list[Memo]) -> list[uuid.UUID]:
    """Убрать строки вложений отозванных неотправленных черновиков; вернуть их файлы."""
    drafts = [memo.id for memo in withdrawn if memo.sent_at is None]
    files: list[uuid.UUID] = []
    for rows in (await attachment_rows(session, drafts)).values():
        for row in rows:
            files.append(row.file_id)
            await session.delete(row)
    return files


async def _replace(
    session: AsyncSession,
    prepared: ChangePlan,
    data: BanquetInput,
    config: TenantConfig,
    copies: Mapping[int, list[CopiedAttachment]],
    now: datetime,
) -> list[uuid.UUID]:
    """Следующая версия мероприятия и три её черновика «взамен»."""
    assert prepared.routes is not None  # `_check_change`
    banquet = prepared.banquet
    write_event(banquet, data, config.tzinfo)
    banquet.version += 1
    banquet.updated_at = now
    memos = await draft_memos(session, banquet, prepared.routes, data, prepared.places)
    for place, memo in enumerate(memos, start=1):
        session.add_all(copied_rows(memo, copies.get(place, ())))
    return [memo.id for memo in memos]


async def complete_banquet_change(
    staff: StaffContext,
    memo_id: uuid.UUID,
    intent: BanquetIntent,
    answer: PasskeyAnswer | PasswordAnswer,
) -> BanquetOutcome:
    """Принять подтверждение и закрыть версию мероприятия одной транзакцией.

    Отказ подтверждения — ERR-AUTH-017 (ERR-AUTH-006 — бюджет пароля). За это время записку
    подписали до конца, отметили «Исполнено», вернули или мероприятие изменили в другом окне —
    ERR-MEMO-002, выдали деньги — `payout_done`; подтверждение при этом израсходовано."""
    config = await hotel_config(staff.tenant_id)
    async with session_scope() as session:
        prepared = await plan_change(session, staff, memo_id, intent, config)
    proof = await confirm_answer(staff, prepared.event.subject(staff.tenant_id), answer)
    config = await hotel_config(staff.tenant_id)
    people = await step_people(staff.tenant_id)
    copies = await _copies(prepared)
    changed = isinstance(intent, ChangeBanquetIntent)
    kind = BanquetChangeKind.CHANGED if changed else BanquetChangeKind.CANCELLED
    try:
        async with session_scope() as session:
            again = await plan_change(session, staff, memo_id, intent, config, lock=True)
            if again.event != prepared.event or again.attached_ids() != prepared.attached_ids():
                raise wrong_state()
            banquet, version = again.banquet, again.banquet.version
            signer = await signer_identity(session, staff.user_id, staff.tenant_id)
            row = MemoBanquetChange(
                id=uuid.uuid4(),
                tenant_id=banquet.tenant_id,
                banquet_id=banquet.id,
                version=version,
                kind=kind.value,
                user_id=staff.user_id,
                method=proof.method.value,
                signer_name=signer[0],
                signer_job_title=signer[1],
                changed_at=proof.confirmed_at,
            )
            reason = None if isinstance(intent, ChangeBanquetIntent) else intent.reason
            seal_change(row, reason, proof, again.event)
            session.add(row)
            closed = await _close_memos(
                session, again, proof, signer, reason or CHANGED_REASON, people
            )
            unsent = await _unsent_files(session, again.withdrawn)
            memo_ids: list[uuid.UUID] = []
            if isinstance(intent, ChangeBanquetIntent):
                memo_ids = await _replace(
                    session, again, intent.event, config, copies, proof.confirmed_at
                )
    except BaseException:
        await _drop(copies)
        raise
    for file_id in unsent:
        await delete_file_quietly(file_id)
    logger.info(
        "memo_banquet_closed",
        banquet_id=str(banquet.id),
        kind=kind.value,
        version=version,
        withdrawn=len(again.withdrawn),
        taken_off=len(again.taken_off),
        files_removed=len(unsent),
        memo_ids=[str(new_id) for new_id in memo_ids],
        method=proof.method.value,
    )
    return BanquetOutcome(kind=kind, closed=closed, memo_ids=memo_ids)
