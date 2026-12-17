"""Публичный интерфейс модуля sales (spec 0098, FOUNDATION §5.2, R-5) — копия канона
`modules/requests/api.py`.

Единственная точка входа в модуль снаружи: кабинет (#1513), подписчики и следующие задачи
блока импортируют ТОЛЬКО отсюда — остальные файлы модуля приватны (контракт import-linter).
Здесь нет логики, только контракт: сервисные функции, схемы границ, события и коды ошибок.
HTTP-маршрутов у модуля пока нет — раздел кабинета (#1513). Кабинет строит `SalesActor`
через `load_sales_actor(staff)`: без него заместитель действует только своими полномочиями.
"""

from __future__ import annotations

from hospitality.modules.sales.access import (
    ERR_SALES_AVAILABILITY_UNCHECKED,
    ERR_SALES_DUE_DATE_PAST,
    ERR_SALES_FORBIDDEN,
    ERR_SALES_INVALID_TRANSITION,
    ERR_SALES_NOT_FOUND,
    ERR_SALES_PRICE_NOT_APPROVED,
    ERR_SALES_ROLE_CLIENT,
    ERR_SALES_SETTING_MISSING,
)
from hospitality.modules.sales.assignment import (
    assign_inquiry_manager,
    list_handovers,
    list_unassigned,
    take_inquiry,
)
from hospitality.modules.sales.availability import mark_availability_checked
from hospitality.modules.sales.calculation import (
    comp_rooms_hint,
    compute_total,
    inquiry_total,
    set_inquiry_lines,
    suggest_rate,
)
from hospitality.modules.sales.client_models import ClientKind
from hospitality.modules.sales.client_schemas import (
    AgreementInput,
    AgreementRate,
    AgreementRead,
    ClientCreate,
    ClientRead,
    ClientUpdate,
    ContactInput,
    ContactRead,
    RequisitesInput,
    RequisitesRead,
)
from hospitality.modules.sales.clients import (
    add_agreement,
    add_contact,
    create_client,
    get_client,
    list_agreements,
    list_clients,
    list_contacts,
    update_client,
    update_contact,
)
from hospitality.modules.sales.events import (
    SalesInquiryCreated,
    SalesInquiryStatusChanged,
    SalesMilestoneMarked,
)
from hospitality.modules.sales.grouping import (
    counts_as_loss,
    find_similar_inquiries,
    keep_in_sales,
    link_same_group,
    list_same_group,
    mark_different_groups,
    same_group_losses,
    transfer_summary,
    transfer_to_booking,
)
from hospitality.modules.sales.lifecycle import change_inquiry_status, update_inquiry
from hospitality.modules.sales.link_card import get_link_card
from hospitality.modules.sales.milestones import mark_milestone, unmark_milestone
from hospitality.modules.sales.models import (
    InquiryKind,
    InquirySource,
    InquiryStatus,
    PaymentKind,
)
from hospitality.modules.sales.payments import add_payment, list_payments, mark_payment_paid
from hospitality.modules.sales.requisites import (
    get_client_requisites,
    set_client_requisites,
    verify_client_requisites,
)
from hospitality.modules.sales.schemas import (
    AvailabilityCheckRead,
    DeputyGrant,
    InquiryCreate,
    InquiryLineInput,
    InquiryLineRead,
    InquiryRead,
    InquiryTotal,
    InquiryUpdate,
    MilestoneMark,
    MilestoneRead,
    MonthAmount,
    PaymentCreate,
    PaymentRead,
    SalesActor,
    StatusChange,
)
from hospitality.modules.sales.service import (
    create_inquiry,
    derive_kind,
    get_inquiry,
    list_inquiries,
)
from hospitality.modules.sales.steps import (
    KINDS_BY_DEPARTMENT,
    MILESTONE_LABELS,
    STATUS_TRANSITIONS,
    STEPS_BY_KIND,
    MilestoneKey,
    next_step,
)
from hospitality.modules.sales.substitution import (
    end_substitution,
    list_substitutions,
    load_sales_actor,
    set_substitution,
)
from hospitality.modules.sales.work_schemas import (
    HandoverRead,
    LinkCard,
    SubstitutionCreate,
    SubstitutionRead,
    UnassignedRead,
)
from hospitality.platform.sales_access import (
    SalesAccess,
    SalesDepartment,
    SalesLevel,
    SalesPermission,
)

__all__ = [
    "ERR_SALES_AVAILABILITY_UNCHECKED",
    "ERR_SALES_DUE_DATE_PAST",
    "ERR_SALES_FORBIDDEN",
    "ERR_SALES_INVALID_TRANSITION",
    "ERR_SALES_NOT_FOUND",
    "ERR_SALES_PRICE_NOT_APPROVED",
    "ERR_SALES_ROLE_CLIENT",
    "ERR_SALES_SETTING_MISSING",
    "KINDS_BY_DEPARTMENT",
    "MILESTONE_LABELS",
    "STATUS_TRANSITIONS",
    "STEPS_BY_KIND",
    "AgreementInput",
    "AgreementRate",
    "AgreementRead",
    "AvailabilityCheckRead",
    "ClientCreate",
    "ClientKind",
    "ClientRead",
    "ClientUpdate",
    "ContactInput",
    "ContactRead",
    "DeputyGrant",
    "HandoverRead",
    "InquiryCreate",
    "InquiryKind",
    "InquiryLineInput",
    "InquiryLineRead",
    "InquiryRead",
    "InquirySource",
    "InquiryStatus",
    "InquiryTotal",
    "InquiryUpdate",
    "LinkCard",
    "MilestoneKey",
    "MilestoneMark",
    "MilestoneRead",
    "MonthAmount",
    "PaymentCreate",
    "PaymentKind",
    "PaymentRead",
    "RequisitesInput",
    "RequisitesRead",
    "SalesAccess",
    "SalesActor",
    "SalesDepartment",
    "SalesInquiryCreated",
    "SalesInquiryStatusChanged",
    "SalesLevel",
    "SalesMilestoneMarked",
    "SalesPermission",
    "StatusChange",
    "SubstitutionCreate",
    "SubstitutionRead",
    "UnassignedRead",
    "add_agreement",
    "add_contact",
    "add_payment",
    "assign_inquiry_manager",
    "change_inquiry_status",
    "comp_rooms_hint",
    "compute_total",
    "counts_as_loss",
    "create_client",
    "create_inquiry",
    "derive_kind",
    "end_substitution",
    "find_similar_inquiries",
    "get_client",
    "get_client_requisites",
    "get_inquiry",
    "get_link_card",
    "inquiry_total",
    "keep_in_sales",
    "link_same_group",
    "list_agreements",
    "list_clients",
    "list_contacts",
    "list_handovers",
    "list_inquiries",
    "list_payments",
    "list_same_group",
    "list_substitutions",
    "list_unassigned",
    "load_sales_actor",
    "mark_availability_checked",
    "mark_different_groups",
    "mark_milestone",
    "mark_payment_paid",
    "next_step",
    "same_group_losses",
    "set_client_requisites",
    "set_inquiry_lines",
    "set_substitution",
    "suggest_rate",
    "take_inquiry",
    "transfer_summary",
    "transfer_to_booking",
    "unmark_milestone",
    "update_client",
    "update_contact",
    "update_inquiry",
    "verify_client_requisites",
]
