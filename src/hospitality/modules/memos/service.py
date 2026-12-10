"""Черновик и переходы записки без подтверждения (spec 0077 §3) — копия канона
`modules/requests/service.py`.

Каждая функция — одна транзакция внутри `tenant_context` (его ставит кабинет):
чужой отель отсекает RLS (P-4). Флаг раздела `memos_enabled` проверяет кабинет
(PR 4), как у «Наставника»: данные модуля от флага не зависят — ретеншн идёт и
у отеля, выключившего раздел. Действия под именем — отправка, подпись, «на
переделку», отказ — в `signing.py`; вопрос и ответ — `questions.py`; маршрут по
этапам — `route.py`; объяснительные и требования — `explanations.py` и `demands.py`.
В логах — id, вид, статус; без текстов, заголовков и имён (§8).
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Final

from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.access import (
    active_members,
    invalid_input,
    load_visible,
    not_found,
    recipient_ids,
    require_author,
)
from hospitality.modules.memos.acks import plan_acks
from hospitality.modules.memos.attachments import (
    attachment_rows,
    copied_rows,
    copy_attachments,
    delete_copies,
)
from hospitality.modules.memos.codec import memo_body, memo_title, seal_memo
from hospitality.modules.memos.models import (
    Memo,
    MemoCounter,
    MemoKind,
    MemoSignature,
    MemoStatus,
    SignatureRole,
)
from hospitality.modules.memos.route import Stop, plan_route, signer_rows
from hospitality.modules.memos.schemas import MemoDraftInput
from hospitality.platform.config import TenantConfig, load_tenant_config
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

NUMBER_PREFIX: Final = {MemoKind.MEMO: "СЗ", MemoKind.EXPLANATION: "ОБ"}


async def hotel_config(tenant_id: uuid.UUID) -> TenantConfig:
    async with platform_session_scope() as session:
        return await load_tenant_config(session, tenant_id)


async def next_number(
    session: AsyncSession, tenant_id: uuid.UUID, kind: MemoKind, year: int
) -> str:
    """Следующий номер внутри отеля, вида и года: «СЗ-2026/14» (§3.2).

    Одна инструкция `INSERT … ON CONFLICT DO UPDATE … RETURNING`: вторая отправка
    ждёт строку счётчика первой до её коммита — ни дублей, ни дыр; откат отправки
    откатывает и номер."""
    statement = (
        insert(MemoCounter)
        .values(tenant_id=tenant_id, kind=kind, year=year, last_number=1)
        .on_conflict_do_update(
            index_elements=[MemoCounter.tenant_id, MemoCounter.kind, MemoCounter.year],
            set_={"last_number": MemoCounter.last_number + 1},
        )
        .returning(MemoCounter.last_number)
    )
    number = (await session.execute(statement)).scalar_one()
    return f"{NUMBER_PREFIX[kind]}-{year}/{number}"


def _check_template(config: TenantConfig, template_key: str | None) -> None:
    if template_key is not None and template_key not in {t.key for t in config.memo_templates}:
        raise invalid_input("template_key", "unknown_template")


async def replace_recipients(session: AsyncSession, memo: Memo, route: list[MemoSignature]) -> None:
    """Строки получателей записки заменяются целиком: черновик и отправка (§3.1–3.2)."""
    await session.execute(
        delete(MemoSignature).where(
            MemoSignature.memo_id == memo.id, MemoSignature.role == SignatureRole.SIGNER
        )
    )
    session.add_all(route)


async def _checked_route(staff: StaffContext, draft: MemoDraftInput) -> list[Stop]:
    """Маршрут черновика и проверка его выбора «На ознакомление» (§13.1) — до транзакции."""
    config = await hotel_config(staff.tenant_id)
    _check_template(config, draft.template_key)
    route = await plan_route(staff, draft.recipient_ids)
    await plan_acks(
        staff,
        draft.ack_service_keys,
        draft.ack_user_ids,
        [stop.user_id for stop in route],
        enabled=config.memo_acknowledgements_enabled,
    )
    return route


def _write_draft(memo: Memo, draft: MemoDraftInput) -> None:
    memo.template_key = draft.template_key
    memo.title_ciphertext = seal_memo(memo, "title_ciphertext", draft.title)
    memo.body_ciphertext = seal_memo(memo, "body_ciphertext", draft.body)
    memo.ack_service_keys = list(draft.ack_service_keys)
    memo.ack_user_ids = list(draft.ack_user_ids)


async def create_draft(staff: StaffContext, draft: MemoDraftInput) -> uuid.UUID:
    """Новый черновик записки; автор — сотрудник сессии. Объяснительная — `explanations`.
    Получатели — выбранные и обязательные по нынешним этапам (`route.plan_route`);
    «На ознакомление» — выбор как есть (§13.1)."""
    route = await _checked_route(staff, draft)
    async with session_scope() as session:
        memo = Memo(
            id=uuid.uuid4(),
            tenant_id=staff.tenant_id,
            kind=MemoKind.MEMO,
            author_id=staff.user_id,
            status=MemoStatus.DRAFT,
        )
        _write_draft(memo, draft)
        session.add(memo)
        await session.flush()
        session.add_all(signer_rows(memo.tenant_id, memo.id, route))
    logger.info("memo_draft_created", memo_id=str(memo.id), recipients=len(route))
    return memo.id


async def update_draft(staff: StaffContext, memo_id: uuid.UUID, draft: MemoDraftInput) -> None:
    """Правка черновика автором: текст и получатели. После отправки — ERR-MEMO-002."""
    route = await _checked_route(staff, draft)
    async with session_scope() as session:
        memo, _ = await load_visible(session, staff, memo_id, lock=True)
        require_author(memo, staff, MemoStatus.DRAFT)
        if memo.kind is not MemoKind.MEMO:  # объяснительная — `update_explanation`
            raise not_found()
        _write_draft(memo, draft)
        memo.updated_at = utc_now()
        await replace_recipients(session, memo, signer_rows(memo.tenant_id, memo.id, route))
    logger.info("memo_draft_updated", memo_id=str(memo_id), recipients=len(route))


async def withdraw(staff: StaffContext, memo_id: uuid.UUID) -> None:
    """«Отозвать» — автор, пока записка не закрыта (§3.7); номер остаётся занятым."""
    async with session_scope() as session:
        memo, _ = await load_visible(session, staff, memo_id, lock=True)
        require_author(memo, staff, MemoStatus.DRAFT, MemoStatus.SIGNING, MemoStatus.QUESTION)
        memo.status = MemoStatus.WITHDRAWN
        memo.withdrawn_at = memo.updated_at = utc_now()
    logger.info("memo_withdrawn", memo_id=str(memo_id))


async def create_based_on(staff: StaffContext, memo_id: uuid.UUID) -> uuid.UUID:
    """«Создать новую на основе этой» после «На переделку» (§3.6): новый черновик с тем же
    текстом, получателями, выбором «На ознакомление» (§13.5), вложениями и ссылкой «взамен»;
    маршрут проходится с начала. Ушедших из отеля и потерявших этап черновик не берёт —
    автор увидит список заново; выключил отель ознакомление — выбора нет. Вложения — копии
    байт в байт (§5.2): не скопировался файл или не записался черновик — копии удаляются,
    черновика нет."""
    async with session_scope() as session:
        source, rows = await load_visible(session, staff, memo_id)
        require_author(source, staff, MemoStatus.RETURNED)
        attached = (await attachment_rows(session, [source.id]))[source.id]
    active = await active_members(staff.tenant_id)
    still_here = [
        user_id
        for user_id in recipient_ids(rows)
        if user_id in active and active[user_id].memo_stage is not None
    ]
    route = await plan_route(staff, still_here)
    acks_on = (await hotel_config(staff.tenant_id)).memo_acknowledgements_enabled
    copies = await copy_attachments(attached)
    try:
        async with session_scope() as session:
            memo = Memo(
                id=uuid.uuid4(),
                tenant_id=source.tenant_id,
                kind=source.kind,
                template_key=source.template_key,
                author_id=staff.user_id,
                status=MemoStatus.DRAFT,
                based_on_id=source.id,
                ack_service_keys=list(source.ack_service_keys) if acks_on else [],
                ack_user_ids=(
                    [user_id for user_id in source.ack_user_ids if user_id in active]
                    if acks_on
                    else []
                ),
            )
            memo.title_ciphertext = seal_memo(memo, "title_ciphertext", memo_title(source))
            memo.body_ciphertext = seal_memo(memo, "body_ciphertext", memo_body(source))
            session.add(memo)
            await session.flush()
            session.add_all(signer_rows(memo.tenant_id, memo.id, route))
            session.add_all(copied_rows(memo, copies))
    except BaseException:
        await delete_copies(copies)
        raise
    logger.info(
        "memo_draft_created",
        memo_id=str(memo.id),
        based_on_id=str(memo_id),
        attachments=len(copies),
    )
    return memo.id
