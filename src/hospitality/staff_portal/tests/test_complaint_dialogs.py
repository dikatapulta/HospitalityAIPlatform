"""«Диалоги» и дело о жалобе (spec 0119 §3, §5; issue #1939): диалог, где жалуются на сотрудника
или на ресепшен, ресепшену закрыт в каждой двери — список, лента, ссылка из заявки; в деле видны
и заявки гостя, которых к нему не привязали."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from httpx import AsyncClient

from hospitality.channels.common.store import (
    ensure_conversation,
    record_outbound_message,
    record_request_origin,
)
from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform.models import StaffRole
from hospitality.shared.config import get_settings
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal.tests.complaint_desk import (
    HOME,
    PAGE,
    QUEUE,
    SERVICE_KEY,
    complain,
    enter,
    open_desk,
)
from hospitality.staff_portal.tests.conftest import PortalHotel

DIALOGS = f"{HOME}/conversations"
Cause = feedback_api.ComplaintCause


@pytest.fixture(autouse=True)
def _dialogs_on() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ENABLE_STAFF_CONVERSATIONS", "true")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


async def _dialog(hotel: PortalHotel, text: str) -> uuid.UUID:
    """Веб-диалог гостя с одной репликой."""
    with tenant_context(hotel.tenant_id):
        conversation_id = await ensure_conversation("web", str(uuid.uuid4()))
        await record_outbound_message(conversation_id, text, "test", external_message_id=None)
    return conversation_id


async def _request(hotel: PortalHotel, conversation_id: uuid.UUID, summary: str) -> uuid.UUID:
    with tenant_context(hotel.tenant_id):
        category = next(c for c in await requests_api.list_categories() if c.key == "housekeeping")
        created = await requests_api.create_request(
            requests_api.ServiceRequestCreate(
                category_id=category.id,
                origin=requests_api.ServiceRequestOrigin.GUEST_CHAT,
                summary=summary,
            )
        )
        await record_request_origin(created.id, conversation_id)
    return created.id


async def test_dialog_with_a_complaint_about_staff_is_closed_to_reception(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    ids = await open_desk(portal_hotel)
    noise = await _dialog(portal_hotel, "реплика о шуме")
    rude = await _dialog(portal_hotel, "реплика о грубости")
    desk = await _dialog(portal_hotel, "реплика о стойке")
    await complain(portal_hotel, conversation_id=noise, cause=Cause.NOISE)
    await complain(portal_hotel, conversation_id=rude, cause=Cause.EMPLOYEE)
    await complain(
        portal_hotel, conversation_id=desk, cause=Cause.LONG_WAIT, category_id=ids["reception"]
    )
    await _request(portal_hotel, noise, "беруши")
    await _request(portal_hotel, rude, "полотенца")

    async def seen() -> tuple[list[str], list[int], list[str]]:
        listed = (await client.get(DIALOGS)).text
        queue = (await client.get(QUEUE)).text
        dialogs = {"noise": noise, "rude": rude, "desk": desk}
        return (
            [name for name, dialog in dialogs.items() if f"{DIALOGS}/{dialog}" in listed],
            [(await client.get(f"{DIALOGS}/{dialog}")).status_code for dialog in dialogs.values()],
            [name for name, dialog in dialogs.items() if f"{DIALOGS}/{dialog}" in queue],
        )

    await enter(client, portal_hotel, "reception")
    assert await seen() == (["noise"], [200, 404, 404], ["noise"])
    assert "реплика о грубости" not in (await client.get(DIALOGS)).text
    await enter(client, portal_hotel, role=StaffRole.MANAGER)
    assert await seen() == (["noise", "rude", "desk"], [200, 200, 200], ["noise", "rude"])


async def test_case_still_opens_its_dialog_to_the_complaints_service(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await open_desk(portal_hotel)
    rude = await _dialog(portal_hotel, "реплика о грубости")
    case = await complain(portal_hotel, conversation_id=rude)
    await enter(client, portal_hotel, SERVICE_KEY)

    response = await client.get(f"{PAGE}/{case.id}/conversation")

    assert response.status_code == 200
    assert "реплика о грубости" in response.text


async def test_case_shows_other_requests_of_the_guest_apart(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Полотенца рядом с жалобой на кондиционер — не «заявка есть», но ответственный их видит."""
    await open_desk(portal_hotel)
    dialog = await _dialog(portal_hotel, "привет")
    case = await complain(portal_hotel, conversation_id=dialog, cause=Cause.BREAKAGE)
    await _request(portal_hotel, dialog, "принести полотенца")
    await enter(client, portal_hotel, SERVICE_KEY)

    before = (await client.get(f"{PAGE}/{case.id}")).text
    repair = await _request(portal_hotel, dialog, "починить кондиционер")
    with tenant_context(portal_hotel.tenant_id):
        await feedback_api.link_request(case.id, repair)
    after = (await client.get(f"{PAGE}/{case.id}")).text

    assert "К этой жалобе заявок нет." in before
    assert before.index("Другие заявки гостя") < before.index("принести полотенца")
    assert "К этой жалобе заявок нет." not in after
    assert (
        after.index("починить кондиционер")
        < after.index("Другие заявки гостя")
        < after.index("принести полотенца")
    )
