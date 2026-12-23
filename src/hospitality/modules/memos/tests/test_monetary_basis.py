"""Вложение-основание (spec 0077 §5.2, #1593): «Денежная записка» и «Возврат депозита» без
файла не отправляются, пока у отеля включён приём вложений; без приёма — как раньше.
Файл, убранный между шагами подтверждения, — тоже отказ; «на основе» переносит отметку."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable

import pytest

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.tests.conftest import Hotel, act, configure, draft
from hospitality.modules.memos.tests.test_attachments import PDF
from hospitality.modules.memos.tests.test_deposit_refund import TIERS
from hospitality.modules.memos.tests.test_deposit_refund import _draft as deposit_draft
from hospitality.platform.memo_deposit_config import DepositRefundTemplate
from hospitality.platform.staff_confirm import ConfirmationRequest
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.tenancy import tenant_context
from tests.test_staff_auth import PASSWORD

SEND = memos_api.SendIntent()
Status = memos_api.MemoStatus


async def _refusal(call: Awaitable[object]) -> tuple[str, str, str]:
    with pytest.raises(AppError) as error:
        await call
    detail = (error.value.details or [{}])[0]
    return error.value.code, str(detail["field"]), str(detail["reason"])


async def _monetary_draft(hotel: Hotel) -> uuid.UUID:
    marked = draft(hotel).model_copy(update={"monetary": True})
    with tenant_context(hotel.tenant_id):
        return await memos_api.create_draft(hotel.author, marked)


async def _attach(hotel: Hotel, memo_id: uuid.UUID) -> uuid.UUID:
    with tenant_context(hotel.tenant_id):
        return (await memos_api.attach_file(hotel.author, memo_id, PDF, "акт_сверки.pdf")).id


async def _begin_send(hotel: Hotel, memo_id: uuid.UUID) -> ConfirmationRequest:
    with tenant_context(hotel.tenant_id):
        return await memos_api.begin_action(hotel.author, memo_id, SEND)


BASIS_REQUIRED = (VALIDATION_ERROR_CODE, "attachments", "basis_required")


async def test_monetary_memo_needs_a_file_while_attachments_are_on(hotel: Hotel) -> None:
    await configure(hotel.tenant_id, memo_attachments_enabled=True)
    memo_id = await _monetary_draft(hotel)
    with tenant_context(hotel.tenant_id):
        assert (await memos_api.get_memo(hotel.author, memo_id)).monetary is True
    assert await _refusal(_begin_send(hotel, memo_id)) == BASIS_REQUIRED

    await _attach(hotel, memo_id)
    assert await act(hotel, hotel.author, memo_id, SEND, device=hotel.author_device) is (
        Status.SIGNING
    )
    # Без отметки записка уходит без файла, как раньше.
    with tenant_context(hotel.tenant_id):
        plain = await memos_api.create_draft(hotel.author, draft(hotel))
    assert await act(hotel, hotel.author, plain, SEND, device=hotel.author_device) is (
        Status.SIGNING
    )


async def test_without_attachments_the_mark_does_not_block_sending(hotel: Hotel) -> None:
    """На копии отеля вложения выключены — записку на возврат иначе не отправить вовсе."""
    memo_id = await _monetary_draft(hotel)
    assert await act(hotel, hotel.author, memo_id, SEND, device=hotel.author_device) is (
        Status.SIGNING
    )


async def test_file_removed_between_confirmation_steps_is_refused(hotel: Hotel) -> None:
    await configure(hotel.tenant_id, memo_attachments_enabled=True)
    memo_id = await _monetary_draft(hotel)
    attachment_id = await _attach(hotel, memo_id)
    request = await _begin_send(hotel, memo_id)
    with tenant_context(hotel.tenant_id):
        await memos_api.remove_attachment(hotel.author, memo_id, attachment_id)
        answer = memos_api.PasswordAnswer(
            challenge_id=request.challenge_id, password=PASSWORD, client_ip="ip-memos"
        )
        complete = memos_api.complete_action(hotel.author, memo_id, SEND, answer)
        assert await _refusal(complete) == BASIS_REQUIRED
        assert (await memos_api.get_memo(hotel.author, memo_id)).status is Status.DRAFT


async def test_deposit_refund_always_needs_a_file(hotel: Hotel) -> None:
    template = DepositRefundTemplate(
        tiers=TIERS,
        check_ids=(hotel.signer_a.user_id,),
        decider_id=hotel.boss.user_id,
        execute_ids=(hotel.signer_a.user_id,),
    )
    await configure(
        hotel.tenant_id,
        memo_attachments_enabled=True,
        memo_deposit_refund_enabled=True,
        memo_deposit_refund=template,
    )
    with tenant_context(hotel.tenant_id):
        memo_id = await memos_api.create_draft(hotel.author, deposit_draft())
    assert await _refusal(_begin_send(hotel, memo_id)) == BASIS_REQUIRED
    await _attach(hotel, memo_id)
    assert await act(hotel, hotel.author, memo_id, SEND, device=hotel.author_device) is (
        Status.SIGNING
    )


async def test_based_on_keeps_the_mark(hotel: Hotel) -> None:
    await configure(hotel.tenant_id, memo_attachments_enabled=True)
    memo_id = await _monetary_draft(hotel)
    await _attach(hotel, memo_id)
    await act(hotel, hotel.author, memo_id, SEND, device=hotel.author_device)
    back = memos_api.ReturnIntent(comment="Приложите и письмо заказчика.")
    await act(hotel, hotel.signer_a, memo_id, back)
    with tenant_context(hotel.tenant_id):
        copy_id = (await memos_api.create_based_on(hotel.author, memo_id)).id
        copy = await memos_api.get_memo(hotel.author, copy_id)
    assert copy.monetary is True and len(copy.attachments) == 1
