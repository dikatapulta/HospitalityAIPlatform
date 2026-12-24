"""Публичный интерфейс модуля shift_handover (spec 0103, ADR-034, FOUNDATION §5.2, R-5) —
копия канона `modules/requests/api.py`.

Единственная точка входа в модуль снаружи: кабинет (`staff_portal`, экран «Касса») импортирует
ТОЛЬКО отсюда — остальные файлы модуля приватны (контракт 5 import-linter). Здесь нет логики,
только контракт. Событий модуль пока не публикует: выезд гостя с хвостом — шаг хвостов (#1562).
Подписи смены в своей сессии — `signer_options`, `awaiting_signatures`, `begin_signature` /
`complete_signature` (§6, #1564).
Суммы Opera модуль читает портом PMS (`shared/ports/pms.fetch_payment_totals`, spec 0103 §7).
"""

from __future__ import annotations

from hospitality.modules.shift_handover.access import previous_shift
from hospitality.modules.shift_handover.closing import pass_on_paper, reopen, sign_on_paper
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
    "AwaitingSignature",
    "BankRow",
    "BlankRead",
    "Check",
    "CountCell",
    "FieldChange",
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
    "awaiting_signatures",
    "begin_correction",
    "begin_signature",
    "complete_correction",
    "complete_signature",
    "freeze",
    "get_handover",
    "list_handovers",
    "open_current",
    "open_handover",
    "pass_on_paper",
    "previous_shift",
    "pull_from_pms",
    "reopen",
    "save_field",
    "sign_on_paper",
    "signer_options",
]
