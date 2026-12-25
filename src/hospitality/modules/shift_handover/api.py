"""Публичный интерфейс модуля shift_handover (spec 0103, ADR-034, FOUNDATION §5.2, R-5) —
копия канона `modules/requests/api.py`.

Единственная точка входа в модуль снаружи: кабинет (`staff_portal`, экран «Касса») импортирует
ТОЛЬКО отсюда — остальные файлы модуля приватны (контракт 5 import-linter). Здесь нет логики,
только контракт. Событий модуль не публикует; подписчик выезда гостя `on_stay_checked_out`
подключает воркер, шаг ретеншна `clear_expired_tail_texts` — проход текстов гостя (#1562).
Подписи смены в своей сессии — `signer_options`, `awaiting_signatures`, `begin_signature` /
`complete_signature` (§6, #1564); подтверждение коллеги паролем на общем экране — подпись
`begin/complete_colleague_signature` и возврат гостю `begin/complete_colleague_return` (#1565).
Лист для печати — `print_handover` (§8, #1563).
Суммы Opera модуль читает портом PMS (`shared/ports/pms.fetch_payment_totals`, spec 0103 §7).
"""

from __future__ import annotations

from hospitality.modules.shift_handover.access import previous_shift
from hospitality.modules.shift_handover.blank import SIGNERS_PER_SIDE
from hospitality.modules.shift_handover.closing import pass_on_paper, reopen, sign_on_paper
from hospitality.modules.shift_handover.colleague import (
    begin_colleague_return,
    begin_colleague_signature,
    colleague_options,
    complete_colleague_return,
    complete_colleague_signature,
)
from hospitality.modules.shift_handover.correction import (
    ACTION_CORRECT,
    begin_correction,
    complete_correction,
)
from hospitality.modules.shift_handover.errors import (
    ERR_HANDOVER_BAD_VALUE,
    ERR_HANDOVER_NOT_FOUND,
    ERR_HANDOVER_PMS_UNAVAILABLE,
    ERR_HANDOVER_SENIOR_ONLY,
    ERR_HANDOVER_UNKNOWN_FIELD,
    ERR_HANDOVER_WRONG_STATE,
)
from hospitality.modules.shift_handover.history import list_handovers
from hospitality.modules.shift_handover.models import HandoverStatus, SheetKind
from hospitality.modules.shift_handover.pms_pull import pull_from_pms
from hospitality.modules.shift_handover.printing import HandoverPrint, print_handover
from hospitality.modules.shift_handover.schemas import (
    BankRow,
    BlankRead,
    Check,
    CountCell,
    FieldChange,
    HandoverRead,
    HandoverSummary,
    PasskeyAnswer,
    PasswordAnswer,
    RevisionRead,
    SheetNumbers,
)
from hospitality.modules.shift_handover.service import (
    freeze,
    get_handover,
    open_current,
    open_handover,
    save_field,
)
from hospitality.modules.shift_handover.signature_models import SignatureMethod, SignatureSide
from hospitality.modules.shift_handover.signature_schemas import (
    MAX_REMARK_CHARS,
    AwaitingSignature,
    Roster,
    SignatureRead,
    SignerOption,
)
from hospitality.modules.shift_handover.signing import (
    ACTION_ACCEPT,
    ACTION_HAND_OVER,
    awaiting_signatures,
    begin_signature,
    complete_signature,
    signer_options,
)
from hospitality.modules.shift_handover.tail_close import (
    begin_tail_close,
    close_tail,
    complete_tail_close,
    erase_tail_text,
    needs_confirmation,
)
from hospitality.modules.shift_handover.tail_departure import on_stay_checked_out
from hospitality.modules.shift_handover.tail_models import (
    MAX_ROOMS_CHARS,
    MAX_TAIL_NOTE_CHARS,
    MAX_TAIL_TEXT_CHARS,
    TailEventKind,
    TailKind,
    TailOutcome,
)
from hospitality.modules.shift_handover.tail_retention import clear_expired_tail_texts
from hospitality.modules.shift_handover.tail_schemas import (
    CurrencyTotal,
    TailBoard,
    TailChange,
    TailEventRead,
    TailInput,
    TailNote,
    TailRead,
)
from hospitality.modules.shift_handover.tails import (
    add_note,
    change_tail,
    count_departed_open,
    open_tail,
    reopen_tail,
    stays_with_open_tails,
    tail_board,
)

__all__ = [
    "ACTION_ACCEPT",
    "ACTION_CORRECT",
    "ACTION_HAND_OVER",
    "ERR_HANDOVER_BAD_VALUE",
    "ERR_HANDOVER_NOT_FOUND",
    "ERR_HANDOVER_PMS_UNAVAILABLE",
    "ERR_HANDOVER_SENIOR_ONLY",
    "ERR_HANDOVER_UNKNOWN_FIELD",
    "ERR_HANDOVER_WRONG_STATE",
    "MAX_REMARK_CHARS",
    "MAX_ROOMS_CHARS",
    "MAX_TAIL_NOTE_CHARS",
    "MAX_TAIL_TEXT_CHARS",
    "SIGNERS_PER_SIDE",
    "AwaitingSignature",
    "BankRow",
    "BlankRead",
    "Check",
    "CountCell",
    "CurrencyTotal",
    "FieldChange",
    "HandoverPrint",
    "HandoverRead",
    "HandoverStatus",
    "HandoverSummary",
    "PasskeyAnswer",
    "PasswordAnswer",
    "RevisionRead",
    "Roster",
    "SheetKind",
    "SheetNumbers",
    "SignatureMethod",
    "SignatureRead",
    "SignatureSide",
    "SignerOption",
    "TailBoard",
    "TailChange",
    "TailEventKind",
    "TailEventRead",
    "TailInput",
    "TailKind",
    "TailNote",
    "TailOutcome",
    "TailRead",
    "add_note",
    "awaiting_signatures",
    "begin_colleague_return",
    "begin_colleague_signature",
    "begin_correction",
    "begin_signature",
    "begin_tail_close",
    "change_tail",
    "clear_expired_tail_texts",
    "close_tail",
    "colleague_options",
    "complete_colleague_return",
    "complete_colleague_signature",
    "complete_correction",
    "complete_signature",
    "complete_tail_close",
    "count_departed_open",
    "erase_tail_text",
    "freeze",
    "get_handover",
    "list_handovers",
    "needs_confirmation",
    "on_stay_checked_out",
    "open_current",
    "open_handover",
    "open_tail",
    "pass_on_paper",
    "previous_shift",
    "print_handover",
    "pull_from_pms",
    "reopen",
    "reopen_tail",
    "save_field",
    "sign_on_paper",
    "signer_options",
    "stays_with_open_tails",
    "tail_board",
]
