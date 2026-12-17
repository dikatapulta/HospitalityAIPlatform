"""PDF коммерческого предложения (spec 0106 §5, §8): надпись «Черновик» до утверждения, суммы
PDF равны суммам версии, язык — по контактному лицу, логотип бумаг отеля на бланке."""

from __future__ import annotations

import io
from datetime import timedelta

from pypdf import PdfReader

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.tests.conftest import Hotel, configure, hotel_today
from hospitality.modules.sales.tests.test_quotes import LETTERHEAD
from hospitality.platform.config import mutate_tenant_config
from hospitality.platform.files import FilePurpose, store_upload
from hospitality.shared.db import platform_session_scope
from hospitality.shared.tenancy import tenant_context
from tests.test_file_content import make_png


def _text(pdf: sales_api.QuotePdf) -> str:
    reader = PdfReader(io.BytesIO(pdf.content))
    return " ".join(page.extract_text() for page in reader.pages).replace("\xa0", " ")


async def test_pdf_draft_mark_sums_language_and_logo(hotel: Hotel) -> None:
    await configure(hotel.tenant_id, letterhead=LETTERHEAD, prices_include_vat=False)
    with tenant_context(hotel.tenant_id):
        logo = await store_upload(FilePurpose.DOCUMENT_LOGO, make_png(), "logo.png")
    async with platform_session_scope() as session:
        await mutate_tenant_config(
            session,
            hotel.tenant_id,
            lambda config: config.model_copy(update={"document_logo_file_id": logo.id}),
        )
    check_in = hotel_today() + timedelta(days=20)
    with tenant_context(hotel.tenant_id):
        client = await sales_api.create_client(
            hotel.rooms, sales_api.ClientCreate(kind=sales_api.ClientKind.COMPANY, name="ТОО Альфа")
        )
        contact = await sales_api.add_contact(
            hotel.rooms, client.id, sales_api.ContactInput(full_name="Айгерим", language="kk")
        )
        inquiry = await sales_api.create_inquiry(
            hotel.rooms_head,
            sales_api.InquiryCreate.model_validate(
                {
                    "department": "rooms",
                    "source": "mail",
                    "summary": "Делегация",
                    "client_id": client.id,
                    "contact_id": contact.id,
                    "check_in": check_in,
                    "check_out": check_in + timedelta(days=2),
                    "rooms_count": 12,
                }
            ),
        )
        lines = [
            {
                "kind": "room",
                "room_type": "Стандарт",
                "rooms": 12,
                "comp_rooms": 1,
                "check_in": check_in,
                "check_out": check_in + timedelta(days=2),
                "price": "12500.25",
                "included": "завтрак",
            },
            {
                "kind": "event",
                "event_kind": "item",
                "title": "Кофе-брейк",
                "quantity": "24",
                "price": "1500",
            },
        ]
        quote = await sales_api.save_quote_draft(
            hotel.rooms, inquiry.id, sales_api.QuoteDraftInput.model_validate({"lines": lines})
        )
        draft_text = _text(await sales_api.render_quote_pdf(hotel.rooms, quote.id))
        # Плательщик — другое юрлицо: строкой в листе; получатель — тот же, кто заказчик.
        payer = await sales_api.create_client(
            hotel.rooms, sales_api.ClientCreate(kind=sales_api.ClientKind.COMPANY, name="ТОО Бета")
        )
        await sales_api.update_inquiry(
            hotel.rooms,
            inquiry.id,
            sales_api.InquiryUpdate(payer_client_id=payer.id, recipient_client_id=client.id),
        )
        await sales_api.submit_quote(hotel.rooms, quote.id)
        await sales_api.approve_quote(hotel.rooms_head, quote.id, sales_api.QuoteApproval())
        approved = await sales_api.render_quote_pdf(hotel.rooms, quote.id)
    approved_text = _text(approved)
    # 11 платных номеров × 2 ночи × 12 500,25 = 275 005,50 → 275 006; кофе 24 × 1 500 = 36 000.
    assert [line.amount for line in quote.lines] == [275006, 36000]
    assert quote.total == 311006
    assert "Жоба — клиентке жібермеңіз" in draft_text
    assert "Жоба" not in approved_text
    assert "Қызмет алушы" not in approved_text and "Төлеуші" not in draft_text
    for expected in (
        "Коммерциялық ұсыныс КП П-1/1",
        "ТОО Альфа",
        "Айгерим",
        "Төлеуші: ТОО Бета",
        "275 006 ₸",
        "36 000 ₸",
        "311 006 ₸",
        "Бағалар ҚҚС-сыз көрсетілген",
        f"Ұсыныс {quote.valid_until:%d.%m.%Y} дейін жарамды",
        LETTERHEAD["name"],
    ):
        assert expected in approved_text, expected
    assert approved.filename == "KP-P-1-1.pdf"
    assert len(PdfReader(io.BytesIO(approved.content)).pages[0].images) == 1  # логотип
