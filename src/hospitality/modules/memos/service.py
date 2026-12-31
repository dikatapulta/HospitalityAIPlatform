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
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.access import (
    active_members,
    invalid_input,
    load_visible,
    not_found,
    recipient_ids,
    require_author,
    wrong_state,
)
from hospitality.modules.memos.acks import plan_acks
from hospitality.modules.memos.attachments import (
    check_unsent_room,
    copied_rows,
    copy_attachments,
    delete_copies,
    latest_attachment_rows,
)
from hospitality.modules.memos.banquet_route import is_banquet
from hospitality.modules.memos.banquet_store import (
    is_closed,
    linked_banquet,
    place_holder,
    put_on_place,
    replaces,
)
from hospitality.modules.memos.codec import (
    memo_body,
    memo_deposit,
    memo_form,
    memo_title,
    seal_deposit,
    seal_form,
    seal_memo,
)
from hospitality.modules.memos.deposit import draft_deposit, masked
from hospitality.modules.memos.deposit_schemas import DepositRecord
from hospitality.modules.memos.editions import (
    revision_body,
    revision_deposit,
    revision_rows,
    revision_title,
)
from hospitality.modules.memos.execution_schemas import MemoForm
from hospitality.modules.memos.models import (
    Memo,
    MemoCounter,
    MemoKind,
    MemoSignature,
    MemoStatus,
    SignatureRole,
)
from hospitality.modules.memos.pairing import CopyHook, DraftHook, StepHook, follow_step
from hospitality.modules.memos.payment_route import copied_form, draft_form, stage_recipients
from hospitality.modules.memos.payout_route import (
    draft_payout,
    is_payout_form,
    refuse_not_for_payout,
)
from hospitality.modules.memos.revision_tasks import close_task
from hospitality.modules.memos.route import Stop, plan_route, signer_rows
from hospitality.modules.memos.schemas import MemoDraftInput
from hospitality.platform.config import TenantConfig, load_tenant_config
from hospitality.platform.memo_config import PURCHASE_TEMPLATE_KEY
from hospitality.platform.memo_routes_config import MemoRouteKind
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


def _check_template(config: TenantConfig, draft: MemoDraftInput) -> DepositRecord | None:
    """Шаблон отеля или свободная форма; «Возврат депозита» — с полями (spec 0095 §3).
    У отеля с бюджетами «О закупке» известна и без шаблона: её пишет форма (spec 0093 §4)."""
    deposit = draft_deposit(config, draft)
    known = {t.key for t in config.memo_templates}
    if config.budgets_enabled:
        known.add(PURCHASE_TEMPLATE_KEY)
    if deposit is None and draft.template_key is not None and draft.template_key not in known:
        raise invalid_input("template_key", "unknown_template")
    return deposit


async def replace_recipients(session: AsyncSession, memo: Memo, route: list[MemoSignature]) -> None:
    """Строки получателей записки заменяются целиком: черновик и отправка (§3.1–3.2)."""
    await session.execute(
        delete(MemoSignature).where(
            MemoSignature.memo_id == memo.id, MemoSignature.role == SignatureRole.SIGNER
        )
    )
    session.add_all(route)


@dataclass(frozen=True)
class _Checked:
    """Проверенный черновик: маршрут этапов, поля «Возврата депозита» и форма порядка (spec 0117
    §4). `title` — заголовок из порядка выплаты; у остальных — None, его пишет автор."""

    route: list[Stop]
    deposit: DepositRecord | None = None
    form: MemoForm | None = None
    title: str | None = None


async def _checked_draft(staff: StaffContext, draft: MemoDraftInput) -> _Checked:
    """Проверка черновика до транзакции — и выбора «На ознакомление» (§13.1). Шаги порядка в
    черновик не пишутся: их добавит отправка. У записки о возврате и у выплаты получателей в
    черновике нет: маршрут шагами собирает отправка (spec 0095 §4, spec 0117 §4)."""
    config = await hotel_config(staff.tenant_id)
    payout = draft_payout(staff, config, draft)
    if payout is not None:
        return _Checked([], form=MemoForm(kind=MemoRouteKind.PAYOUT), title=payout.title)
    deposit = _check_template(config, draft)
    form = draft_form(config, draft)
    route = [] if deposit is not None else await plan_route(staff, draft.recipient_ids)
    await plan_acks(
        staff,
        draft.ack_service_keys,
        draft.ack_user_ids,
        [stop.user_id for stop in route],
        enabled=config.memo_acknowledgements_enabled,
    )
    return _Checked(route, deposit, form)


def _write_draft(memo: Memo, draft: MemoDraftInput, checked: _Checked) -> None:
    """У записки о возврате и у выплаты номер карты в тексте маскируется до шифрования (NG-3);
    заголовок выплаты — из порядка, присланный автором не берётся (spec 0117 §9)."""
    title, body = checked.title or draft.title, draft.body
    if checked.deposit is not None or is_payout_form(checked.form):
        title, body = masked(title), masked(body)
    memo.template_key = draft.template_key
    memo.title_ciphertext = seal_memo(memo, "title_ciphertext", title)
    memo.body_ciphertext = seal_memo(memo, "body_ciphertext", body)
    memo.deposit_ciphertext = (
        None if checked.deposit is None else seal_deposit(memo, checked.deposit)
    )
    memo.form_ciphertext = None if checked.form is None else seal_form(memo, checked.form)
    memo.ack_service_keys = list(draft.ack_service_keys)
    memo.ack_user_ids = list(draft.ack_user_ids)
    memo.monetary = draft.monetary


async def create_draft(
    staff: StaffContext, draft: MemoDraftInput, *, on_saved: DraftHook | None = None
) -> uuid.UUID:
    """Новый черновик записки; автор — сотрудник сессии. Объяснительная — `explanations`.
    Получатели — выбранные и обязательные по нынешним этапам (`route.plan_route`);
    «На ознакомление» — выбор как есть (§13.1). `on_saved` — пара записки (`pairing`)."""
    checked = await _checked_draft(staff, draft)
    async with session_scope() as session:
        memo = Memo(
            id=uuid.uuid4(),
            tenant_id=staff.tenant_id,
            kind=MemoKind.MEMO,
            author_id=staff.user_id,
            status=MemoStatus.DRAFT,
        )
        _write_draft(memo, draft, checked)
        session.add(memo)
        await session.flush()
        session.add_all(signer_rows(memo.tenant_id, memo.id, checked.route))
        if on_saved is not None:
            await on_saved(session, memo.id)
    logger.info("memo_draft_created", memo_id=str(memo.id), recipients=len(checked.route))
    return memo.id


async def _update_banquet_text(
    staff: StaffContext, memo_id: uuid.UUID, draft: MemoDraftInput
) -> bool:
    """Черновик банкета: заголовок, шаблон и данные мероприятия записка держит сама, что бы ни
    прислал браузер, — иначе она стала бы обычной, с «На ознакомление» и моделью (spec 0117 §9).
    Записка не банкетная — False."""
    async with session_scope() as session:
        memo, _ = await load_visible(session, staff, memo_id, lock=True)
        if not is_banquet(memo):
            return False
        require_author(memo, staff, MemoStatus.DRAFT)
        refuse_not_for_payout(draft)
        memo.body_ciphertext = seal_memo(memo, "body_ciphertext", masked(draft.body))
        memo.updated_at = utc_now()
    logger.info("memo_draft_updated", memo_id=str(memo_id), recipients=0)
    return True


async def update_draft(
    staff: StaffContext,
    memo_id: uuid.UUID,
    draft: MemoDraftInput,
    *,
    on_saved: DraftHook | None = None,
) -> None:
    """Правка черновика автором: текст и получатели. После отправки — ERR-MEMO-002. У записки
    банкета правится только текст (`_update_banquet_text`)."""
    if await _update_banquet_text(staff, memo_id, draft):
        return
    checked = await _checked_draft(staff, draft)
    async with session_scope() as session:
        memo, _ = await load_visible(session, staff, memo_id, lock=True)
        require_author(memo, staff, MemoStatus.DRAFT)
        if memo.kind is not MemoKind.MEMO:  # объяснительная — `update_explanation`
            raise not_found()
        _write_draft(memo, draft, checked)
        memo.updated_at = utc_now()
        await replace_recipients(session, memo, signer_rows(memo.tenant_id, memo.id, checked.route))
        if on_saved is not None:
            await on_saved(session, memo.id)
    logger.info("memo_draft_updated", memo_id=str(memo_id), recipients=len(checked.route))


async def withdraw(
    staff: StaffContext, memo_id: uuid.UUID, *, on_step: StepHook | None = None
) -> None:
    """«Отозвать» — автор, пока записка не закрыта (§3.7), и на доработке (spec 0095 §5):
    доработка закрывается вместе с запиской; номер остаётся занятым."""
    async with session_scope() as session:
        memo, rows = await load_visible(session, staff, memo_id, lock=True)
        require_author(
            memo,
            staff,
            MemoStatus.DRAFT,
            MemoStatus.SIGNING,
            MemoStatus.QUESTION,
            MemoStatus.REVISING,
        )
        now = utc_now()
        if memo.status is MemoStatus.REVISING:
            await close_task(session, memo, now)
        memo.status = MemoStatus.WITHDRAWN
        memo.withdrawn_at = memo.updated_at = now
        await follow_step(session, on_step, memo, recipient_ids(rows), sent=False)
    logger.info("memo_withdrawn", memo_id=str(memo_id))


@dataclass(frozen=True)
class BasedOn:
    """Запись «на основе» (§3.6): новый черновик или созданная раньше из той же возвращённой
    записки с вложениями (sec#62); `draft` — черновик ли она ещё (иначе открывается карточка)."""

    id: uuid.UUID
    draft: bool


async def _earlier_copy(
    session: AsyncSession, source_id: uuid.UUID, *, banquet: bool = False
) -> BasedOn | None:
    """Запись, уже созданная на основе этой, — под блокировкой исходной: два нажатия разом
    второй копии файлов не оставят. У записки банкета — та, что заняла её место, под блокировкой
    мероприятия: двух живых записок об одном банкете быть не должно (spec 0117 §6). Мероприятие
    изменили или отменили — ERR-MEMO-002: записка прежней версии платила бы второй раз."""
    if banquet:
        await linked_banquet(session, source_id, lock=True)
        if await is_closed(session, source_id):
            raise wrong_state()
        holder = await place_holder(session, source_id)
        return None if holder is None else BasedOn(holder.id, holder.status is MemoStatus.DRAFT)
    await session.execute(select(Memo.id).where(Memo.id == source_id).with_for_update())
    earlier = (
        await session.execute(
            select(Memo.id, Memo.status)
            .where(Memo.based_on_id == source_id)
            .order_by(Memo.created_at)
            .limit(1)
        )
    ).first()
    return None if earlier is None else BasedOn(earlier.id, earlier.status is MemoStatus.DRAFT)


async def create_based_on(
    staff: StaffContext, memo_id: uuid.UUID, *, on_copied: CopyHook | None = None
) -> BasedOn:
    """«Создать новую на основе этой» после «На переделку» (§3.6): новый черновик с тем же
    текстом, получателями, выбором «На ознакомление» (§13.5), вложениями, отметкой «Денежная
    записка» со способом оплаты (spec 0117 §4) и ссылкой «взамен»;
    маршрут проходится с начала; заголовок, текст, поля и вложения — последней редакции (spec 0095
    §5); у записки о возврате маршрут шагами соберёт отправка (§4), как и у выплаты (spec 0117 §4).
    Записку банкета заменяют и отозванную: подписант ушёл в отпуск — её отзывают и пишут заново на
    том же месте, две другие идут дальше (spec 0117 §4, §6).
    Ушедших из отеля и потерявших этап черновик не берёт — автор увидит список заново; выключил
    отель ознакомление — выбора нет. Вложения — копии
    байт в байт (§5.2): не скопировался файл или не записался черновик — копии удаляются,
    черновика нет. У возвращённой записки с вложениями «на основе» одна (sec#62): повтор
    открывает уже созданную, а не копирует файлы ещё раз. Копии не войдут в потолок
    неотправленных автора — `unsent_attachments_full` до копирования (sec#63)."""
    async with session_scope() as session:
        source, rows = await load_visible(session, staff, memo_id)
        banquet = is_banquet(source)
        withdrawn = (MemoStatus.WITHDRAWN,) if banquet else ()
        require_author(source, staff, MemoStatus.RETURNED, *withdrawn)
        attached = (await latest_attachment_rows(session, [source.id]))[source.id]
        revisions = (await revision_rows(session, [source.id]))[source.id]
        once = bool(attached) or banquet
        earlier = await _earlier_copy(session, source.id, banquet=banquet) if once else None
        size = sum(row.size_bytes for row in attached)
        if earlier is None:
            await check_unsent_room(session, staff, size, lock=False)
    if earlier is not None:
        return earlier
    active = await active_members(staff.tenant_id)
    still_here = [
        user_id
        for user_id in stage_recipients(rows)  # людей порядка соберёт отправка (spec 0117 §4)
        if user_id in active and active[user_id].memo_stage is not None
    ]
    last = revisions[-1] if revisions else None
    body = memo_body(source) if last is None else revision_body(last)
    deposit = memo_deposit(source) if last is None else revision_deposit(last)
    titled = [title for row in revisions if (title := revision_title(row)) is not None]
    title = titled[-1] if titled else memo_title(source)
    config = await hotel_config(staff.tenant_id)
    acks_on = config.memo_acknowledgements_enabled
    form = copied_form(config, memo_form(source))
    # Обязательные этапы к возврату депозита, выплате и банкету не добавляются: порядок свой.
    by_steps = deposit is not None or (form is not None and form.own_route)
    route = [] if by_steps else await plan_route(staff, still_here)
    copies = await copy_attachments(attached)
    try:
        async with session_scope() as session:
            earlier = await _earlier_copy(session, source.id, banquet=banquet) if once else None
            if earlier is not None:
                await delete_copies(copies)
                return earlier
            await check_unsent_room(session, staff, size, lock=True)
            memo = Memo(
                id=uuid.uuid4(),
                tenant_id=source.tenant_id,
                kind=source.kind,
                template_key=source.template_key,
                author_id=staff.user_id,
                status=MemoStatus.DRAFT,
                based_on_id=replaces(source),
                monetary=source.monetary,
                ack_service_keys=list(source.ack_service_keys) if acks_on else [],
                ack_user_ids=(
                    [user_id for user_id in source.ack_user_ids if user_id in active]
                    if acks_on
                    else []
                ),
            )
            memo.title_ciphertext = seal_memo(memo, "title_ciphertext", title)
            memo.body_ciphertext = seal_memo(memo, "body_ciphertext", body)
            if deposit is not None:
                memo.deposit_ciphertext = seal_deposit(memo, deposit)
            if form is not None:
                memo.form_ciphertext = seal_form(memo, form)
            session.add(memo)
            await session.flush()
            session.add_all(signer_rows(memo.tenant_id, memo.id, route))
            session.add_all(copied_rows(memo, copies))
            if banquet:
                await put_on_place(session, source.id, memo)
            if on_copied is not None:
                await on_copied(session, source.id, memo.id)
    except BaseException:
        await delete_copies(copies)
        raise
    logger.info(
        "memo_draft_created",
        memo_id=str(memo.id),
        based_on_id=str(memo_id),
        attachments=len(copies),
    )
    return BasedOn(memo.id, draft=True)
