"""Объединение дублей и подсказка дубля (spec 0098 §7, Н-4, #1602): после объединения у
второго запроса и второй карточки клиента не остаётся «потерянных» строк — счёт идёт по всем
таблицам со ссылкой на запрос и клиента из метаданных; второй запрос — «Дубль» вне доли
отказов; столкновения частей и права; подсказка по клиенту и датам, по БИН, почте, телефону."""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import delete, func, select, text, update

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.client_models import SalesClient
from hospitality.modules.sales.group_models import SalesGroup, SalesRoomingVersion, SalesSheet
from hospitality.modules.sales.models import (
    PaymentKind,
    SalesAvailabilityCheck,
    SalesInquiry,
    SalesMilestone,
    SalesPayment,
)
from hospitality.modules.sales.money_models import ReceiptDirection, ReceiptSource, SalesReceipt
from hospitality.modules.sales.news_models import SalesNewsItem
from hospitality.modules.sales.quote_models import SalesQuote
from hospitality.modules.sales.task_models import SalesTask
from hospitality.modules.sales.tests.conftest import (
    Hotel,
    create,
    hotel_today,
    quote_draft,
    rooms_inquiry,
)
from hospitality.modules.sales.tests.test_timeline import add_letter, client_with_contact, note
from hospitality.modules.sales.timeline_models import SalesMerge
from hospitality.shared.config import get_settings
from hospitality.shared.db import Base, session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

DUPLICATE = "duplicate"


async def code(call: Any) -> str:
    with pytest.raises(AppError) as caught:
        await call
    return caught.value.code


def _references(target: str) -> list[tuple[str, str]]:
    """(таблица, колонка) всех внешних ключей на `target` — из метаданных."""
    return sorted(
        (table.name, column.name)
        for table in Base.metadata.tables.values()
        for column in table.columns
        for key in column.foreign_keys
        if key.column.table.name == target
    )


async def _counts(target: str, row_id: uuid.UUID) -> dict[str, int]:
    """Сколько строк каждой таблицы ссылается на `row_id` — по всем колонкам-ссылкам."""
    counts: dict[str, int] = {}
    async with session_scope() as session:
        for table, column in _references(target):
            found = await session.scalar(
                text(f"SELECT count(*) FROM {table} WHERE {column} = :id"),  # noqa: S608
                {"id": row_id},
            )
            counts[table] = counts.get(table, 0) + int(found or 0)
    return {table: count for table, count in counts.items() if count}


async def _fill_sale(hotel: Hotel, inquiry_id: uuid.UUID, actor: sales_api.SalesActor) -> None:
    """Всё, что бывает у продажи: письмо, запись, задача, версия, веха, поступление, группа,
    список, лист, отметка шага, «Проверено в PMS», связанный запрос другого отдела."""
    tomorrow = hotel_today() + timedelta(days=1)
    with tenant_context(hotel.tenant_id):
        await add_letter(inquiry_id)
        await sales_api.record_note(
            actor, inquiry_id, note(promise="Перезвонить", promise_due_on=tomorrow)
        )
        await sales_api.save_quote_draft(actor, inquiry_id, quote_draft(20))
        banquet = await sales_api.create_inquiry(
            hotel.events,
            sales_api.InquiryCreate.model_validate(
                {"department": "events", "source": "phone", "summary": "Банкет группы"}
            ),
        )
        async with session_scope() as session:
            await session.execute(
                update(SalesInquiry)
                .where(SalesInquiry.id == banquet.id)
                .values(linked_inquiry_id=inquiry_id)
            )
            payment = SalesPayment(
                inquiry_id=inquiry_id,
                kind=PaymentKind.PREPAYMENT,
                amount=Decimal("50000.00"),
                due_date=tomorrow,
            )
            session.add(payment)
            session.add(
                SalesReceipt(
                    inquiry_id=inquiry_id,
                    direction=ReceiptDirection.IN,
                    source=ReceiptSource.MANUAL,
                    received_on=hotel_today(),
                    amount=Decimal("50000.00"),
                    created_by_user_id=actor.user_id,
                )
            )
            session.add(SalesGroup(inquiry_id=inquiry_id, updated_by_user_id=actor.user_id))
            session.add(
                SalesRoomingVersion(
                    inquiry_id=inquiry_id,
                    version=1,
                    content_hash="b" * 64,
                    rows_count=3,
                    rooms_count=2,
                    created_by_user_id=actor.user_id,
                )
            )
            session.add(
                SalesSheet(
                    inquiry_id=inquiry_id,
                    version=1,
                    arrival_date=tomorrow,
                    departure_date=tomorrow + timedelta(days=1),
                    guests=3,
                    rooms=[{"room_type": "Стандарт", "rooms": 2}],
                    services=["reception"],
                    sent_by_user_id=actor.user_id,
                )
            )
            session.add(
                SalesMilestone(inquiry_id=inquiry_id, key="hold", marked_by_user_id=actor.user_id)
            )
            session.add(
                SalesAvailabilityCheck(
                    inquiry_id=inquiry_id, fingerprint="f" * 64, checked_by_user_id=actor.user_id
                )
            )


async def test_merge_moves_every_row_and_closes_the_duplicate(hotel: Hotel) -> None:
    client_id, contact_id = await client_with_contact(hotel)
    actor = hotel.group_manager
    kept = await create(hotel, rooms_inquiry(20, source="phone"), actor)
    merged = await create(
        hotel, rooms_inquiry(20, client_id=client_id, contact_id=contact_id), actor
    )
    await _fill_sale(hotel, merged.id, actor)
    with tenant_context(hotel.tenant_id):
        before = await _counts("sales_inquiries", merged.id)
        result = await sales_api.merge_inquiries(actor, kept.id, merged.id)
        after_merged = await _counts("sales_inquiries", merged.id)
        after_kept = await _counts("sales_inquiries", kept.id)

        # У второго — только его собственная история и журнал объединения.
        assert set(after_merged) <= set(sales_api.INQUIRY_STAYS)
        moved_tables = set(before) - set(sales_api.INQUIRY_STAYS)
        assert moved_tables <= set(after_kept)
        for table in moved_tables:
            assert after_kept[table] >= before[table], table
        assert result.moved["sales_quotes"] == 1 and result.moved["sales_messages"] == 1

        gone = await sales_api.get_inquiry(actor, merged.id)
        assert (gone.status, gone.lost_reason) == (sales_api.InquiryStatus.LOST, DUPLICATE)
        assert not sales_api.counts_as_loss(gone.status, gone.lost_reason)
        stays = await sales_api.get_inquiry(actor, kept.id)
        assert (stays.client_id, stays.contact_id) == (client_id, contact_id)
        assert stays.status is sales_api.InquiryStatus.NEW

        kept_line = await sales_api.inquiry_timeline(actor, kept.id)
        merge = next(e for e in kept_line.entries if e.kind is sales_api.TimelineKind.MERGE)
        assert (merge.away, merge.other_inquiry_number) == (False, merged.number)
        gone_line = await sales_api.inquiry_timeline(actor, merged.id)
        assert any(e.kind is sales_api.TimelineKind.MERGE and e.away for e in gone_line.entries)

        assert await sales_api.merge_inquiries(actor, kept.id, merged.id) == result  # P-8
        async with session_scope() as session:
            journal = await session.scalar(select(func.count()).select_from(SalesMerge))
        assert journal == 1


async def test_merge_keeps_own_parts_and_refuses_collisions(hotel: Hotel) -> None:
    actor = hotel.group_manager
    kept = await create(hotel, rooms_inquiry(20), actor)
    merged = await create(hotel, rooms_inquiry(20), actor)
    other = await create(hotel, rooms_inquiry(20), actor)
    events = await create(
        hotel,
        sales_api.InquiryCreate.model_validate(
            {"department": "events", "source": "phone", "summary": "Банкет"}
        ),
        hotel.events,
    )
    with tenant_context(hotel.tenant_id):
        await sales_api.save_quote_draft(actor, kept.id, quote_draft(20))
        await sales_api.save_quote_draft(actor, merged.id, quote_draft(20))
        assert await code(sales_api.merge_inquiries(actor, kept.id, merged.id)) == ("ERR-SALES-010")
        assert await code(sales_api.merge_inquiries(actor, kept.id, kept.id)) == "ERR-SALES-010"
        assert await code(sales_api.merge_inquiries(hotel.viewer, kept.id, other.id)) == (
            "ERR-SALES-006"
        )
        assert await code(sales_api.merge_inquiries(actor, kept.id, events.id)) == ("ERR-SALES-001")
        await sales_api.change_inquiry_status(
            actor,
            other.id,
            sales_api.StatusChange(status=sales_api.InquiryStatus.LOST, lost_reason="price"),
        )
        assert await code(sales_api.merge_inquiries(actor, kept.id, other.id)) == ("ERR-SALES-010")
        # Отметка шага есть у обоих — у остающегося своя, у второго остаётся его.
        async with session_scope() as session:
            for row_id in (kept.id, merged.id):
                session.add(SalesMilestone(inquiry_id=row_id, key="hold", value=str(row_id)[:8]))
            session.add(SalesMilestone(inquiry_id=merged.id, key="contract"))
            # Версии теперь только у остающегося — объединение проходит.
            await session.execute(delete(SalesQuote).where(SalesQuote.inquiry_id == merged.id))
        result = await sales_api.merge_inquiries(actor, kept.id, merged.id)
        assert result.moved.get("sales_milestones") == 1
        async with session_scope() as session:
            marks = {
                (row.inquiry_id, row.key, row.value)
                for row in await session.scalars(select(SalesMilestone))
            }
        assert (kept.id, "hold", str(kept.id)[:8]) in marks
        assert (merged.id, "hold", str(merged.id)[:8]) in marks
        assert (kept.id, "contract", None) in marks


async def test_open_rule_tasks_of_the_duplicate_close(hotel: Hotel) -> None:
    actor = hotel.group_manager
    kept = await create(hotel, rooms_inquiry(20), actor)
    merged = await create(hotel, rooms_inquiry(20), actor)
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            session.add(
                SalesTask(
                    rule=sales_api.TaskRule.FIRST_REPLY,
                    rule_key=f"first_reply:{merged.id}",
                    department=sales_api.SalesDepartment.ROOMS,
                    inquiry_id=merged.id,
                    assignee_user_id=actor.user_id,
                    due_at=utc_now() + timedelta(hours=1),
                )
            )
            # Срок группы несёт id второго в ключе — у остающегося проход поставит свою.
            session.add(
                SalesTask(
                    rule=sales_api.TaskRule.GROUP_HOLD,
                    rule_key=f"group_hold:2026-12-20:{merged.id}",
                    department=sales_api.SalesDepartment.ROOMS,
                    inquiry_id=merged.id,
                    assignee_user_id=actor.user_id,
                    due_at=utc_now() + timedelta(hours=1),
                )
            )
        await sales_api.merge_inquiries(actor, kept.id, merged.id)
        async with session_scope() as session:
            tasks = list(await session.scalars(select(SalesTask)))
        assert len(tasks) == 2
        assert all(task.inquiry_id == kept.id and task.done_at is not None for task in tasks)


async def test_merge_clients_moves_every_row(hotel: Hotel) -> None:
    kept_id, _ = await client_with_contact(hotel, "ТОО Ромашка")
    merged_id, contact_id = await client_with_contact(hotel, "Ромашка ТОО")
    actor = hotel.rooms
    with tenant_context(hotel.tenant_id):
        await sales_api.update_client(
            actor, kept_id, sales_api.ClientUpdate(remember="Любят завтрак пораньше")
        )
        await sales_api.update_client(
            actor,
            merged_id,
            sales_api.ClientUpdate(bin_iin="123456789012", remember="Директор — Анна"),
        )
        await sales_api.add_agreement(
            actor,
            merged_id,
            sales_api.AgreementInput(
                number="Д-1", valid_from=hotel_today(), valid_to=hotel_today() + timedelta(days=90)
            ),
        )
        await sales_api.set_client_requisites(
            actor,
            merged_id,
            sales_api.RequisitesInput(
                legal_address="Алматы", iik="KZ123456789012345678", bik="ABCDKZKA", bank_name="Банк"
            ),
        )
    inquiry = await create(
        hotel,
        rooms_inquiry(5, client_id=kept_id, payer_client_id=merged_id, contact_id=None),
    )
    with tenant_context(hotel.tenant_id):
        await sales_api.create_task(
            actor,
            sales_api.TaskCreate(
                text="Позвонить", due_on=hotel_today() + timedelta(days=1), client_id=merged_id
            ),
        )
        before = await _counts("sales_clients", merged_id)
        result = await sales_api.merge_clients(actor, kept_id, merged_id)
        assert await _counts("sales_clients", merged_id) == {}
        after = await _counts("sales_clients", kept_id)
        for table, count in before.items():
            assert after.get(table, 0) >= count, table
        assert set(before) <= set(sales_api.CLIENT_MOVED)
        async with session_scope() as session:
            assert await session.get(SalesClient, merged_id) is None
        client = await sales_api.get_client(actor, kept_id)
        assert client.bin_iin == "123456789012"
        assert client.remember == "Любят завтрак пораньше\n\nДиректор — Анна"
        contacts = await sales_api.list_contacts(actor, kept_id)
        assert contact_id in {c.id for c in contacts}
        assert (await sales_api.get_inquiry(actor, inquiry.id)).payer_client_id == kept_id
        assert (await sales_api.get_client_requisites(actor, kept_id)) is not None
        assert await sales_api.merge_clients(actor, kept_id, merged_id) == result  # P-8


async def test_merge_clients_rules(hotel: Hotel) -> None:
    first, _ = await client_with_contact(hotel, "ТОО Альфа")
    second, _ = await client_with_contact(hotel, "ТОО Альфа Плюс")
    third, _ = await client_with_contact(hotel, "Альфа")
    with tenant_context(hotel.tenant_id):
        await sales_api.update_client(
            hotel.rooms, first, sales_api.ClientUpdate(bin_iin="111111111111")
        )
        await sales_api.update_client(
            hotel.rooms, second, sales_api.ClientUpdate(bin_iin="222222222222")
        )
        assert await code(sales_api.merge_clients(hotel.rooms, first, second)) == "ERR-SALES-006"
        assert await code(sales_api.merge_clients(hotel.viewer, first, third)) == "ERR-SALES-006"
        for client_id, iik in ((first, "KZ000000000000000001"), (third, "KZ000000000000000002")):
            await sales_api.set_client_requisites(
                hotel.rooms,
                client_id,
                sales_api.RequisitesInput(
                    legal_address="Алматы", iik=iik, bik="ABCDKZKA", bank_name="Банк"
                ),
            )
        assert await code(sales_api.merge_clients(hotel.rooms, first, third)) == "ERR-SALES-010"
        merged = await sales_api.merge_clients(hotel.rooms_head, first, second)
        assert merged.kept_id == first
        assert (await sales_api.get_client(hotel.rooms, first)).bin_iin == "111111111111"


async def test_duplicate_hints(hotel: Hotel) -> None:
    client_id, _ = await client_with_contact(hotel, "ТОО Ромашка")
    twin_id, _ = await client_with_contact(hotel, "Ромашка")
    stranger, _ = await client_with_contact(hotel, "ТОО Василёк")
    first = await create(hotel, rooms_inquiry(5, client_id=client_id, days_ahead=30))
    second = await create(hotel, rooms_inquiry(5, client_id=client_id, days_ahead=31))
    far = await create(hotel, rooms_inquiry(5, client_id=client_id, days_ahead=40))
    with tenant_context(hotel.tenant_id):
        hints = await sales_api.inquiry_duplicates(hotel.rooms, second.id)
        assert [h.id for h in hints] == [first.id]
        assert hints[0].reasons == [sales_api.DuplicateReason.SAME_CLIENT_DATES]
        assert await sales_api.inquiry_duplicates(hotel.rooms, far.id) == []

        twins = await sales_api.client_duplicates(hotel.rooms, client_id)
        assert {t.id: t.reasons for t in twins} == {
            twin_id: [sales_api.DuplicateReason.SAME_EMAIL, sales_api.DuplicateReason.SAME_PHONE],
            stranger: [sales_api.DuplicateReason.SAME_EMAIL, sales_api.DuplicateReason.SAME_PHONE],
        }
        assert await code(sales_api.client_duplicates(hotel.viewer, client_id)) == "ERR-SALES-006"


def test_merge_names_every_table_that_points_to_an_inquiry_or_client() -> None:
    inquiry_tables = {table for table, _ in _references("sales_inquiries")}
    assert inquiry_tables - set(sales_api.INQUIRY_MOVED) - set(sales_api.INQUIRY_STAYS) == set()
    assert not set(sales_api.INQUIRY_MOVED) & set(sales_api.INQUIRY_STAYS)
    client_tables = {table for table, _ in _references("sales_clients")}
    assert client_tables - set(sales_api.CLIENT_MOVED) == set()


async def test_duplicate_is_not_counted_in_overview(hotel: Hotel) -> None:
    actor = hotel.rooms_head
    kept = await create(hotel, rooms_inquiry(5, days_ahead=2), hotel.rooms)
    merged = await create(hotel, rooms_inquiry(5, days_ahead=2), hotel.rooms)
    with tenant_context(hotel.tenant_id):
        await sales_api.merge_inquiries(hotel.rooms, kept.id, merged.id)
        overview = await sales_api.department_overview(
            actor, sales_api.SalesDepartment.ROOMS, hotel_today().replace(day=1)
        )
    assert sum(bucket.count for bucket in overview.sources) == 1
    assert overview.lost_reasons == []


async def test_news_inquiry_merges_with_the_client_letter(hotel: Hotel) -> None:
    """Запрос из новости и письмо того же клиента (#1524): новость ведёт к остающемуся, а
    ожидание клиента не пропадает — норма первого ответа идёт от его письма. Отдел уже писал
    сам — источник прежний, ждать нечего."""
    wrote_at = utc_now() - timedelta(hours=3)
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            session.add(news := SalesNewsItem(**_NEWS))
            await session.flush()
            news_id = news.id
        to_rooms = sales_api.NewsInquiry(department=sales_api.SalesDepartment.ROOMS)
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("ENABLE_SALES_NEWS", "true")
            get_settings.cache_clear()
            found = await sales_api.create_inquiry_from_news(hotel.rooms, news_id, to_rooms)
        get_settings.cache_clear()
        letter = await create(hotel, rooms_inquiry(5, received_at=wrote_at), hotel.rooms)

        await sales_api.merge_inquiries(hotel.rooms, found, letter.id)
        kept = await sales_api.get_inquiry(hotel.rooms, found)
        assert (kept.source, kept.received_at) == (sales_api.InquirySource.MAIL, wrote_at)
        assert kept.awaits_first_reply

        # Наоборот: остаётся письмо, новость второго запроса переходит к нему.
        second = await create(hotel, rooms_inquiry(5), hotel.rooms)
        result = await sales_api.merge_inquiries(hotel.rooms, second.id, found)
        assert result.moved["sales_news_items"] == 1
        async with session_scope() as session:
            assert (await session.get_one(SalesNewsItem, news_id)).inquiry_id == second.id

        written = await create(hotel, rooms_inquiry(5, source="news"), hotel.rooms)
        await sales_api.record_first_reply(hotel.rooms, written.id)
        other = await create(hotel, rooms_inquiry(5), hotel.rooms)
        await sales_api.merge_inquiries(hotel.rooms, written.id, other.id)
        kept = await sales_api.get_inquiry(hotel.rooms, written.id)
        assert kept.source is sales_api.InquirySource.NEWS and not kept.awaits_first_reply


_NEWS: dict[str, Any] = {
    "source": "https://city.example.kz/rss",
    "link": "https://city.example.kz/a",
    "link_digest": "a" * 64,
    "title": "Форум логистов",
    "summary": "",
}
