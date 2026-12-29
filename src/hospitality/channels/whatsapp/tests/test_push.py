"""Итог заявки гостю, молчащему в WhatsApp: окно, шаблон, «не ушло» службе (spec 0102 §4.2–4.4)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from hospitality.channels.common.consent import CONSENT_VERSION
from hospitality.channels.common.guest_push import (
    GuestNoticeKind,
    UndeliveredReason,
    unregister_guest_push,
)
from hospitality.channels.common.models import Message
from hospitality.channels.common.store import (
    ensure_conversation,
    record_consent,
    record_request_origin,
)
from hospitality.channels.common.undelivered import list_unresolved
from hospitality.channels.telegram import guest_delivery
from hospitality.channels.telegram.notifications import notify_guest_on_request_closed
from hospitality.channels.telegram.reopen_notice import notify_guest_on_request_reopened
from hospitality.channels.telegram.tests.conftest import RecordingSender
from hospitality.channels.whatsapp import push as whatsapp_push
from hospitality.channels.whatsapp.client import WhatsAppApiError
from hospitality.channels.whatsapp.models import WhatsAppSentMessage
from hospitality.channels.whatsapp.normalize import CHANNEL, chat_key, message_ref
from hospitality.channels.whatsapp.push import summary_parameter, template_language, window_open
from hospitality.channels.whatsapp.store import (
    SentCounts,
    apply_status,
    remember_contact,
    sent_counts_since,
)
from hospitality.channels.whatsapp.tests.conftest import (
    CHAT_KEY_SECRET,
    GUEST_WA_ID,
    RecordingWhatsAppSender,
    enable_whatsapp,
    sent_wamid,
    window_closed_error,
)
from hospitality.channels.whatsapp.usage import month_start, usage_line
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import (
    WHATSAPP_TEMPLATE_KINDS,
    HotelProfile,
    TenantConfig,
    WhatsAppTemplate,
    store_tenant_config,
)
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.tenancy import tenant_context

Status = requests_api.RequestStatus
STAFF_CHAT = "staff-default"
CHAT = chat_key(GUEST_WA_ID, CHAT_KEY_SECRET)
TEMPLATES = {"request_done": WhatsAppTemplate(name="request_done", languages=("en", "ru"))}


class Stand:
    def __init__(self, tenant_id: uuid.UUID, guest: RecordingWhatsAppSender) -> None:
        self.tenant_id = tenant_id
        self.guest = guest
        self.staff = RecordingSender()


@pytest.fixture
async def stand(demo_tenant: uuid.UUID, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Stand]:
    enable_whatsapp(monkeypatch, TELEGRAM_STAFF_CHAT_ID=STAFF_CHAT)
    guest = RecordingWhatsAppSender()
    whatsapp_push.register(sender=guest)
    yield Stand(demo_tenant, guest)
    unregister_guest_push(CHANNEL)


async def _configure(tenant_id: uuid.UUID, templates: dict[str, WhatsAppTemplate]) -> None:
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                whatsapp_templates=templates,
            ),
        )


async def _done_request(stand: Stand, *, last_inbound_at: datetime) -> uuid.UUID:
    """Заявка гостя WhatsApp, выполненная «Готово»; гость писал в `last_inbound_at`."""
    with tenant_context(stand.tenant_id):
        category = await requests_api.create_category(
            requests_api.RequestCategoryCreate(key="housekeeping", name="Уборка")
        )
        request = await requests_api.create_request(
            requests_api.ServiceRequestCreate(
                category_id=category.id,
                origin=requests_api.ServiceRequestOrigin.GUEST_CHAT,
                summary="Принести 2 полотенца",
                room_number="807",
            )
        )
        conversation_id = await ensure_conversation(CHANNEL, CHAT)
        await record_consent(conversation_id, CONSENT_VERSION)
        await remember_contact(conversation_id, GUEST_WA_ID, last_inbound_at, language="ru")
        await record_request_origin(request.id, conversation_id)
        await requests_api.change_request_status(request.id, Status.IN_PROGRESS)
        await requests_api.change_request_status(request.id, Status.DONE)
    return request.id


def _done(request_id: uuid.UUID) -> requests_api.RequestStatusChanged:
    return requests_api.RequestStatusChanged(
        request_id=request_id, old_status=Status.IN_PROGRESS, new_status=Status.DONE
    )


async def _notify(stand: Stand, request_id: uuid.UUID) -> None:
    with tenant_context(stand.tenant_id):
        await notify_guest_on_request_closed(_done(request_id), sender=stand.staff)


async def _guest_history(tenant_id: uuid.UUID) -> list[str]:
    with tenant_context(tenant_id):
        async with session_scope() as session:
            conversation_id = await ensure_conversation(CHANNEL, CHAT)
            rows = await session.scalars(
                select(Message.text).where(Message.conversation_id == conversation_id)
            )
            return [text or "" for text in rows]


async def test_open_window_sends_text(stand: Stand) -> None:
    await _configure(stand.tenant_id, {})
    request_id = await _done_request(stand, last_inbound_at=utc_now() - timedelta(hours=2))
    await _notify(stand, request_id)
    ((to, text),) = stand.guest.texts
    assert to == GUEST_WA_ID and "выполнена" in text
    assert stand.staff.sent == []
    assert await _guest_history(stand.tenant_id) == [text]


async def test_closed_window_sends_template_in_guest_language(stand: Stand) -> None:
    await _configure(stand.tenant_id, TEMPLATES)
    request_id = await _done_request(stand, last_inbound_at=utc_now() - timedelta(hours=30))
    await _notify(stand, request_id)
    assert stand.guest.texts == []
    assert stand.guest.templates == [(GUEST_WA_ID, "request_done", "ru", ["Принести 2 полотенца"])]
    with tenant_context(stand.tenant_id):
        async with session_scope() as session:
            row = await session.scalar(select(WhatsAppSentMessage))
    assert row is not None and row.message_type == "template"


async def test_meta_window_refusal_falls_back_to_template(stand: Stand) -> None:
    await _configure(stand.tenant_id, TEMPLATES)
    stand.guest.fail_text_with = window_closed_error()
    request_id = await _done_request(stand, last_inbound_at=utc_now() - timedelta(hours=1))
    await _notify(stand, request_id)
    assert [name for _, name, _, _ in stand.guest.templates] == ["request_done"]


async def test_closed_window_without_template_warns_staff_once(stand: Stand) -> None:
    await _configure(stand.tenant_id, {})
    request_id = await _done_request(stand, last_inbound_at=utc_now() - timedelta(hours=30))
    await _notify(stand, request_id)
    await _notify(stand, request_id)  # повтор доставки события

    assert stand.guest.texts == [] and stand.guest.templates == []
    ((chat_id, warning),) = stand.staff.sent
    assert chat_id == STAFF_CHAT
    assert warning.startswith("⚠️ WhatsApp: гостю комн. 807 не ушло сообщение о заявке")
    assert "он не писал больше суток, а шаблона для такого сообщения у отеля нет." in warning
    assert "позвоните в номер" in warning
    # История — то, что гость видел: итога в ней нет, и поправку слать не о чем.
    assert await _guest_history(stand.tenant_id) == []
    with tenant_context(stand.tenant_id):
        await requests_api.reopen_request(request_id)
        await notify_guest_on_request_reopened(
            requests_api.RequestStatusChanged(
                request_id=request_id, old_status=Status.DONE, new_status=Status.IN_PROGRESS
            ),
            sender=stand.staff,
        )
    assert len(stand.staff.sent) == 1 and stand.guest.texts == []


async def test_disabled_channel_reports_unavailable_to_staff(
    stand: Stand, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _configure(stand.tenant_id, TEMPLATES)
    request_id = await _done_request(stand, last_inbound_at=utc_now() - timedelta(hours=1))
    enable_whatsapp(monkeypatch, ENABLE_WHATSAPP="false", TELEGRAM_STAFF_CHAT_ID=STAFF_CHAT)
    await _notify(stand, request_id)
    assert stand.guest.texts == []
    ((_, warning),) = stand.staff.sent
    assert "канал сейчас не может его отправить." in warning


async def test_daily_ceiling_reports_unavailable_to_staff(
    stand: Stand, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _configure(stand.tenant_id, TEMPLATES)
    request_id = await _done_request(stand, last_inbound_at=utc_now() - timedelta(hours=1))

    async def ceiling_reached(chat_id: str) -> bool:
        return False

    monkeypatch.setattr(whatsapp_push, "within_daily_ceiling", ceiling_reached)
    await _notify(stand, request_id)
    assert stand.guest.texts == [] and stand.guest.templates == []
    ((_, warning),) = stand.staff.sent
    assert "канал сейчас не может его отправить." in warning
    assert await _guest_history(stand.tenant_id) == []


async def test_template_rejected_by_meta_warns_staff_instead_of_retrying(stand: Stand) -> None:
    await _configure(stand.tenant_id, TEMPLATES)
    stand.guest.fail_with = WhatsAppApiError(
        status_code=404, meta_code=132001, title="Template name does not exist in the translation"
    )
    request_id = await _done_request(stand, last_inbound_at=utc_now() - timedelta(hours=30))
    await _notify(stand, request_id)
    ((_, warning),) = stand.staff.sent
    assert "канал сейчас не может его отправить." in warning
    assert await _guest_history(stand.tenant_id) == []


async def test_hotel_without_staff_chat_gets_cabinet_plaque_until_guest_hears(
    stand: Stand, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Чата службы в Telegram нет (#1571): «не ушло» — строкой для плашки кабинета, одной
    на итог; дошедший до гостя следующий итог той же заявки плашку снимает."""
    enable_whatsapp(monkeypatch, TELEGRAM_STAFF_CHAT_ID="")
    await _configure(stand.tenant_id, {})
    request_id = await _done_request(stand, last_inbound_at=utc_now() - timedelta(hours=30))
    await _notify(stand, request_id)
    await _notify(stand, request_id)  # повтор доставки события
    assert stand.staff.sent == [] and stand.guest.texts == []
    with tenant_context(stand.tenant_id):
        (notice,) = await list_unresolved()
        assert (notice.request_id, notice.kind, notice.reason) == (
            request_id,
            GuestNoticeKind.REQUEST_DONE,
            UndeliveredReason.NO_TEMPLATE,
        )
        # Вернули в работу (поправки нет — итога гость не видел), гость написал, выполнили
        # снова: окно открыто, второй итог уходит текстом.
        await requests_api.reopen_request(request_id)
        conversation_id = await ensure_conversation(CHANNEL, CHAT)
        await remember_contact(conversation_id, GUEST_WA_ID, utc_now(), language="ru")
        await requests_api.change_request_status(request_id, Status.DONE)
    await _notify(stand, request_id)
    with tenant_context(stand.tenant_id):
        assert await list_unresolved() == []
    assert len(stand.guest.texts) == 1 and stand.staff.sent == []


async def test_plaque_resolve_failure_does_not_resend_delivered_notice(
    stand: Stand, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Итог дошёл, а снятие плашек упало: итог записан в историю, повтор события второй
    раз гостю его не шлёт (#1689, находка pr1635-resolve-before-history)."""

    async def broken_resolve(request_id: uuid.UUID) -> bool:
        raise RuntimeError("db down")

    monkeypatch.setattr(guest_delivery, "resolve_request", broken_resolve)
    await _configure(stand.tenant_id, {})
    request_id = await _done_request(stand, last_inbound_at=utc_now() - timedelta(hours=1))
    await _notify(stand, request_id)
    await _notify(stand, request_id)  # повтор доставки события
    assert len(stand.guest.texts) == 1
    assert len(await _guest_history(stand.tenant_id)) == 1


@pytest.mark.parametrize(
    "error",
    [
        WhatsAppApiError(status_code=503, meta_code=2, title="Service temporarily unavailable"),
        WhatsAppApiError(status_code=400, meta_code=131056, title="Pair rate limit hit"),
    ],
)
async def test_transient_meta_failure_is_left_to_retry(
    stand: Stand, error: WhatsAppApiError
) -> None:
    await _configure(stand.tenant_id, TEMPLATES)
    stand.guest.fail_with = error
    request_id = await _done_request(stand, last_inbound_at=utc_now() - timedelta(hours=1))
    with pytest.raises(WhatsAppApiError):
        await _notify(stand, request_id)
    assert stand.staff.sent == []


async def test_statuses_fill_the_counter(stand: Stand) -> None:
    await _configure(stand.tenant_id, TEMPLATES)
    request_id = await _done_request(stand, last_inbound_at=utc_now() - timedelta(hours=30))
    await _notify(stand, request_id)
    with tenant_context(stand.tenant_id):
        sent = message_ref(sent_wamid(1))
        assert await apply_status(sent, "sent", billable=True, pricing_category="utility")
        assert await apply_status(sent, "delivered", billable=None, pricing_category=None)
        assert not await apply_status(sent_wamid(1), "sent", billable=True, pricing_category=None)
        counts = await sent_counts_since(month_start(utc_now()))
    assert counts == SentCounts(sent=1, billable=1, billable_templates=1)
    assert usage_line(counts) == (
        "💬 WhatsApp с начала месяца: отправлено 1, платных по Meta 1, из них шаблонов 1."
    )


def test_window_has_ten_minute_margin() -> None:
    now = datetime(2026, 12, 16, 12, tzinfo=UTC)
    assert window_open(now - timedelta(hours=23, minutes=49), now)
    assert not window_open(now - timedelta(hours=23, minutes=51), now)


def test_template_language_prefers_guest_then_falls_back_to_first() -> None:
    template = WhatsAppTemplate(name="t", languages=("kk", "en_US"))
    assert template_language(template, "en", None) == "en_US"
    assert template_language(template, "ru", "kk") == "kk"
    assert template_language(template, "ru", None) == "kk"


def test_summary_parameter_is_one_line_and_bounded() -> None:
    assert summary_parameter("два\n\nполотенца\t ") == "два полотенца"
    assert len(summary_parameter("x" * 500)) == 200


def test_template_kinds_match_notice_kinds() -> None:
    assert {kind.value for kind in GuestNoticeKind} == WHATSAPP_TEMPLATE_KINDS


def test_unknown_template_kind_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown whatsapp template kinds"):
        TenantConfig(
            profile=HotelProfile(city="Almaty", country_code="KZ"),
            timezone="Asia/Almaty",
            default_language="ru",
            whatsapp_templates={"request_dne": WhatsAppTemplate(name="x", languages=("ru",))},
        )
