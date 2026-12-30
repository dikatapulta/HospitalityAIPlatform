"""Карточка жалобы в очереди и на «Обзоре» (spec 0119 §3, #1938).

В очереди она — обычная заявка службы жалоб, но двигает её только дело: действий у неё нет.
Служба жалоб и менеджер видят ссылку «Открыть дело». Ресепшен карточку видит и слышит
(срочная, третья ступень лестницы), а дело ему закрыто, и ночью он может быть на месте один:
ему карточка говорит, что сделать, — позвать дежурного менеджера, а если гость просил
человека, подойти самому. Слов гостя и причины здесь нет: их нет и в ответе домена
(`feedback_api.ComplaintCardRef`).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal import complaint_rights, sent_requests

OPEN_LABEL: Final = "Открыть дело"
_WHO_READS: Final = "Дело открывают только служба «{service}» и менеджер отеля."
_CALL_MANAGER: Final = (
    "Позовите дежурного менеджера: он возьмёт жалобу в разделе «Жалобы» и решит, что делать."
)
_GO_YOURSELF: Final = (
    "Гость в комнате {room} просит, чтобы к нему подошли. Менеджера нет рядом — подойдите сами."
)
_GUEST_WAITS: Final = "Гость просит, чтобы к нему подошли. Где он, знает дежурный менеджер."


@dataclass(frozen=True)
class ComplaintLine:
    """Что карточка говорит смотрящему. `href` — дело, если оно ему открыто."""

    panel_title: str
    title: str
    hints: tuple[str, ...]
    href: str | None


async def load_lines(
    staff: StaffContext,
    requests: Sequence[requests_api.ServiceRequestRead],
    *,
    late_ids: Collection[uuid.UUID],
    service_names: Mapping[uuid.UUID, str],
    is_sent: bool = False,
) -> dict[uuid.UUID, ComplaintLine]:
    """Строки карточек жалоб среди `requests`; жалоб нет — пусто без запроса.

    `late_ids` — просроченные: невзятая срочная или просроченная ждать службу больше не может,
    и ресепшен зовёт менеджера; остальные — дело службы жалоб.
    `is_sent` — вкладка «Отправленные»: сотрудник смотрит на записанное им, звать некого.
    """
    cards = [r for r in requests if r.origin is requests_api.ServiceRequestOrigin.COMPLAINT]
    if not cards:
        return {}
    refs = await feedback_api.complaints_of_cards(
        [card.id for card in cards], by=complaint_rights.reader(staff)
    )
    return {
        card.id: _line(
            staff.tenant_slug,
            card,
            refs.get(card.id),
            service=service_names.get(card.category_id, "—"),
            calls=not is_sent and (card.is_urgent or card.id in late_ids),
        )
        for card in cards
    }


def with_complaint(card: dict[str, Any], line: ComplaintLine | None) -> dict[str, Any]:
    """Карточка очереди без действий и со строкой жалобы; не жалоба — как была."""
    if line is None:
        return card | {"complaint": None}
    return sent_requests.read_only(card) | {"complaint": line, "summary": line.title}


def _line(
    tenant_slug: str,
    card: requests_api.ServiceRequestRead,
    ref: feedback_api.ComplaintCardRef | None,
    *,
    service: str,
    calls: bool,
) -> ComplaintLine:
    if ref is None:
        # Срочная уже заведена, а эта закрыта: пока новая не завелась, дело отвечает и по прежней.
        name = card.summary.partition(" — ")[0]
        return ComplaintLine(name, f"{name} — вместо неё пришла срочная", (), None)
    name = f"Жалоба №{ref.number}"
    is_new = card.status is requests_api.RequestStatus.NEW
    if ref.complaint_id is not None:
        todo = "гость просит подойти" if ref.wants_person else "откройте дело"
        title = f"{name} — {todo}" if is_new else name
        return ComplaintLine(
            name, title, (), complaint_rights.case_path(tenant_slug, ref.complaint_id)
        )
    who_reads = _WHO_READS.replace("{service}", service)
    if not is_new:
        in_progress = card.status is requests_api.RequestStatus.IN_PROGRESS
        return ComplaintLine(
            name, f"{name} — ей уже занимаются" if in_progress else name, (who_reads,), None
        )
    if not calls:
        return ComplaintLine(name, f"{name} — ждёт службу «{service}»", (who_reads,), None)
    title = f"{name} — позовите дежурного менеджера"
    hints = [_CALL_MANAGER, who_reads]
    if ref.wants_person:
        title = f"{name} — гость просит подойти, позовите дежурного менеджера"
        room = card.room_number
        hints.insert(0, _GO_YOURSELF.replace("{room}", room) if room else _GUEST_WAITS)
    return ComplaintLine(name, title, tuple(hints), None)
