"""Публичный интерфейс модуля prearrival (spec 0101 §3–§4, FOUNDATION §5.2, R-5) — копия
канона `modules/requests/api.py`.

Единственная точка входа в модуль снаружи: воркер (сверка заездов), проход ретеншна,
кабинет (полоса «Заезды из Opera не обновлялись…»), а с #1552 — веб-канал (вход гостя)
и кабинет (листок по брони). Здесь нет логики, только
контракт. С `guests` модуль говорит через `guests_api` и в одну сторону.
"""

from __future__ import annotations

from hospitality.modules.prearrival.freshness import (
    ERR_PREARRIVAL_REPORT_STALE,
    arrivals_report_stale_since,
)
from hospitality.modules.prearrival.links import (
    ERR_PREARRIVAL_INVITE_NOT_FOUND,
    ERR_PREARRIVAL_LINKS_DISABLED,
    enter_by_arrival_link,
    hash_arrival_token,
    issue_arrival_link,
)
from hospitality.modules.prearrival.models import InviteState, LinkDelivery
from hospitality.modules.prearrival.retention import delete_expired_invites
from hospitality.modules.prearrival.schemas import (
    ArrivalEntryOutcome,
    ArrivalLinkEntry,
    ArrivalLinkEntryResult,
)
from hospitality.modules.prearrival.sync import (
    ERR_PREARRIVAL_SYNC_FAILED,
    MISSED_REPORTS_TO_EXPIRE,
    sync_arrivals_from_pms,
)

__all__ = [
    "ERR_PREARRIVAL_INVITE_NOT_FOUND",
    "ERR_PREARRIVAL_LINKS_DISABLED",
    "ERR_PREARRIVAL_REPORT_STALE",
    "ERR_PREARRIVAL_SYNC_FAILED",
    "MISSED_REPORTS_TO_EXPIRE",
    "ArrivalEntryOutcome",
    "ArrivalLinkEntry",
    "ArrivalLinkEntryResult",
    "InviteState",
    "LinkDelivery",
    "arrivals_report_stale_since",
    "delete_expired_invites",
    "enter_by_arrival_link",
    "hash_arrival_token",
    "issue_arrival_link",
    "sync_arrivals_from_pms",
]
