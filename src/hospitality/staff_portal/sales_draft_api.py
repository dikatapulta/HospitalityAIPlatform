"""JSON-действие «Предложить ответ» (spec 0098 §7; #1517); зовёт `static/sales_draft.js`.

Канон — `memos_format_api.py` и `sales_api.py`: CSRF-щит и отметка доступа (`sales.action`),
выключатель контура и модель (иначе 404), отметка согласия на Anthropic (`ai_consent.require`,
403 ERR-AUTH-003) — всё до вызова шлюза; полномочие `work`, открытый запрос и живую ленту
проверяет модуль (006, 001, 002). Ответ — только предложение: ничего не сохраняет и не
отправляет (P-9). «Короче» и «Подробнее» — тот же вызов с другой длиной. Ошибки шлюза уходят
конвертом с кодом (ERR-AI-001/002/003/007): сотрудник видит «Черновик сейчас не получить».

`letter = client_letter` — «Ответ на письмо клиента» (spec 0100 §10): последнее письмо клиента
обезличивается до сборки запроса; режима на сервере нет — 404, письма нет — 001, обезличиватель
не ответил — 503 ERR-ANONYMIZER-001, и модели не уходит ничего.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from hospitality.ai.gateway import api as gateway
from hospitality.ai.sales import draft as sales_drafts
from hospitality.ai.sales.draft import Language, Length, Letter
from hospitality.ai.sales.letter import anonymize_letter
from hospitality.modules.sales import api as sales_api
from hospitality.staff_portal import ai_consent, sales, sales_draft
from hospitality.staff_portal.ai_consent import AiSection
from hospitality.staff_portal.sales_views import member_names

router = APIRouter(prefix="/{tenant_slug}/api", tags=["staff-portal"])


def get_sales_draft_provider() -> gateway.LlmProvider | None:
    """Боевой провайдер шлюза (None — по модели назначения); тесты подменяют его
    Fake-адаптером (ADR-007)."""
    return None


DraftProvider = Annotated[gateway.LlmProvider | None, Depends(get_sales_draft_provider)]


class DraftBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    letter: Letter
    language: Language
    length: Length = Length.NORMAL


@router.post(
    "/sales/inquiries/{inquiry_id}/draft",
    summary="Продажи: «Предложить ответ» — черновик письма от модели (spec 0098 §7)",
)
async def propose_sales_reply(
    request: Request,
    tenant_slug: str,
    inquiry_id: uuid.UUID,
    body: DraftBody,
    provider: DraftProvider,
) -> dict[str, Any]:
    del tenant_slug
    staff, config, actor = await sales.action(request)
    from_letter = body.letter is Letter.CLIENT_LETTER
    if not (sales_draft.from_letter_on() if from_letter else sales_draft.switched_on()):
        raise HTTPException(status_code=404)
    ai_consent.require(staff, AiSection.SALES_DRAFT)
    card = await sales_api.get_draft_card(actor, inquiry_id)
    letterhead = config.sales.letterhead
    hotel = letterhead.name if letterhead is not None else staff.tenant_name
    members = tuple((await member_names(staff)).values())
    client_letter = None
    if from_letter:
        client_letter = await anonymize_letter(
            await sales_api.get_client_letter(actor, inquiry_id),
            card.known,
            people=members,
            hotel=hotel,
        )
    draft = sales_drafts.build_request(
        card,
        letter=body.letter,
        language=body.language,
        length=body.length,
        hotel=hotel,
        private=members,
        client_letter=client_letter,
    )
    result = await sales_drafts.write_draft(
        draft, language=body.language, sender=staff.display_name, provider=provider
    )
    return {
        "text": result.text,
        "sums": list(result.doubtful),
        "unfilled": list(result.unfilled),
        "price_note": sales_draft.PRICE_NOTES.get(card.price),
        "letter_note": sales_draft.LETTER_CUT_NOTE if client_letter and client_letter.cut else None,
        "seen": result.seen,
    }
