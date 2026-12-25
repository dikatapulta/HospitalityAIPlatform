"""Публичный интерфейс модуля prearrival (spec 0101 §3–§4, FOUNDATION §5.2, R-5) — копия
канона `modules/requests/api.py`.

Единственная точка входа в модуль снаружи: воркер (сверка заездов), проход ретеншна,
веб-канал (страница и вход гостя по ссылке заезда) и кабинет (листок по брони, полоса
«Заезды из Opera не обновлялись…»). Здесь нет логики, только контракт. С `guests`
модуль говорит через `guests_api` и в одну сторону.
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
    ArrivalInviteRead,
    ArrivalLinkEntry,
    ArrivalLinkEntryResult,
    ArrivalLinkState,
    ArrivalLinkView,
    ArrivalSlip,
)
from hospitality.modules.prearrival.slips import (
    MAX_BOOKING_MATCHES,
    arrival_entries,
    count_day_slips,
    find_arrival_invites,
    issue_day_slips,
    issue_slip,
)
from hospitality.modules.prearrival.sync import (
    ERR_PREARRIVAL_SYNC_FAILED,
    MISSED_REPORTS_TO_EXPIRE,
    sync_arrivals_from_pms,
)
from hospitality.modules.prearrival.view import view_arrival_link

__all__ = [
    "ERR_PREARRIVAL_INVITE_NOT_FOUND",
    "ERR_PREARRIVAL_LETTERS_FAILED",
    "ERR_PREARRIVAL_LETTERS_FAILING",
    "ERR_PREARRIVAL_LETTERS_KEY_CHANGED",
    "ERR_PREARRIVAL_LETTERS_OVER_CAP",
    "ERR_PREARRIVAL_LINKS_DISABLED",
    "ERR_PREARRIVAL_REPORT_STALE",
    "ERR_PREARRIVAL_SYNC_FAILED",
    "MAX_BOOKING_MATCHES",
    "MISSED_REPORTS_TO_EXPIRE",
    "OPTOUT_PATH",
    "ArrivalEntryOutcome",
    "ArrivalInviteRead",
    "ArrivalLinkEntry",
    "ArrivalLinkEntryResult",
    "ArrivalLinkState",
    "ArrivalLinkView",
    "ArrivalSlip",
    "InviteState",
    "LetterOptout",
    "LinkDelivery",
    "arrival_entries",
    "arrivals_report_stale_since",
    "count_day_slips",
    "delete_expired_invites",
    "enter_by_arrival_link",
    "find_arrival_invites",
    "hash_arrival_token",
    "add_letter_optout",
    "letter_optout_status",
    "opt_out_of_letters",
    "remove_letter_optout",
    "send_arrival_invites",
    "issue_arrival_link",
    "issue_day_slips",
    "issue_slip",
    "sync_arrivals_from_pms",
    "view_arrival_link",
]
