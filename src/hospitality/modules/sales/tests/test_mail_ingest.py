"""Приём писем из ящиков отделов: разбор по цепочке и известному контакту, «Входящие без
запроса», повторы пачки, вложения с антивирусом, молчание ящика (spec 0098 §7, spec 0100 §3)."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import func, select, update

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.mail_models import SalesMailboxState, SalesMessage
from hospitality.modules.sales.tests.conftest import (
    EVENTS_MAILBOX,
    ROOMS_MAILBOX,
    Hotel,
    MailboxJournal,
    ScannerControl,
    configure,
    create,
    letter,
    make_hotel,
    rooms_inquiry,
)
from hospitality.platform.files import UploadedFile
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.ports.mailbox import MailAttachment
from hospitality.shared.tenancy import tenant_context

PDF = b"%PDF-1.4\nconference programme\n"
CLIENT = "client@company.test"
# Тестовый «вирус» EICAR — его видит любой антивирус и Fake-адаптер (spec 0075).
EICAR_TEST_FILE = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$" + b"EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"


async def _client(
    hotel: Hotel, email: str = CLIENT, name: str = "ТОО Ромашка"
) -> tuple[sales_api.ClientRead, sales_api.ContactRead]:
    with tenant_context(hotel.tenant_id):
        client = await sales_api.create_client(
            hotel.rooms,
            sales_api.ClientCreate(
                kind=sales_api.ClientKind.COMPANY,
                name=name,
                manager_user_id=hotel.rooms.user_id,
            ),
        )
        contact = await sales_api.add_contact(
            hotel.rooms, client.id, sales_api.ContactInput(full_name="Айгерим", email=email)
        )
    return client, contact


async def _sync(hotel: Hotel) -> int:
    return await sales_api.sync_mailboxes()


async def _inbox(hotel: Hotel) -> list[sales_api.MessageRead]:
    with tenant_context(hotel.tenant_id):
        return await sales_api.list_inbox(hotel.rooms_head)


async def test_unknown_sender_goes_to_inbox_and_repeat_pass_stores_nothing(
    mail_hotel: Hotel, fake_mailbox: MailboxJournal
) -> None:
    for number in range(3):
        fake_mailbox.deliver(mail_hotel.tenant_id, ROOMS_MAILBOX, letter(f"m{number}"))
    assert await _sync(mail_hotel) == 3  # две пачки по два письма за проход
    assert await _sync(mail_hotel) == 0
    inbox = await _inbox(mail_hotel)
    assert len(inbox) == 3
    assert {item.subject for item in inbox} == {"Группа на конференцию"}
    assert all(item.inquiry_id is None and item.from_address == CLIENT for item in inbox)
    with tenant_context(mail_hotel.tenant_id):
        async with session_scope() as session:
            stored = await session.scalar(select(SalesMessage).limit(1))
            state = await session.scalar(
                select(SalesMailboxState).where(SalesMailboxState.mailbox == ROOMS_MAILBOX)
            )
    assert stored is not None and stored.subject_ciphertext is not None
    assert "конференцию".encode() not in stored.subject_ciphertext  # тема зашифрована
    assert state is not None and state.cursor == "3" and state.last_synced_at is not None


async def test_known_contact_without_open_inquiry_gets_new_inquiry(
    mail_hotel: Hotel, fake_mailbox: MailboxJournal
) -> None:
    client, contact = await _client(mail_hotel, email=" Client@Company.TEST")
    fake_mailbox.deliver(mail_hotel.tenant_id, ROOMS_MAILBOX, letter("new"))
    assert await _sync(mail_hotel) == 1
    with tenant_context(mail_hotel.tenant_id):
        inquiries = await sales_api.list_inquiries(mail_hotel.rooms_head)
        assert len(inquiries) == 1
        inquiry = await sales_api.get_inquiry(mail_hotel.rooms, inquiries[0].id)
        mail = await sales_api.inquiry_mail(mail_hotel.rooms, inquiry.id)
    assert inquiry.source is sales_api.InquirySource.MAIL
    assert inquiry.summary == "Группа на конференцию"
    assert (inquiry.client_id, inquiry.contact_id) == (client.id, contact.id)
    assert inquiry.manager_user_id == mail_hotel.rooms.user_id  # ведёт менеджер клиента
    assert [m.text for m in mail.messages] == ["Нужно 20 номеров на 3 ночи"]
    assert mail.mailbox is not None and mail.mailbox.address == ROOMS_MAILBOX
    assert await _inbox(mail_hotel) == []


async def test_known_contact_one_open_inquiry_files_there_many_go_to_inbox(
    mail_hotel: Hotel, fake_mailbox: MailboxJournal
) -> None:
    client, _ = await _client(mail_hotel)
    first = await create(mail_hotel, rooms_inquiry(20, client_id=client.id))
    fake_mailbox.deliver(mail_hotel.tenant_id, ROOMS_MAILBOX, letter("one"))
    await _sync(mail_hotel)
    with tenant_context(mail_hotel.tenant_id):
        assert len((await sales_api.inquiry_mail(mail_hotel.rooms, first.id)).messages) == 1
    await create(mail_hotel, rooms_inquiry(30, client_id=client.id))
    fake_mailbox.deliver(mail_hotel.tenant_id, ROOMS_MAILBOX, letter("two"))
    await _sync(mail_hotel)
    assert [m.inquiry_id for m in await _inbox(mail_hotel)] == [
        None
    ]  # какой из двух — решит человек


async def test_contact_address_shared_by_two_clients_goes_to_inbox(
    mail_hotel: Hotel, fake_mailbox: MailboxJournal
) -> None:
    await _client(mail_hotel)
    await _client(mail_hotel, name="ТОО Лютик")
    fake_mailbox.deliver(mail_hotel.tenant_id, ROOMS_MAILBOX, letter("shared"))
    await _sync(mail_hotel)
    assert len(await _inbox(mail_hotel)) == 1
    with tenant_context(mail_hotel.tenant_id):
        assert await sales_api.list_inquiries(mail_hotel.rooms_head) == []


async def test_reply_in_thread_follows_the_thread(
    mail_hotel: Hotel, fake_mailbox: MailboxJournal
) -> None:
    fake_mailbox.deliver(mail_hotel.tenant_id, ROOMS_MAILBOX, letter("start", sender="x@y.test"))
    await _sync(mail_hotel)
    [first] = await _inbox(mail_hotel)
    with tenant_context(mail_hotel.tenant_id):
        filed = await sales_api.create_inquiry_from_message(
            mail_hotel.rooms, first.id, sales_api.InboxInquiry()
        )
    assert filed.inquiry_id is not None
    fake_mailbox.deliver(
        mail_hotel.tenant_id,
        ROOMS_MAILBOX,
        letter("reply", sender="x@y.test", reply_to="<start@company.test>"),
    )
    await _sync(mail_hotel)
    with tenant_context(mail_hotel.tenant_id):
        mail = await sales_api.inquiry_mail(mail_hotel.rooms, filed.inquiry_id)
    assert len(mail.messages) == 2
    assert await _inbox(mail_hotel) == []


async def test_events_mailbox_files_into_events_department(
    mail_hotel: Hotel, fake_mailbox: MailboxJournal
) -> None:
    fake_mailbox.deliver(
        mail_hotel.tenant_id, EVENTS_MAILBOX, letter("hall", mailbox=EVENTS_MAILBOX)
    )
    await _sync(mail_hotel)
    with tenant_context(mail_hotel.tenant_id):
        assert [m.department for m in await sales_api.list_inbox(mail_hotel.events)] == [
            sales_api.SalesDepartment.EVENTS
        ]
        assert await sales_api.list_inbox(mail_hotel.rooms) == []  # чужой отдел не виден


async def test_attachments_stored_or_rejected(
    mail_hotel: Hotel, fake_mailbox: MailboxJournal, fake_virus_scanner: ScannerControl
) -> None:
    fake_virus_scanner.add_signature(b"VIRUS-MARK", "Test.Signature")
    fake_mailbox.deliver(
        mail_hotel.tenant_id,
        ROOMS_MAILBOX,
        letter(
            "files",
            attachments=[
                MailAttachment("Программа.pdf", "application/pdf", PDF),
                MailAttachment("Счёт.pdf", "application/pdf", PDF + b"VIRUS-MARK"),
                MailAttachment("eicar.pdf", "application/pdf", EICAR_TEST_FILE),
                MailAttachment("setup.exe", "application/octet-stream", b"MZ\x90\x00binary"),
            ],
        ),
    )
    await _sync(mail_hotel)
    [message] = await _inbox(mail_hotel)
    states = [(a.name, a.state) for a in message.attachments]
    assert states == [
        ("Программа.pdf", sales_api.AttachmentState.STORED),
        ("Счёт.pdf", sales_api.AttachmentState.REJECTED),
        ("eicar.pdf", sales_api.AttachmentState.REJECTED),
        ("setup.exe", sales_api.AttachmentState.REJECTED),
    ]
    stored_id = message.attachments[0].file_id
    assert stored_id is not None
    with tenant_context(mail_hotel.tenant_id):
        with pytest.raises(AppError) as member:  # файлом — только с `export_pd`
            await sales_api.download_attachment(mail_hotel.rooms, message.id, stored_id)
        with pytest.raises(AppError) as rejected:
            await sales_api.download_attachment(mail_hotel.rooms_head, message.id, uuid.uuid4())
        downloaded = await sales_api.download_attachment(
            mail_hotel.rooms_head, message.id, stored_id
        )
        exports = await sales_api.list_exports(mail_hotel.rooms_head.user_id)
    assert (member.value.code, rejected.value.code) == ("ERR-SALES-006", "ERR-SALES-001")
    assert downloaded.data == PDF
    assert [(e.kind, e.rows_count) for e in exports] == [(sales_api.ExportKind.ATTACHMENT, 1)]


async def test_antivirus_down_keeps_cursor_and_next_pass_takes_the_letter(
    mail_hotel: Hotel, fake_mailbox: MailboxJournal, fake_virus_scanner: ScannerControl
) -> None:
    attachment = MailAttachment("Программа.pdf", "application/pdf", PDF)
    fake_mailbox.deliver(mail_hotel.tenant_id, ROOMS_MAILBOX, letter("a", attachments=[attachment]))
    fake_virus_scanner.unavailable = True
    assert await _sync(mail_hotel) == 0
    assert await _inbox(mail_hotel) == []
    fake_virus_scanner.unavailable = False
    assert await _sync(mail_hotel) == 1
    with tenant_context(mail_hotel.tenant_id):
        async with session_scope() as session:
            files = await session.scalar(select(func.count()).select_from(UploadedFile))
    assert files == 1  # недописанная пачка файлов не оставила


async def test_failed_write_leaves_no_attachment_files(
    mail_hotel: Hotel, fake_mailbox: MailboxJournal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Упала транзакция записи писем — вложения пачки удаляются: иначе файлы без строки
    письма жили бы бессрочно (docs/later, PR #1652)."""
    attachment = MailAttachment("Программа.pdf", "application/pdf", PDF)
    fake_mailbox.deliver(mail_hotel.tenant_id, ROOMS_MAILBOX, letter("a", attachments=[attachment]))

    async def database_blinked(*_: object) -> None:
        raise ConnectionError("database went away")

    with monkeypatch.context() as patch:
        patch.setattr("hospitality.modules.sales.mail_ingest.route", database_blinked)
        assert await _sync(mail_hotel) == 0

    async def files() -> int | None:
        with tenant_context(mail_hotel.tenant_id):
            async with session_scope() as session:
                return await session.scalar(select(func.count()).select_from(UploadedFile))

    assert await files() == 0
    assert await _sync(mail_hotel) == 1
    assert await files() == 1


async def test_unknown_cursor_rereads_from_start_without_duplicates(
    mail_hotel: Hotel, fake_mailbox: MailboxJournal
) -> None:
    fake_mailbox.deliver(mail_hotel.tenant_id, ROOMS_MAILBOX, letter("a"))
    await _sync(mail_hotel)
    with tenant_context(mail_hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(update(SalesMailboxState).values(cursor="999"))
    fake_mailbox.deliver(mail_hotel.tenant_id, ROOMS_MAILBOX, letter("b"))
    assert await _sync(mail_hotel) == 1
    assert len(await _inbox(mail_hotel)) == 2


async def test_silent_mailbox_alerts_once_per_episode(
    mail_hotel: Hotel, fake_mailbox: MailboxJournal
) -> None:
    alerts: list[str] = []

    async def sender(text: str) -> None:
        alerts.append(text)

    await sales_api.sync_mailboxes(alert_sender=sender)
    assert alerts == []
    fake_mailbox.set_available(False)
    with tenant_context(mail_hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(
                update(SalesMailboxState).values(last_synced_at=utc_now() - timedelta(hours=2))
            )
    await sales_api.sync_mailboxes(alert_sender=sender)
    await sales_api.sync_mailboxes(alert_sender=sender)
    assert len(alerts) == 2  # по одному на каждый ящик, повторный проход молчит
    assert all(sales_api.ERR_SALES_MAILBOX_SILENT in text for text in alerts)
    with tenant_context(mail_hotel.tenant_id):
        statuses = await sales_api.mailbox_statuses(mail_hotel.rooms_head)
    assert [s.silent_since is not None for s in statuses] == [True]
    fake_mailbox.set_available(True)
    await sales_api.sync_mailboxes(alert_sender=sender)
    with tenant_context(mail_hotel.tenant_id):
        statuses = await sales_api.mailbox_statuses(mail_hotel.rooms_head)
        async with session_scope() as session:
            alerted = list(await session.scalars(select(SalesMailboxState.silence_alerted_at)))
    assert [s.silent_since for s in statuses] == [None]
    assert alerted == [None, None]


async def test_disabled_section_and_other_hotel_are_not_read(
    mail_hotel: Hotel, fake_mailbox: MailboxJournal
) -> None:
    other = await make_hotel("hotel-other", mailboxes=[])
    fake_mailbox.deliver(mail_hotel.tenant_id, ROOMS_MAILBOX, letter("a"))
    fake_mailbox.deliver(other.tenant_id, ROOMS_MAILBOX, letter("b"))
    await configure(mail_hotel.tenant_id, sales_enabled=False)
    assert await _sync(mail_hotel) == 0
    await configure(
        mail_hotel.tenant_id, mailboxes=[{"department": "rooms", "address": ROOMS_MAILBOX}]
    )
    assert await _sync(mail_hotel) == 1
    with tenant_context(other.tenant_id):
        assert await sales_api.list_inbox(other.rooms_head) == []
