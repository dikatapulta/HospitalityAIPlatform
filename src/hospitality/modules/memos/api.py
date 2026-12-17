"""Публичный интерфейс модуля memos (spec 0077 §6, §8, spec 0088, FOUNDATION §5.2, R-5) —
копия канона `modules/requests/api.py`.

Единственная точка входа в модуль снаружи: кабинет (`staff_portal`, PR 4 и 5б серии
#936) и ретеншн (`channels/common/retention.py`) импортируют ТОЛЬКО отсюда — остальные файлы
модуля приватны (контракт 5 import-linter). Здесь нет логики, только контракт.
Событий модуль не публикует: пуши участникам шлёт кабинет (PR 4).
"""

from __future__ import annotations

from hospitality.modules.memos.access import (
    ERR_MEMO_NO_SIGNATURE_SAMPLE,
    ERR_MEMO_NOT_FOUND,
    ERR_MEMO_WRONG_STATE,
    DemandParty,
    demand_refusal,
)
from hospitality.modules.memos.ack_schemas import AcknowledgementRead
from hospitality.modules.memos.acknowledging import (
    ACK_REMIND_INTERVAL,
    acknowledge,
    begin_acknowledgement,
    remind_acknowledgements,
)
from hospitality.modules.memos.archive import (
    ArchiveBuilder,
    AttachmentReader,
    begin_archive,
    complete_archive,
    is_archive_keeper,
    list_archive_months,
)
from hospitality.modules.memos.assignments import (
    AssignmentRead,
    AssignmentState,
    has_assignments,
    list_assignments,
)
from hospitality.modules.memos.attachment_schemas import (
    MAX_ATTACHMENTS,
    AttachedFile,
    MemoAttachmentRead,
)
from hospitality.modules.memos.attachments import attach_file, read_attachment, remove_attachment
from hospitality.modules.memos.deadline import explanation_due, is_working_day
from hospitality.modules.memos.demands import (
    begin_receipt,
    cancel_demand,
    confirm_receipt,
    create_demand,
    get_demand,
    list_demands,
    read_demand_photo,
)
from hospitality.modules.memos.deposit import ready_template as deposit_template
from hospitality.modules.memos.deposit_schemas import (
    DecideIntent,
    DepositCalc,
    DepositFields,
    DepositRecord,
)
from hospitality.modules.memos.deposit_schemas import calculate as calculate_deposit
from hospitality.modules.memos.digest import (
    WaitingDigest,
    digest_sent,
    mark_digest_sent,
    waiting_digest,
)
from hospitality.modules.memos.erased_staff import staff_held_by_memos
from hospitality.modules.memos.evidence_schemas import (
    DeviceEvidence,
    MemoEvidence,
    SignatureEvidence,
)
from hospitality.modules.memos.explanations import (
    create_explanation,
    create_supplement,
    update_explanation,
)
from hospitality.modules.memos.models import (
    DepositDecision,
    MemoKind,
    MemoStatus,
    SignatureResponse,
    SignatureRole,
)
from hospitality.modules.memos.questions import answer_question, ask_question
from hospitality.modules.memos.reading import get_memo, list_memos, memo_participants
from hospitality.modules.memos.reminding import MemoReminder, remind, same_hotel_day
from hospitality.modules.memos.retention import delete_expired_memos
from hospitality.modules.memos.revising import begin_revision, complete_revision
from hospitality.modules.memos.revision_schemas import (
    MAX_REVISION_ASSIGNEES,
    REVISION_NOTE_MAX_CHARS,
    MemoRevisionRead,
    RevisionAssignment,
    RevisionDraft,
    RevisionNoteInput,
    RevisionNoteRead,
    RevisionSaved,
    RevisionStepInput,
    RevisionStepRead,
    RevisionTaskRead,
)
from hospitality.modules.memos.revision_tasks import (
    add_revision_note,
    assign_revision,
    recall_revision,
    skip_revision,
)
from hospitality.modules.memos.samples import (
    current_signature_sample,
    revoke_signature_sample,
    set_signature_sample,
)
from hospitality.modules.memos.schemas import (
    BODY_MAX_CHARS,
    COMMENT_MAX_CHARS,
    MAX_ACKNOWLEDGERS,
    MAX_RECIPIENTS,
    TITLE_MAX_CHARS,
    ArchivedMemo,
    ArchiveExportDetail,
    ArchiveExportRead,
    ArchiveFile,
    ArchiveMonth,
    DemandCard,
    DemandExplanation,
    DemandState,
    DemandSummary,
    ExplanationDraftInput,
    ExplanationText,
    MemoBox,
    MemoCard,
    MemoDraftInput,
    MemoIntent,
    MemoParticipants,
    MemoSummary,
    MemoText,
    MonthArchive,
    PasskeyAnswer,
    PasswordAnswer,
    QuestionRead,
    RejectIntent,
    ReturnIntent,
    SendIntent,
    SignatureRead,
    SignatureSampleRead,
    SignatureStrokes,
    SignIntent,
    UnfinishedMemo,
    ViewRead,
)
from hospitality.modules.memos.selection import (
    begin_selection,
    complete_selection,
    list_selection_exports,
)
from hospitality.modules.memos.selection_schemas import (
    COMPLETED_STATUSES,
    FREE_FORM_TEMPLATE,
    MAX_SELECTION_ATTACHMENT_BYTES,
    ArchiveSelection,
)
from hospitality.modules.memos.service import (
    create_based_on,
    create_draft,
    update_draft,
    withdraw,
)
from hospitality.modules.memos.signing import begin_action, complete_action

__all__ = [
    "ACK_REMIND_INTERVAL",
    "BODY_MAX_CHARS",
    "COMMENT_MAX_CHARS",
    "COMPLETED_STATUSES",
    "FREE_FORM_TEMPLATE",
    "MAX_ATTACHMENTS",
    "ERR_MEMO_NOT_FOUND",
    "ERR_MEMO_NO_SIGNATURE_SAMPLE",
    "ERR_MEMO_WRONG_STATE",
    "MAX_ACKNOWLEDGERS",
    "MAX_RECIPIENTS",
    "MAX_SELECTION_ATTACHMENT_BYTES",
    "TITLE_MAX_CHARS",
    "AcknowledgementRead",
    "ArchiveBuilder",
    "ArchiveExportDetail",
    "ArchiveExportRead",
    "ArchiveFile",
    "ArchiveMonth",
    "ArchiveSelection",
    "ArchivedMemo",
    "AttachedFile",
    "AttachmentReader",
    "DecideIntent",
    "DemandCard",
    "DemandExplanation",
    "DemandParty",
    "DemandState",
    "DemandSummary",
    "DepositCalc",
    "DepositDecision",
    "DepositFields",
    "DepositRecord",
    "DeviceEvidence",
    "ExplanationDraftInput",
    "ExplanationText",
    "MemoBox",
    "MemoCard",
    "MemoAttachmentRead",
    "MemoDraftInput",
    "MemoEvidence",
    "MemoIntent",
    "MemoKind",
    "MemoParticipants",
    "MemoReminder",
    "MemoStatus",
    "MemoSummary",
    "MemoText",
    "MonthArchive",
    "PasskeyAnswer",
    "PasswordAnswer",
    "QuestionRead",
    "RejectIntent",
    "ReturnIntent",
    "SendIntent",
    "SignIntent",
    "SignatureEvidence",
    "SignatureRead",
    "SignatureResponse",
    "SignatureRole",
    "SignatureSampleRead",
    "SignatureStrokes",
    "UnfinishedMemo",
    "ViewRead",
    "acknowledge",
    "WaitingDigest",
    "answer_question",
    "ask_question",
    "attach_file",
    "begin_acknowledgement",
    "begin_action",
    "begin_archive",
    "begin_receipt",
    "begin_selection",
    "calculate_deposit",
    "cancel_demand",
    "complete_action",
    "complete_archive",
    "complete_selection",
    "confirm_receipt",
    "create_based_on",
    "create_demand",
    "create_draft",
    "create_explanation",
    "create_supplement",
    "current_signature_sample",
    "delete_expired_memos",
    "demand_refusal",
    "deposit_template",
    "digest_sent",
    "explanation_due",
    "get_demand",
    "get_memo",
    "is_working_day",
    "is_archive_keeper",
    "list_archive_months",
    "list_demands",
    "list_memos",
    "list_selection_exports",
    "mark_digest_sent",
    "memo_participants",
    "read_attachment",
    "read_demand_photo",
    "remind_acknowledgements",
    "remind",
    "remove_attachment",
    "revoke_signature_sample",
    "same_hotel_day",
    "set_signature_sample",
    "staff_held_by_memos",
    "update_draft",
    "update_explanation",
    "waiting_digest",
    "withdraw",
    "MAX_REVISION_ASSIGNEES",
    "REVISION_NOTE_MAX_CHARS",
    "MemoRevisionRead",
    "RevisionAssignment",
    "RevisionDraft",
    "RevisionNoteInput",
    "RevisionNoteRead",
    "RevisionSaved",
    "RevisionStepInput",
    "RevisionStepRead",
    "RevisionTaskRead",
    "add_revision_note",
    "assign_revision",
    "begin_revision",
    "complete_revision",
    "recall_revision",
    "skip_revision",
    "AssignmentRead",
    "AssignmentState",
    "has_assignments",
    "list_assignments",
]
