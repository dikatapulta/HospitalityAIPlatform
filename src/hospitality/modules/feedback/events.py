"""Доменные события дела о жалобе (spec 0119 §4, P-6) — копия канона `platform/events.py`.

Только id: слов гостя, причины и места в событии нет — outbox живёт дольше доставки, а
подписчик берёт дело через `api.py`. Подписчиков приносит PR 3 серии (перевод и вопрос
гостю после итога); до него события доставляются вхолостую.
"""

from __future__ import annotations

import uuid
from typing import ClassVar

from hospitality.shared.events import DomainEvent


class ComplaintOpened(DomainEvent):
    """В деле новые слова гостя: дело заведено или гость дописал — прежний перевод устарел."""

    event_name: ClassVar[str] = "complaint.opened"

    complaint_id: uuid.UUID


class ComplaintResolved(DomainEvent):
    """Дело закрыли мерами и итогом — гостя пора спросить, всё ли хорошо."""

    event_name: ClassVar[str] = "complaint.resolved"

    complaint_id: uuid.UUID
