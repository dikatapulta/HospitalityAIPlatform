"""«Переписка» в кабинете (spec 0098 §7, spec 0100 §3; #1516): «Входящие» с тремя кнопками,
лента карточки, «Написать письмо», исход доставки, вложение файлом только с `export_pd`;
«смотрит» переписки не видит.
"""

# ruff: noqa: F811

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from typing import Protocol

from httpx import AsyncClient
from sqlalchemy import text

from hospitality.modules.sales import api as sales_api
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.sales_config import SalesConfig
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.events import deliver_pending_events, subscribe
from hospitality.shared.ports.mailbox import IncomingMail, MailAttachment, OutgoingMail
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import sales_mail
from hospitality.staff_portal.tests.conftest import PortalHotel, submit_login
from hospitality.staff_portal.tests.test_sales_pages import (  # noqa: F401  (фикстура)
    ACCESS,
    API,
    SALES,
    SAME_ORIGIN,
    _member,
    _post,
    third_client,
)
from tests.conftest import fake_file_storage, fake_mailbox  # noqa: F401  (фикстуры)

BOX = "sales@hotel.test"
PDF = b"%PDF-1.4\nprogramme\n"
FILE_HREF = re.compile(r'href="([^"]+/files/[^"]+)"')
LETTER = '<li class="card sales-letter'
CREATE = re.compile(r"/mail/([0-9a-f-]{36})/inquiry")
NUMBER = re.compile(r"<h1>П-(\d+)")


class MailboxJournal(Protocol):
    """Fake-ящик в порту (`tests/conftest.fake_mailbox`): кабинету адаптер недоступен
    (контракт 2 import-linter) — только то, что нужно тесту."""

    def deliver(self, tenant_id: uuid.UUID, mailbox: str, mail: IncomingMail) -> None: ...

    def sent(self, tenant_id: uuid.UUID, mailbox: str) -> dict[str, OutgoingMail]: ...


async def _hotel(tenant_id: uuid.UUID) -> None:
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                sales_enabled=True,
                sales=SalesConfig.model_validate(
                    {"mailboxes": [{"department": "rooms", "address": BOX}]}
                ),
            ),
        )


def _letter(key: str, subject: str) -> IncomingMail:
    return IncomingMail(
        message_id=f"<{key}@client.test>",
        from_address="client@client.test",
        to_addresses=(BOX,),
        subject=subject,
        text=f"Текст: {subject}",
        received_at=datetime.now(UTC),
        attachments=(MailAttachment("Программа.pdf", "application/pdf", PDF),),
    )


def _inbox_ids(page: str) -> dict[str, str]:
    """Письма «Входящих» со страницы: тема → id из кнопки «Создать запрос»."""
    found: dict[str, str] = {}
    for chunk in page.split(LETTER)[1:]:
        subject = re.search(r'class="sales-letter-subject">([^<]+)<', chunk)
        key = CREATE.search(chunk)
        if subject and key:
            found[subject.group(1)] = key.group(1)
    return found


async def test_inbox_card_send_and_rights(
    client: AsyncClient,
    second_client: AsyncClient,
    third_client: AsyncClient,
    portal_hotel: PortalHotel,
    fake_file_storage: object,
    fake_mailbox: MailboxJournal,
) -> None:
    tenant_id = portal_hotel.tenant_id
    await _hotel(tenant_id)
    head, seller, viewer = client, second_client, third_client
    await submit_login(head, portal_hotel.login)
    head_grant = {"access": "rooms_head"}
    assert (await _post(head, ACCESS.format(portal_hotel.user_id), head_grant))[0] == 200
    for browser, name, access in (
        (seller, "Продажник", "rooms_member"),
        (viewer, "Смотрящий", "viewer"),
    ):
        user_id, login = await _member(tenant_id, name)
        assert (await _post(head, ACCESS.format(user_id), {"access": access}))[0] == 200
        await submit_login(browser, login)
    fake_mailbox.deliver(tenant_id, BOX, _letter("one", "Свадьба на 80 гостей"))
    fake_mailbox.deliver(tenant_id, BOX, _letter("two", "Конференция"))
    await sales_api.sync_mailboxes()

    inbox = (await seller.get(f"{SALES}/inbox")).text
    ids = _inbox_ids(inbox)
    first, second = ids["Свадьба на 80 гостей"], ids["Конференция"]
    assert "Свадьба на 80 гостей" in inbox and "Создать запрос" in inbox
    assert f'href="{SALES}/inbox"' in (await seller.get(SALES)).text
    assert (await viewer.get(f"{SALES}/inbox")).status_code == 404
    assert f'href="{SALES}/inbox"' not in (await viewer.get(SALES)).text

    created = await seller.post(f"{API}/mail/{first}/inquiry", json={}, headers=SAME_ORIGIN)
    assert created.status_code == 200
    card_href = created.json()["href"]
    inquiry_id = card_href.rsplit("/", 1)[-1]
    card = (await seller.get(card_href)).text
    assert "Переписка" in card and "Текст: Свадьба на 80 гостей" in card
    assert 'value="Re: Свадьба на 80 гостей"' in card  # тема ответа подставлена
    assert "Программа.pdf" in card and not FILE_HREF.search(card)  # файлом — с export_pd
    assert "Переписка" not in (await viewer.get(card_href)).text
    number_match = NUMBER.search(card)
    assert number_match is not None
    number = int(number_match.group(1))

    # «К запросу…» по номеру; неизвестный номер — 404, «Не запрос» — смотрящему нельзя.
    move = f"{API}/mail/{second}/move"
    assert await _post(seller, move, {"number": 99999}) == (404, "ERR-SALES-001")
    assert (await _post(viewer, f"{API}/mail/{second}/dismiss", {}))[0] == 403
    assert (await _post(seller, move, {"number": number}))[0] == 200
    assert sales_mail.EMPTY_INBOX in (await seller.get(f"{SALES}/inbox")).text

    # «Написать письмо»: кривой адрес — 422 до модуля; письмо в очереди, затем ушло.
    send = f"{API}/inquiries/{inquiry_id}/mail"
    to = "client@client.test, boss@client.test"
    body = {"to": to, "cc": None, "subject": "Цена", "text": "—"}
    assert await _post(seller, send, {**body, "to": "не адрес"}) == (422, "ERR-PLATFORM-002")
    assert (await _post(seller, send, body))[0] == 200
    assert "Отправляется…" in (await seller.get(card_href)).text
    subscribe(sales_api.SalesMailQueued, sales_api.deliver_queued_mail)  # как воркер
    await deliver_pending_events()
    card = (await seller.get(card_href)).text
    assert "Отправлено" in card and "Первый ответ клиенту" in card
    assert "Ответил по телефону" not in card
    assert len(fake_mailbox.sent(tenant_id, BOX)) == 1

    # Вложение файлом — руководителю отдела (export_pd); продажнику — 404.
    match = FILE_HREF.search((await head.get(card_href)).text)
    assert match is not None
    downloaded = await head.get(match.group(1))
    assert downloaded.status_code == 200 and downloaded.content == PDF
    assert (await seller.get(match.group(1))).status_code == 404


async def test_anonymized_inquiry_offers_no_new_letter(
    client: AsyncClient, second_client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Обезличенная лента (запрос с 3D-витрины — и открытым) нового письма не примет: кнопки
    «Написать письмо» нет, а не общая ошибка на «Отправить» (docs/later, PR #1652)."""
    tenant_id = portal_hotel.tenant_id
    await _hotel(tenant_id)
    seller_id, seller_login = await _member(tenant_id, "Продажник")
    await submit_login(client, portal_hotel.login)
    assert (await _post(client, ACCESS.format(seller_id), {"access": "rooms_member"}))[0] == 200
    await submit_login(second_client, seller_login)
    inquiry = {"department": "rooms", "source": "phone", "summary": "Номер на ночь"}
    created = await second_client.post(f"{API}/inquiries", json=inquiry, headers=SAME_ORIGIN)
    card_href = created.json()["href"]
    assert "Написать письмо" in (await second_client.get(card_href)).text

    with tenant_context(tenant_id):
        async with session_scope() as session:
            await session.execute(
                text("UPDATE sales_inquiries SET anonymized_at = now() WHERE id = :id"),
                {"id": created.json()["id"]},
            )
    card = (await second_client.get(card_href)).text
    assert "Переписка" in card and "Написать письмо" not in card


def test_erased_letter_has_no_retry_button() -> None:
    """Стёртое письмо без адресатов «Отправить снова» не предлагает: модуль ответит 002
    (docs/later, PR #1652)."""
    read = sales_api.MessageRead.model_validate(
        {
            "id": uuid.uuid4(),
            "inquiry_id": uuid.uuid4(),
            "department": "rooms",
            "channel": "mail",
            "direction": "out",
            "mailbox": BOX,
            "from_address": None,
            "to_addresses": [],
            "cc_addresses": [],
            "subject": None,
            "text": None,
            "attachments": [],
            "occurred_at": datetime.now(UTC),
            "delivery": "failed",
            "delivered_at": None,
            "dismissed_at": None,
            "created_by_user_id": None,
            "anonymized": True,
        }
    )
    config = TenantConfig(
        profile=HotelProfile(city="Almaty", country_code="KZ"),
        timezone="Asia/Almaty",
        default_language="ru",
    )

    def retry(message: sales_api.MessageRead) -> object:
        letter = sales_mail._letter(
            message, config, files_base="", can_download=False, editable=True
        )
        return letter["failed"]

    assert retry(read) is False
    assert retry(read.model_copy(update={"anonymized": False})) is True
