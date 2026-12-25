"""Публичный интерфейс модуля prearrival (spec 0101 §3–§4, FOUNDATION §5.2, R-5) — копия
канона `modules/requests/api.py`.

Единственная точка входа в модуль снаружи: воркер (сверка заездов, письма), проход ретеншна,
кабинет (полоса «Заезды из Opera не обновлялись…»), веб-канал (отказ от писем), команда
`tools/arrival_optout`, а с #1552 — вход гостя и листок по брони. Здесь нет логики, только
контракт. С `guests` модуль говорит через `guests_api` и в одну сторону.
"""

from __future__ import annotations

from hospitality.modules.prearrival.alerts import (
    ERR_PREARRIVAL_LETTERS_FAILING,
    ERR_PREARRIVAL_LETTERS_KEY_CHANGED,
    ERR_PREARRIVAL_LETTERS_OVER_CAP,
)
from hospitality.modules.prearrival.freshness import (
    ERR_PREARRIVAL_REPORT_STALE,
    arrivals_report_stale_since,
)
from hospitality.modules.prearrival.letters import (
    ERR_PREARRIVAL_LETTERS_FAILED,
    OPTOUT_PATH,
    send_arrival_invites,
)
from hospitality.modules.prearrival.links import (
    ERR_PREARRIVAL_INVITE_NOT_FOUND,
    ERR_PREARRIVAL_LINKS_DISABLED,
    enter_by_arrival_link,
    hash_arrival_token,
    issue_arrival_link,
)
from hospitality.modules.prearrival.models import InviteState, LinkDelivery
from hospitality.modules.prearrival.optouts import (
    LetterOptout,
    add_letter_optout,
    letter_optout_status,
    opt_out_of_letters,
    remove_letter_optout,
)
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
    "ERR_PREARRIVAL_LETTERS_FAILED",
    "ERR_PREARRIVAL_LETTERS_FAILING",
    "ERR_PREARRIVAL_LETTERS_KEY_CHANGED",
    "ERR_PREARRIVAL_LETTERS_OVER_CAP",
    "ERR_PREARRIVAL_LINKS_DISABLED",
    "ERR_PREARRIVAL_REPORT_STALE",
    "ERR_PREARRIVAL_SYNC_FAILED",
    "MISSED_REPORTS_TO_EXPIRE",
    "OPTOUT_PATH",
    "ArrivalEntryOutcome",
    "ArrivalLinkEntry",
    "ArrivalLinkEntryResult",
    "InviteState",
    "LetterOptout",
    "LinkDelivery",
    "add_letter_optout",
    "arrivals_report_stale_since",
    "delete_expired_invites",
    "enter_by_arrival_link",
    "hash_arrival_token",
    "issue_arrival_link",
    "letter_optout_status",
    "opt_out_of_letters",
    "remove_letter_optout",
    "send_arrival_invites",
    "sync_arrivals_from_pms",
]
