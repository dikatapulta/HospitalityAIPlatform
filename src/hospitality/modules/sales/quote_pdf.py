"""PDF коммерческого предложения на бланке отеля (spec 0106 §5): «Скачать PDF» и вложение письма.

Лист A4: логотип и реквизиты бланка (`TenantConfig.sales.letterhead`, логотип — общий логотип
бумаг `document_logo_file_id`); «Коммерческое предложение КП П-{n}/{v} от {дата}»; клиент и
контактное лицо; строки с суммами; итог; «Цены указаны с НДС» или «без НДС»; условия оплаты и
отмены; срок действия; менеджер и рабочие контакты отдела. Плательщик и получатель услуг —
строкой, только когда это не заказчик (роли сделки, spec 0098 §3). Суммы — ровно из версии, PDF
ничего не пересчитывает. Версия, которую не утверждали и не отправляли, — с косой надписью
«Черновик — не отправлять клиенту». Отдельно PDF не хранится (§5): тот же снимок — те же байты.
"""

from __future__ import annotations

import io
import uuid
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Final

from fpdf import FPDF
from fpdf.enums import XPos, YPos
from fpdf.fonts import FontFace
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    ERR_SALES_LETTERHEAD_MISSING,
    load_inquiry,
    not_found,
    require_edit,
    sales_config,
)
from hospitality.modules.sales.client_models import SalesClient, SalesContact
from hospitality.modules.sales.quote_models import EventLineKind, QuoteLineKind, SalesQuote
from hospitality.modules.sales.quote_pdf_text import QuoteLabels, labels_for
from hospitality.modules.sales.quote_rules import money_text
from hospitality.modules.sales.quote_schemas import QuoteLineRead, QuotePdf, QuoteRead
from hospitality.modules.sales.quotes import build_quote_read
from hospitality.modules.sales.schemas import SalesActor
from hospitality.platform.files import read_file
from hospitality.platform.sales_config import SalesLetterhead
from hospitality.platform.staff_job_titles import signer_identity
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.pdf_fonts import FONT_FAMILY, add_noto_sans
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

_MARGIN: Final = 12.0
_WIDTH: Final = 186.0  # A4 210 мм без полей
_COLUMNS: Final = (8.0, 86.0, 18.0, 24.0, 22.0, 28.0)
_BODY: Final = 9.5
_SMALL: Final = 8.0
_TITLE: Final = 13.0
_LINE: Final = 5.0
_LOGO_HEIGHT: Final = 16.0
_NBSP: Final = " "
_CURRENCY: Final = "₸"


class QuoteDocument(BaseModel):
    """Всё, что видно на листе, — снимком: тот же документ даёт те же байты."""

    model_config = ConfigDict(frozen=True)

    quote: QuoteRead
    language: str
    issued_on: date
    letterhead: SalesLetterhead
    logo: bytes | None
    client_name: str | None
    payer_name: str | None
    recipient_name: str | None
    contact_name: str | None
    manager_name: str | None
    manager_title: str | None
    draft: bool


def _money(value: Decimal | None) -> str:
    text = money_text(value)
    return text if value is None else f"{text.replace(' ', _NBSP)}{_NBSP}{_CURRENCY}"


def _quantity(value: Decimal) -> str:
    return f"{value.normalize():f}".replace(".", ",")


def _dates(line: QuoteLineRead) -> str:
    assert line.check_in is not None and line.check_out is not None
    return f"{line.check_in:%d.%m.%Y}–{line.check_out:%d.%m.%Y}"


def _row(line: QuoteLineRead, labels: QuoteLabels) -> tuple[str, str, str, str]:
    """Наименование, количество, цена, скидка одной строки."""
    discount = _money(line.discount) if line.discount else ""
    if line.kind is QuoteLineKind.ROOM:
        assert line.rooms is not None and line.comp_rooms is not None and line.nights
        text = labels.rooms_line.format(
            room_type=line.room_type, rooms=line.rooms, nights=line.nights, dates=_dates(line)
        )
        if line.comp_rooms:
            text += "\n" + labels.comp_rooms.format(comp=line.comp_rooms)
        if line.included:
            text += "\n" + labels.included.format(included=line.included)
        paid = (line.rooms - line.comp_rooms) * line.nights
        return text, str(paid), _money(line.price), discount
    assert line.title is not None and line.quantity is not None
    if line.event_kind is EventLineKind.SERVICE_CHARGE:
        percent = "—" if line.price is None else f"{_quantity(line.price)}%"
        return line.title, "", percent, ""
    return line.title, _quantity(line.quantity), _money(line.price), discount


class _Sheet(FPDF):
    """Лист с косой надписью «Черновик» под текстом на каждой странице."""

    def __init__(self, watermark: str | None) -> None:
        super().__init__(orientation="P", unit="mm", format="A4")
        self._watermark = watermark

    def header(self) -> None:
        if self._watermark is None:
            return
        with self.local_context(text_color=(215, 215, 215)):
            self.set_font(FONT_FAMILY, "B", 26)
            with self.rotation(35, x=105, y=170):
                self.text(
                    x=105 - self.get_string_width(self._watermark) / 2, y=170, text=self._watermark
                )


def render_quote_document(doc: QuoteDocument) -> bytes:
    _, labels = labels_for(doc.language)
    pdf = _Sheet(labels.draft if doc.draft else None)
    pdf.set_margins(_MARGIN, _MARGIN, _MARGIN)
    pdf.set_auto_page_break(auto=True, margin=_MARGIN)
    add_noto_sans(pdf)
    pdf.set_creation_date(datetime.combine(doc.issued_on, time(), tzinfo=UTC))
    pdf.add_page()
    _letterhead(pdf, doc)
    quote = doc.quote
    pdf.set_font(FONT_FAMILY, "B", _TITLE)
    title = labels.title.format(label=quote.label, date=f"{doc.issued_on:%d.%m.%Y}")
    pdf.multi_cell(_WIDTH, 7, title, new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.ln(2)
    pdf.set_font(FONT_FAMILY, "", _BODY)
    for caption, value in (
        (labels.client, doc.client_name),
        (labels.payer, doc.payer_name),
        (labels.recipient, doc.recipient_name),
        (labels.contact, doc.contact_name),
    ):
        if value:
            _pair(pdf, caption, value)
    pdf.ln(3)
    _table(pdf, quote, labels)
    pdf.ln(2)
    pdf.set_font(FONT_FAMILY, "", _BODY)
    vat = labels.vat_included if quote.prices_include_vat else labels.vat_excluded
    pdf.multi_cell(_WIDTH, _LINE, vat, new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    for caption, text in (
        (labels.payment_terms, quote.payment_terms),
        (labels.cancellation_terms, quote.cancellation_terms),
    ):
        if text:
            pdf.ln(2)
            pdf.set_font(FONT_FAMILY, "B", _BODY)
            pdf.multi_cell(_WIDTH, _LINE, caption, new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            pdf.set_font(FONT_FAMILY, "", _BODY)
            pdf.multi_cell(_WIDTH, _LINE, text, new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.ln(3)
    pdf.set_font(FONT_FAMILY, "B", _BODY)
    valid = labels.valid_until.format(date=f"{quote.valid_until:%d.%m.%Y}")
    pdf.multi_cell(_WIDTH, _LINE, valid, new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.ln(3)
    pdf.set_font(FONT_FAMILY, "", _BODY)
    manager = ", ".join(part for part in (doc.manager_name, doc.manager_title) if part)
    if manager:
        _pair(pdf, labels.manager, manager)
    _pair(pdf, labels.phone, doc.letterhead.phone)
    _pair(pdf, labels.email, doc.letterhead.email)
    return bytes(pdf.output())


def _letterhead(pdf: FPDF, doc: QuoteDocument) -> None:
    top = pdf.get_y()
    if doc.logo is not None:
        pdf.image(io.BytesIO(doc.logo), x=_MARGIN, y=top, h=_LOGO_HEIGHT)
    head = doc.letterhead
    pdf.set_xy(_MARGIN + 60, top)
    pdf.set_font(FONT_FAMILY, "B", 11)
    pdf.multi_cell(_WIDTH - 60, _LINE, head.name, align="R", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_font(FONT_FAMILY, "", _SMALL)
    for text in (head.address, f"{head.phone} · {head.email}"):
        pdf.set_x(_MARGIN + 60)
        pdf.multi_cell(_WIDTH - 60, 4, text, align="R", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_y(max(pdf.get_y(), top + _LOGO_HEIGHT) + 4)
    pdf.set_draw_color(160, 160, 160)
    pdf.line(_MARGIN, pdf.get_y(), _MARGIN + _WIDTH, pdf.get_y())
    pdf.ln(4)


def _pair(pdf: FPDF, caption: str, value: str) -> None:
    pdf.multi_cell(_WIDTH, _LINE, f"{caption}: {value}", new_x=XPos.LMARGIN, new_y=YPos.NEXT)


def _table(pdf: FPDF, quote: QuoteRead, labels: QuoteLabels) -> None:
    pdf.set_font(FONT_FAMILY, "", _SMALL)
    head = FontFace(emphasis="BOLD", fill_color=(235, 235, 235))
    with pdf.table(
        col_widths=_COLUMNS,
        width=_WIDTH,
        text_align=("CENTER", "LEFT", "RIGHT", "RIGHT", "RIGHT", "RIGHT"),
        headings_style=head,
        line_height=4.2,
    ) as table:
        table.row(
            (
                labels.number,
                labels.description,
                labels.quantity,
                labels.price,
                labels.discount,
                labels.amount,
            )
        )
        for line in quote.lines:
            text, quantity, price, discount = _row(line, labels)
            table.row((str(line.position), text, quantity, price, discount, _money(line.amount)))
    pdf.set_font(FONT_FAMILY, "B", _BODY)
    pdf.cell(_WIDTH - _COLUMNS[-1], 7, labels.total, align="R")
    pdf.cell(_COLUMNS[-1], 7, _money(quote.total), align="R", new_x=XPos.LMARGIN, new_y=YPos.NEXT)


async def render_quote_pdf(actor: SalesActor, quote_id: uuid.UUID) -> QuotePdf:
    """«Скачать PDF». Скачивает сотрудник отдела запроса: в листе — контактное лицо клиента
    (ПД), поэтому «смотрит» — 006, другой отдел — 001. Бланк не настроен — 034."""
    config = await sales_config(actor)
    letterhead = config.sales.letterhead
    if letterhead is None:
        raise AppError(
            code=ERR_SALES_LETTERHEAD_MISSING,
            message="Hotel letterhead for quotes is not configured",
            status_code=409,
        )
    async with session_scope() as session:
        quote = await session.get(SalesQuote, quote_id)
        if quote is None:
            raise not_found("Quote")
        row = await load_inquiry(session, actor, quote.inquiry_id)
        require_edit(actor, row.department)
        read = await build_quote_read(session, row, quote)
        client = await session.get(SalesClient, row.client_id) if row.client_id else None
        payer = await _other_role(session, row.payer_client_id, row.client_id)
        recipient = await _other_role(session, row.recipient_client_id, row.client_id)
        contact = await session.get(SalesContact, row.contact_id) if row.contact_id else None
        manager: tuple[str | None, str | None] = (None, None)
        if row.manager_user_id is not None:
            manager = await signer_identity(session, row.manager_user_id, current_tenant_id())
    sent_on = read.sent_at.astimezone(config.tzinfo).date() if read.sent_at else None
    doc = QuoteDocument(
        quote=read,
        language=labels_for(contact.language if contact else None, config.default_language)[0],
        issued_on=sent_on or datetime.now(config.tzinfo).date(),
        letterhead=letterhead,
        logo=await _logo(config.document_logo_file_id),
        client_name=client.name if client else None,
        payer_name=payer,
        recipient_name=recipient,
        contact_name=contact.full_name if contact else None,
        manager_name=manager[0],
        manager_title=manager[1],
        draft=read.approved_at is None and read.sent_at is None,
    )
    content = render_quote_document(doc)
    logger.info(
        "sales.quote_pdf_rendered",
        quote_id=str(quote_id),
        inquiry_id=str(row.id),
        version=read.version,
        language=doc.language,
        draft=doc.draft,
        actor_user_id=str(actor.user_id),
    )
    return QuotePdf(filename=f"KP-P-{read.inquiry_number}-{read.version}.pdf", content=content)


async def _other_role(
    session: AsyncSession, role_client_id: uuid.UUID | None, client_id: uuid.UUID | None
) -> str | None:
    """Имя клиента роли сделки, если это не заказчик; NULL — «тот же, кто заказчик» (§3)."""
    if role_client_id is None or role_client_id == client_id:
        return None
    other = await session.get(SalesClient, role_client_id)
    return other.name if other else None


async def _logo(file_id: uuid.UUID | None) -> bytes | None:
    """Логотип бумаг отеля; файл пропал — лист без логотипа, а не отказ продажам."""
    if file_id is None:
        return None
    try:
        return (await read_file(file_id)).data
    except AppError as error:
        logger.warning("sales.quote_logo_unavailable", file_id=str(file_id), error_code=error.code)
        return None
