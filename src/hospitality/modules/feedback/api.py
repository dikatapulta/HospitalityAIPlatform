"""Публичный интерфейс модуля feedback (spec 0076 §4.2, spec 0119 §4, FOUNDATION §5.2, R-5) —
копия канона `modules/requests/api.py`.

Единственная точка входа в модуль снаружи: веб-чат (`channels/web`), ретеншн
(`channels/common/retention.py`), кабинет (`staff_portal/complaints.py`, `summary.py`), команда
`tools/complaints.py` импортируют ТОЛЬКО отсюда — остальные файлы модуля приватны
(контракт 5 import-linter). Здесь нет логики, только контракт.
"""

from __future__ import annotations

from hospitality.modules.feedback.complaint_access import (
    ERR_COMPLAINT_CARD_FAILED,
    ERR_COMPLAINT_DISABLED,
    ERR_COMPLAINT_FORM_BUSY,
    ERR_COMPLAINT_FORM_INVALID,
    ERR_COMPLAINT_NOT_APPLICABLE,
    ERR_COMPLAINT_NOT_FOUND,
    ERR_COMPLAINT_RATE_LIMITED,
    reads_complaints,
)
from hospitality.modules.feedback.complaint_dialog import (
    hidden_conversation_ids,
    question_after_outcome,
    questions_awaiting_answer,
)
from hospitality.modules.feedback.complaint_photos import (
    add_complaint_photos,
    complaint_for_photo,
    complaint_photo_ids,
)
from hospitality.modules.feedback.complaint_read import (
    complaints_of_cards,
    count_complaints,
    count_open_complaints,
    get_complaint,
    list_complaints,
    read_complaint_photo,
)
from hospitality.modules.feedback.complaint_report import month_report
from hospitality.modules.feedback.complaint_schemas import (
    COMPLAINT_CONTACT_MAX_CHARS,
    COMPLAINT_REPEAT_THRESHOLD,
    COMPLAINT_TEXT_MAX_CHARS,
    MAX_COMPLAINT_PHOTOS,
    ComplaintCancelReason,
    ComplaintCardRef,
    ComplaintCreate,
    ComplaintDayCount,
    ComplaintForPhoto,
    ComplaintMonthReport,
    ComplaintQuestion,
    ComplaintRead,
    ComplaintRef,
    ComplaintReportRow,
    ComplaintStaff,
    ComplaintState,
    ComplaintUpdate,
)
from hospitality.modules.feedback.complaint_translation import (
    save_translation,
    text_to_translate,
)
from hospitality.modules.feedback.complaint_upkeep import (
    clear_erased_staff_names,
    clear_expired_texts,
)
from hospitality.modules.feedback.complaint_work import (
    cancel_complaint,
    link_request,
    record_guest_answer,
    resolve_complaint,
    take_complaint,
    update_complaint,
)
from hospitality.modules.feedback.complaints import open_complaint
from hospitality.modules.feedback.events import ComplaintOpened, ComplaintResolved
from hospitality.modules.feedback.models import (
    COMPLAINT_CAUSE_LABELS,
    ComplaintAnswer,
    ComplaintCause,
    ComplaintSeverity,
    ComplaintSource,
    FeedbackRating,
)
from hospitality.modules.feedback.schemas import (
    COMMENT_MAX_CHARS,
    FeedbackCount,
    FeedbackRead,
    FeedbackState,
)
from hospitality.modules.feedback.service import (
    ERR_FEEDBACK_ALREADY_RATED,
    ERR_FEEDBACK_CARD_FAILED,
    ERR_FEEDBACK_COMMENT_NOT_APPLICABLE,
    ERR_FEEDBACK_DISABLED,
    ERR_FEEDBACK_NOT_RATEABLE,
    add_comment,
    clear_expired_comments,
    count_feedback,
    feedback_states,
    rate_request,
)
from hospitality.modules.feedback.severity import SERIOUS_CAUSES
from hospitality.modules.feedback.slots import ERR_FEEDBACK_BUSY

__all__ = [
    "COMMENT_MAX_CHARS",
    "COMPLAINT_CAUSE_LABELS",
    "COMPLAINT_CONTACT_MAX_CHARS",
    "COMPLAINT_REPEAT_THRESHOLD",
    "COMPLAINT_TEXT_MAX_CHARS",
    "ERR_COMPLAINT_CARD_FAILED",
    "ERR_COMPLAINT_DISABLED",
    "ERR_COMPLAINT_FORM_BUSY",
    "ERR_COMPLAINT_FORM_INVALID",
    "ERR_COMPLAINT_NOT_APPLICABLE",
    "ERR_COMPLAINT_NOT_FOUND",
    "ERR_COMPLAINT_RATE_LIMITED",
    "ERR_FEEDBACK_ALREADY_RATED",
    "ERR_FEEDBACK_BUSY",
    "ERR_FEEDBACK_CARD_FAILED",
    "ERR_FEEDBACK_COMMENT_NOT_APPLICABLE",
    "ERR_FEEDBACK_DISABLED",
    "ERR_FEEDBACK_NOT_RATEABLE",
    "MAX_COMPLAINT_PHOTOS",
    "SERIOUS_CAUSES",
    "ComplaintAnswer",
    "ComplaintCancelReason",
    "ComplaintCardRef",
    "ComplaintCause",
    "ComplaintCreate",
    "ComplaintDayCount",
    "ComplaintForPhoto",
    "ComplaintMonthReport",
    "ComplaintOpened",
    "ComplaintQuestion",
    "ComplaintRead",
    "ComplaintRef",
    "ComplaintReportRow",
    "ComplaintResolved",
    "ComplaintSeverity",
    "ComplaintSource",
    "ComplaintStaff",
    "ComplaintState",
    "ComplaintUpdate",
    "FeedbackCount",
    "FeedbackRating",
    "FeedbackRead",
    "FeedbackState",
    "add_comment",
    "add_complaint_photos",
    "cancel_complaint",
    "clear_erased_staff_names",
    "clear_expired_comments",
    "clear_expired_texts",
    "complaint_for_photo",
    "complaint_photo_ids",
    "complaints_of_cards",
    "count_complaints",
    "count_feedback",
    "count_open_complaints",
    "feedback_states",
    "get_complaint",
    "hidden_conversation_ids",
    "link_request",
    "list_complaints",
    "month_report",
    "open_complaint",
    "question_after_outcome",
    "questions_awaiting_answer",
    "rate_request",
    "read_complaint_photo",
    "reads_complaints",
    "record_guest_answer",
    "resolve_complaint",
    "save_translation",
    "take_complaint",
    "text_to_translate",
    "update_complaint",
]
