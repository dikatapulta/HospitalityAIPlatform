"""Куда ложится входящее письмо (spec 0098 §7): по цепочке, по известному контакту или во
«Входящие без запроса».

1. **Цепочка.** `In-Reply-To` или `References` называют письмо того же ящика, лежащее в запросе, —
   в этот запрос (свежее письмо цепочки важнее: его могли перенести). Цепочка ещё во «Входящих» —
   туда же: разбирает человек. Запрос цепочки обезличен по сроку — цепочка не в счёт.
2. **Известный контакт.** Адрес отправителя — почта контактного лица одного клиента: открытый
   запрос этого клиента в отделе ящика один — в него; открытых нет — новый запрос «П-{n}»
   с источником «Почта», заказчиком и контактом; открытых несколько — во «Входящие»: какой из
   них, решает человек. Адрес у контактов двух разных клиентов — тоже во «Входящие».
3. **Неизвестный адрес** — во «Входящие без запроса».

Новый запрос пишет программа: автора нет (`created_by_user_id` NULL), менеджер — ответственный
клиента, если он ведёт отдел ящика, иначе запрос ждёт в «Без ответственного».
"""

from __future__ import annotations

import uuid
from typing import Final

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.client_models import SalesClient, SalesContact
from hospitality.modules.sales.events import SalesInquiryCreated
from hospitality.modules.sales.mail_models import SalesMessage
from hospitality.modules.sales.models import InquirySource, InquiryStatus, SalesInquiry
from hospitality.modules.sales.service import derive_kind
from hospitality.modules.sales.steps import FINAL_STATUSES
from hospitality.platform.sales_config import SalesConfig, SalesMailbox
from hospitality.platform.staff_sales_access import load_member_sales_access
from hospitality.shared.events import publish
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.mailbox import IncomingMail
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

NO_SUBJECT_SUMMARY: Final = "Письмо без темы"
_NUMBER_CONSTRAINT: Final = "uq_sales_inquiries_number"
_MAX_NUMBER_ATTEMPTS: Final = 5


async def route(
    session: AsyncSession, box: SalesMailbox, mail: IncomingMail, rules: SalesConfig
) -> tuple[uuid.UUID | None, SalesInquiry | None]:
    """Запрос письма (None — «Входящие») и новый запрос, если его завела программа."""
    if mail.thread_ids:
        thread = list(
            await session.execute(
                select(SalesMessage.inquiry_id)
                .outerjoin(SalesInquiry, SalesInquiry.id == SalesMessage.inquiry_id)
                .where(
                    SalesMessage.mailbox == box.address,
                    SalesMessage.external_id.in_(mail.thread_ids),
                    # Лента обезличена по сроку — письмо в неё не ложится, его разберёт человек.
                    SalesInquiry.anonymized_at.is_(None),
                )
                .order_by(SalesMessage.occurred_at.desc())
            )
        )
        if thread:
            return thread[0].inquiry_id, None
    contacts = list(
        await session.execute(
            select(SalesContact.id, SalesContact.client_id, SalesClient.manager_user_id)
            .join(SalesClient, SalesClient.id == SalesContact.client_id)
            .where(
                func.lower(func.btrim(SalesContact.email)) == mail.from_address,
                SalesClient.anonymized_at.is_(None),
            )
            .order_by(SalesContact.created_at)
        )
    )
    if len({row.client_id for row in contacts}) != 1:
        return None, None
    contact = contacts[0]
    open_ids = list(
        await session.scalars(
            select(SalesInquiry.id).where(
                SalesInquiry.department == box.department,
                SalesInquiry.status.not_in(FINAL_STATUSES),
                SalesInquiry.client_id == contact.client_id,
                SalesInquiry.anonymized_at.is_(None),
            )
        )
    )
    if len(open_ids) == 1:
        return open_ids[0], None
    if open_ids:
        return None, None
    inquiry = await _new_inquiry(
        session, box, mail, rules, contact.client_id, contact.id, contact.manager_user_id
    )
    return inquiry.id, inquiry


async def _new_inquiry(
    session: AsyncSession,
    box: SalesMailbox,
    mail: IncomingMail,
    rules: SalesConfig,
    client_id: uuid.UUID,
    contact_id: uuid.UUID,
    client_manager_id: uuid.UUID | None,
) -> SalesInquiry:
    manager_id = None
    if client_manager_id is not None:
        access = await load_member_sales_access(client_manager_id, current_tenant_id())
        if access is not None and access.can_edit(box.department):
            manager_id = client_manager_id
    for attempt in range(_MAX_NUMBER_ATTEMPTS):
        number = (await session.scalar(select(func.max(SalesInquiry.number)))) or 0
        row = SalesInquiry(
            id=uuid.uuid4(),
            number=number + 1,
            department=box.department,
            kind=derive_kind(box.department, None, None, rules),
            source=InquirySource.MAIL,
            status=InquiryStatus.NEW,
            client_id=client_id,
            contact_id=contact_id,
            summary=(mail.subject.strip() or NO_SUBJECT_SUMMARY)[:500],
            manager_user_id=manager_id,
            received_at=mail.received_at,
            not_same_group_ids=[],
            created_by_user_id=None,
        )
        try:
            async with session.begin_nested():
                session.add(row)
                await session.flush()
        except IntegrityError as error:
            if _NUMBER_CONSTRAINT not in str(error) or attempt == _MAX_NUMBER_ATTEMPTS - 1:
                raise
            logger.info("sales.inquiry_number_collision_retry", attempt=attempt + 1)
            continue
        await publish(
            session,
            SalesInquiryCreated(
                inquiry_id=row.id,
                number=row.number,
                department=row.department,
                kind=row.kind,
                source=row.source,
            ),
        )
        return row
    raise AssertionError("unreachable: цикл выше либо возвращает, либо пробрасывает")
