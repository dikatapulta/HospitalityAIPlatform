"""Доработка обычной записки в тестах (spec 0095 §5.2, #1957): отель с флагом и вложениями, новая
редакция, поручение цепочкой и подтверждение утверждающего — окном подтверждения целиком."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable

import pytest

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.tests.conftest import BODY, IP, TITLE, Hotel, act, configure, draft
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_confirm import ConfirmationRequest
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context
from tests.passkey_authenticator import SoftAuthenticator
from tests.test_staff_auth import PASSWORD

PDF = b"%PDF-1.4\n% invoice: 40 towels\n"
NEW_PDF = b"%PDF-1.4\n% invoice: 42 towels\n"
EDITED = "Прошу закупить: 42 банных полотенца. Для чего: замена износившихся."

Answer = memos_api.PasskeyAnswer | memos_api.PasswordAnswer


async def set_up(hotel: Hotel, *approvers: StaffContext, **fields: object) -> None:
    await configure(
        hotel.tenant_id,
        **{
            "memo_revisions_enabled": True,
            "memo_attachments_enabled": True,
            "memo_approver_ids": [staff.user_id for staff in approvers],
            **fields,
        },
    )


async def sent_with_file(hotel: Hotel, data: bytes = PDF, name: str = "Счёт.pdf") -> uuid.UUID:
    """Записка трёх этапов с одним вложением, отправленная автором."""
    with tenant_context(hotel.tenant_id):
        memo_id = await memos_api.create_draft(hotel.author, draft(hotel))
        await memos_api.attach_file(hotel.author, memo_id, data, name)
    await act(hotel, hotel.author, memo_id, memos_api.SendIntent(), device=hotel.author_device)
    return memo_id


async def _confirmed[T](
    hotel: Hotel,
    begin: Callable[[], Awaitable[ConfirmationRequest]],
    complete: Callable[[Answer], Awaitable[T]],
    device: SoftAuthenticator | None,
) -> T:
    with tenant_context(hotel.tenant_id):
        request = await begin()
        if device is None:
            return await complete(
                memos_api.PasswordAnswer(
                    challenge_id=request.challenge_id, password=PASSWORD, client_ip=IP
                )
            )
        return await complete(
            memos_api.PasskeyAnswer(
                challenge_id=request.challenge_id, credential_json=device.sign(request.options_json)
            )
        )


def edit(base: int = 1, **changes: object) -> memos_api.RevisionDraft:
    """Правка: по умолчанию — только текст; заголовок и вложения прежние."""
    return memos_api.RevisionDraft.model_validate(
        {"base_revision": base, "body": EDITED, **changes}
    )


async def revise(
    hotel: Hotel,
    staff: StaffContext,
    memo_id: uuid.UUID,
    revision: memos_api.RevisionDraft | None = None,
    *,
    device: SoftAuthenticator | None = None,
) -> memos_api.RevisionSaved:
    changed = revision or edit()
    return await _confirmed(
        hotel,
        lambda: memos_api.begin_revision(staff, memo_id, changed),
        lambda answer: memos_api.complete_revision(staff, memo_id, changed, answer),
        device,
    )


async def approve(
    hotel: Hotel,
    staff: StaffContext,
    memo_id: uuid.UUID,
    revision: int,
    *,
    device: SoftAuthenticator | None = None,
) -> memos_api.MemoStatus:
    return await _confirmed(
        hotel,
        lambda: memos_api.begin_revision_approval(staff, memo_id, revision),
        lambda answer: memos_api.complete_revision_approval(staff, memo_id, revision, answer),
        device,
    )


async def assign(
    hotel: Hotel, staff: StaffContext, memo_id: uuid.UUID, *people: StaffContext
) -> None:
    steps = tuple(
        memos_api.RevisionStepInput(user_id=person.user_id, note="Поправьте сумму и счёт")
        for person in people
    )
    with tenant_context(hotel.tenant_id):
        await memos_api.assign_revision(staff, memo_id, memos_api.RevisionAssignment(steps=steps))


async def stage_file(
    hotel: Hotel,
    staff: StaffContext,
    memo_id: uuid.UUID,
    data: bytes = NEW_PDF,
    name: str = "2.pdf",
) -> uuid.UUID:
    with tenant_context(hotel.tenant_id):
        return (await memos_api.attach_revision_file(staff, memo_id, data, name)).id


async def sign(
    hotel: Hotel,
    staff: StaffContext,
    memo_id: uuid.UUID,
    revision: int,
    *,
    device: SoftAuthenticator | None = None,
) -> memos_api.MemoStatus:
    return await act(hotel, staff, memo_id, memos_api.SignIntent(revision=revision), device=device)


async def card(hotel: Hotel, staff: StaffContext, memo_id: uuid.UUID) -> memos_api.MemoCard:
    with tenant_context(hotel.tenant_id):
        return await memos_api.get_memo(staff, memo_id)


async def waiting(hotel: Hotel, staff: StaffContext) -> dict[uuid.UUID, memos_api.MemoSummary]:
    with tenant_context(hotel.tenant_id):
        rows = await memos_api.list_memos(staff, memos_api.MemoBox.WAITING)
    return {row.id: row for row in rows}


async def refusal(hotel: Hotel, call: Awaitable[object]) -> tuple[str, str | None]:
    """Код отказа и причина (у отказа без подробностей — None)."""
    with tenant_context(hotel.tenant_id), pytest.raises(AppError) as error:
        await call
    details = error.value.details or [{}]
    return error.value.code, details[0].get("reason")


__all__ = ["BODY", "TITLE"]
