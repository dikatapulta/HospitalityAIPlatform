"""Форма закупки (spec 0093 §4 п. 2, §8): «Новая закупка» и правка своего черновика.

Закупка — пара служебной записки: форма пишет черновик записки «О закупке» и закупку в
`draft` одной транзакцией (`memos_api.DraftHook`). Заголовок записки — «Что закупаем», текст —
«Сколько и для чего» и под ним подразделение, статья и сумма (`compose_body`): под ними стоят
подписи, и они печатаются. Обратно форма берёт только слова автора (`own_words`).

Превышение при `overrun = controller` (§4): контролёра бюджета в получатели добавляет сервер —
форма лишь показывает это заранее. Этап его может быть любым, и ниже этапа автора тоже: здесь
он решает о деньгах, а не проверяет старшего. Никого нет или контролёр — сам автор: черновик
сохраняется, отправку не даёт модуль (ERR-BUDGET-003).

Тексты — spec 0093 §8 и запись founder-review этого PR.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from decimal import Decimal
from typing import Annotated, Any, Final

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.budgets import api as budgets_api
from hospitality.modules.memos import api as memos_api
from hospitality.platform.budget_config import BudgetOverrun
from hospitality.platform.config import TenantConfig
from hospitality.platform.memo_config import PURCHASE_TEMPLATE_KEY
from hospitality.platform.models import BudgetAccess, MembershipStatus, UserStatus
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_team import TenantMemberView, list_tenant_members
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.staff_portal import budgets, memos_attachments, memos_card
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.budgets_purchase_memo import form_departments, form_path
from hospitality.staff_portal.budgets_views import money
from hospitality.staff_portal.memos import base_path, confirm_context
from hospitality.staff_portal.memos_people import directory, recipient_groups

# Под словами автора встают три строки с названиями до 80 знаков и суммой — запас с избытком.
MAX_DETAILS_CHARS: Final = memos_api.BODY_MAX_CHARS - 400

NEW_TITLE: Final = "Новая закупка"
DRAFT_TITLE: Final = "Черновик закупки"
FORM_HINT: Final = (
    "Закупка уходит служебной запиской на подпись. Сумма занимает лимит с отправки; откажут, "
    "вернут на переделку или отзовёте — освободится."
)
DESCRIPTION: Final = "Что закупаем"
DETAILS: Final = "Сколько и для чего"
AMOUNT: Final = "Сумма, ₸"
RECIPIENTS: Final = "Получатели"
IN_LIMIT: Final = "Свободно сейчас {free} → после этой закупки {left}."
OVER: Final = "Эта закупка превышает лимит на {over}."
OVER_BEFORE: Final = "Лимит уже исчерпан: вместе с этой закупкой превышение составит {over}."
OVER_NO_LIMIT: Final = "Лимита у подразделения нет: вся закупка идёт сверх лимита."
OVER_WARN: Final = "Отправить можно — превышение увидят все подписанты."
OVER_CONTROLLER: Final = "Превышение разрешает контролёр бюджета: {name} добавлен в получатели."
OVER_NOBODY: Final = (
    "Превышение разрешает контролёр бюджета, но другого контролёра с этапом подписи в отеле нет "
    "— отправить закупку нельзя."
)
OVER_TOO_MANY: Final = (
    "Получателей не больше {count}, а превышение подписывает ещё и контролёр бюджета — уберите "
    "одного получателя."
)
MESSAGES: Final = {
    "fill": "Заполните «Что закупаем», «Сколько и для чего» и сумму.",
    "bad_amount": "Сумма — числом больше нуля, например 150 000 или 1 250,50.",
    "no_signer": "Закупку должен подписать хотя бы один получатель.",
}
FILE_WAITING: Final = "Загрузится, когда заполните закупку"

_DEPARTMENT_LINE: Final = "Подразделение: "
_ARTICLE_LINE: Final = "Статья: "
_AMOUNT_LINE: Final = "Сумма: "

_Details = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_DETAILS_CHARS)
]


class PurchaseBody(budgets_api.PurchaseInput):
    """Поля формы: закупка, «Сколько и для чего» и получатели на подпись."""

    details: _Details
    recipient_ids: tuple[uuid.UUID, ...] = Field(default=(), max_length=memos_api.MAX_RECIPIENTS)


class PreviewBody(BaseModel):
    """Подразделение, сумма и отмеченные получатели — строке под суммой, пока форму заполняют."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    department_id: uuid.UUID
    amount: Decimal = Field(gt=0, max_digits=14, decimal_places=2)
    recipient_ids: tuple[uuid.UUID, ...] = Field(default=(), max_length=memos_api.MAX_RECIPIENTS)


def _one_line(name: str) -> str:
    return " ".join(name.split())


def compose_body(details: str, department: str, article: str | None, amount: Decimal) -> str:
    """Текст записки: слова автора и ровно три строки закупки последними."""
    return (
        f"{details}\n\n{_DEPARTMENT_LINE}{_one_line(department)}\n"
        f"{_ARTICLE_LINE}{_one_line(article or budgets_api.NO_ARTICLE)}\n"
        f"{_AMOUNT_LINE}{money(amount)}"
    )


def own_words(body: str) -> str:
    """Слова автора без строк закупки; их нет (записка старше бюджетов) — текст как есть.
    Строки — последние три, поэтому «Сумма: …» в словах автора не мешает."""
    lines = body.split("\n")
    marks = (_DEPARTMENT_LINE, _ARTICLE_LINE, _AMOUNT_LINE)
    tail = lines[-3:]
    if len(lines) < 4 or not all(
        line.startswith(mark) for line, mark in zip(tail, marks, strict=True)
    ):
        return body
    return "\n".join(lines[:-3]).rstrip()


def _controllers(
    staff: StaffContext, members: Collection[TenantMemberView]
) -> list[TenantMemberView]:
    """Кто может разрешить превышение (§4): действующий контролёр с этапом подписи, не автор.
    Обязательный получатель — первым: он в маршруте и так; дальше по этапу и имени."""
    return sorted(
        (
            member
            for member in members
            if member.budget_access is BudgetAccess.CONTROLLER
            and member.membership_status is MembershipStatus.ACTIVE
            and member.user_status is UserStatus.ACTIVE
            and member.memo_stage is not None
            and not member.is_platform_admin
            and member.user_id != staff.user_id
        ),
        key=lambda member: (
            not member.memo_stage_required,
            member.memo_stage or 0,
            member.display_name.casefold(),
        ),
    )


async def _overrun_controller(
    staff: StaffContext, recipients: Collection[uuid.UUID]
) -> TenantMemberView | None:
    """Контролёр, который разрешит превышение: уже выбранный автором, иначе первый по порядку."""
    found = _controllers(staff, await list_tenant_members(staff.tenant_id))
    return next((member for member in found if member.user_id in recipients), None) or next(
        iter(found), None
    )


def _needs_controller(
    config: TenantConfig, numbers: budgets_api.BudgetNumbers, amount: Decimal
) -> bool:
    return amount > numbers.free and config.budgets.overrun is BudgetOverrun.CONTROLLER


def over_line(numbers: budgets_api.BudgetNumbers, amount: Decimal) -> str:
    """Первая фраза о превышении. Перерасход — подразделения целиком, поэтому исчерпанный
    раньше лимит назван своими словами, а не «эта закупка превышает»."""
    if numbers.limit <= 0:
        return OVER_NO_LIMIT
    text = OVER_BEFORE if numbers.free <= 0 else OVER
    return text.format(over=money(amount - numbers.free))


async def preview(staff: StaffContext, config: TenantConfig, body: PreviewBody) -> dict[str, Any]:
    """Строка под суммой (§8) и контролёр, которого добавит сохранение."""
    if body.department_id not in {item.id for item in await form_departments(staff)}:
        raise _not_found()
    numbers = await budgets_api.department_numbers(staff, body.department_id)
    if body.amount <= numbers.free:
        line = IN_LIMIT.format(free=money(numbers.free), left=money(numbers.free - body.amount))
        return {"line": line, "over": False, "controller_id": None}
    controller, rest = None, OVER_WARN
    if _needs_controller(config, numbers, body.amount):
        controller = await _overrun_controller(staff, body.recipient_ids)
        rest = OVER_CONTROLLER.format(name=controller.display_name) if controller else OVER_NOBODY
    return {
        "line": f"{over_line(numbers, body.amount)} {rest}",
        "over": True,
        "controller_id": str(controller.user_id) if controller else None,
    }


def _not_found() -> AppError:
    return AppError(
        code=budgets_api.ERR_BUDGET_NOT_FOUND, message="Запись не найдена.", status_code=404
    )


def _too_many() -> AppError:
    return AppError(
        code=VALIDATION_ERROR_CODE,
        message=OVER_TOO_MANY.format(count=memos_api.MAX_RECIPIENTS),
        status_code=422,
        details=[{"field": "recipient_ids", "reason": "too_many"}],
    )


async def save(
    staff: StaffContext, config: TenantConfig, body: PurchaseBody, memo_id: uuid.UUID | None
) -> uuid.UUID:
    """Черновик записки и закупка одной транзакцией. Права на подразделение и статью модуль
    проверяет сам ещё раз; здесь — названия для текста записки."""
    departments = {item.id: item.name for item in await form_departments(staff)}
    articles = {item.id: item.name for item in await budgets_api.list_articles(staff)}
    if body.department_id not in departments:
        raise _not_found()
    if body.article_id is not None and body.article_id not in articles:
        raise _not_found()
    recipients = list(dict.fromkeys(body.recipient_ids))
    numbers = await budgets_api.department_numbers(staff, body.department_id)
    if _needs_controller(config, numbers, body.amount):
        controller = await _overrun_controller(staff, recipients)
        if controller is not None and controller.user_id not in recipients:
            if len(recipients) >= memos_api.MAX_RECIPIENTS:
                raise _too_many()
            recipients.append(controller.user_id)
    article = articles[body.article_id] if body.article_id is not None else None
    draft = memos_api.MemoDraftInput(
        template_key=PURCHASE_TEMPLATE_KEY,
        title=body.description,
        body=compose_body(body.details, departments[body.department_id], article, body.amount),
        recipient_ids=tuple(recipients),
    )
    fields = budgets_api.PurchaseInput(
        department_id=body.department_id,
        article_id=body.article_id,
        amount=body.amount,
        description=body.description,
    )

    async def pair(session: AsyncSession, saved_id: uuid.UUID) -> None:
        await budgets_api.save_purchase(session, staff, saved_id, fields)

    if memo_id is None:
        return await memos_api.create_draft(staff, draft, on_saved=pair)
    await memos_api.update_draft(staff, memo_id, draft, on_saved=pair)
    return memo_id


def _attachments(
    staff: StaffContext, config: TenantConfig, card: memos_api.MemoCard | None
) -> dict[str, Any] | None:
    """«Вложения» — счёт или коммерческое предложение; отметки «Денежная записка» здесь нет:
    основание требует она, а закупку держит лимит."""
    block = memos_attachments.draft_block(staff, config, card)
    if block is None:
        return None
    return {**block, "money_label": None, "waiting": FILE_WAITING}


async def form_context(
    staff: StaffContext,
    config: TenantConfig,
    *,
    memo_id: uuid.UUID | None = None,
    department_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Контекст `budget_purchase.html`: новая закупка или свой черновик (чужой и отправленный —
    404). Не распорядитель ни одного действующего подразделения — 404, кнопки у него и нет."""
    departments = await form_departments(staff)
    if not departments:
        raise HTTPException(status_code=404)
    card = await memos_card.own_draft(staff, memo_id) if memo_id is not None else None
    if card is not None and card.kind is not memos_api.MemoKind.MEMO:
        raise HTTPException(status_code=404)
    purchase = await budgets_api.own_purchase(staff, card.id) if card is not None else None
    chosen = purchase.department_id if purchase is not None else department_id
    if chosen not in {item.id for item in departments}:
        chosen = departments[0].id
    people = await directory(staff)
    groups = recipient_groups(staff, people, set(card.recipient_ids) if card else set())
    section = f"/staff/{staff.tenant_slug}/budgets"
    return {
        **confirm_context(staff),
        "page_title": DRAFT_TITLE if card is not None else NEW_TITLE,
        "section_title": budgets.NAV_TITLE,
        "form_hint": FORM_HINT,
        "purchase_api": f"/staff/{staff.tenant_slug}/api/budgets/purchases",
        "form_path": form_path(staff),
        "draft": {
            "id": str(card.id) if card is not None else "",
            "description": card.title if card is not None else "",
            "details": own_words(card.body) if card is not None else "",
            "amount": f"{purchase.amount:f}".replace(".", ",").removesuffix(",00")
            if purchase is not None
            else "",
        },
        "departments": [
            {"id": str(item.id), "name": item.name, "selected": item.id == chosen}
            for item in departments
        ],
        "articles": [
            {
                "id": str(item.id),
                "name": item.name,
                "selected": purchase is not None and item.id == purchase.article_id,
            }
            for item in await budgets_api.list_articles(staff)
            if item.is_active
        ],
        "no_article": budgets_api.NO_ARTICLE,
        "labels": {
            "description": DESCRIPTION,
            "details": DETAILS,
            "amount": AMOUNT,
        },
        "form_messages": MESSAGES,
        "recipient_groups": [
            {**group, "title": texts.STAGE.format(stage=group["stage"])} for group in groups
        ],
        "recipient_texts": {**texts.RECIPIENT_TEXTS, "label": RECIPIENTS},
        "picker_words": texts.PICKER_WORDS,
        "no_stages": texts.NO_STAGES,
        "send_label": texts.SEND_TO_SIGNERS,
        "attachments": _attachments(staff, config, card),
        "deposit": None,
        "max_recipients": memos_api.MAX_RECIPIENTS,
        "description_max": memos_api.TITLE_MAX_CHARS,
        "details_max": MAX_DETAILS_CHARS,
        "memos_href": f"{base_path(staff.tenant_slug)}/mine",
        "back_href": f"{section}/departments/{chosen}",
    }
