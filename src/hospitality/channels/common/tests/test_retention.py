"""Ретеншн гостевых текстов (issue #42, spec 0032).

Проверяет прогон целиком (`enforce_guest_text_retention`) — так его зовёт
воркер: удаление старых сообщений и опустевших диалогов, обезличивание текстов
заявок, обход всех тенантов, изоляция сбоев.

Возраст строк задаётся сдвигом `created_at`/`updated_at` SQL'ом (канон
test_reminders): ждать реальные дни нельзя, а подменять «сейчас» — значит
проверять не тот код, который поедет. RLS ограничивает UPDATE текущим тенантом.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select, text

from hospitality.channels.common import retention
from hospitality.channels.common.models import (
    Conversation,
    Message,
    MessageContentKind,
    MessageDirection,
    RequestOrigin,
)
from hospitality.channels.common.retention import enforce_guest_text_retention
from hospitality.channels.common.store import ensure_conversation, record_request_origin
from hospitality.modules.documents import api as documents_api
from hospitality.modules.guests import api as guests_api
from hospitality.modules.housekeeping import api as housekeeping_api
from hospitality.modules.mentor import api as mentor_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform import files
from hospitality.platform.files import FilePurpose
from hospitality.platform.models import StaffAction, StaffActionLog, StaffRole
from hospitality.platform.staff_actions import StaffActionRecord, StaffActor, record_staff_action
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.ports.file_storage import FileStoragePort, StoredObjectNotFoundError
from hospitality.shared.tenancy import tenant_context
from tests.test_file_content import make_png
from tests.test_staff_auth import RECEPTION, create_staff_user, unique_login

RETENTION_DAYS = 90
PDF_BYTES = b"%PDF-1.4 test document"
PNG_BYTES = make_png()
OLD = 91  # дней: за границей срока
FRESH = 1  # дней: внутри срока


def _days_ago(days: int) -> datetime:
    return utc_now() - timedelta(days=days)


async def _make_conversation(
    tenant_id: uuid.UUID,
    *,
    external_id: str,
    updated_days_ago: int,
    message_ages_days: tuple[int, ...] = (),
) -> uuid.UUID:
    """Диалог тенанта с сообщениями заданного возраста; вернуть его id.

    Пишется каноническим путём (`ensure_conversation` + INSERT сообщений через
    ORM-модель — тестам общего ядра свои модели доступны), возраст двигается
    SQL'ом после записи.
    """
    with tenant_context(tenant_id):
        conversation_id = await ensure_conversation("telegram", external_id)
        async with session_scope() as session:
            for age_days in message_ages_days:
                session.add(
                    Message(
                        conversation_id=conversation_id,
                        direction=MessageDirection.INBOUND,
                        content_kind=MessageContentKind.TEXT,
                        text=f"реплика {age_days} дн назад",
                        correlation_id="test",
                    )
                )
            await session.flush()
        # Возраст каждого сообщения — отдельным UPDATE по тексту-маркеру.
        async with session_scope() as session:
            for age_days in message_ages_days:
                await session.execute(
                    text(
                        "UPDATE messages SET created_at = :ts "
                        "WHERE conversation_id = :cid AND text = :marker"
                    ),
                    {
                        "ts": _days_ago(age_days),
                        "cid": conversation_id,
                        "marker": f"реплика {age_days} дн назад",
                    },
                )
            await session.execute(
                text("UPDATE conversations SET updated_at = :ts WHERE id = :cid"),
                {"ts": _days_ago(updated_days_ago), "cid": conversation_id},
            )
    return conversation_id


async def _count(tenant_id: uuid.UUID, model: type) -> int:
    with tenant_context(tenant_id):
        async with session_scope() as session:
            return (await session.scalar(select(func.count()).select_from(model))) or 0


async def _make_request(
    tenant_id: uuid.UUID, *, age_days: int, done_with_note: str | None = None
) -> requests_api.ServiceRequestRead:
    """Заявка веб-гостя (с проживанием, spec 0054), «созданная» age_days назад
    (канон test_reminders)."""
    with tenant_context(tenant_id):
        categories = {category.key: category for category in await requests_api.list_categories()}
        category = categories.get("housekeeping")
        if category is None:
            category = await requests_api.create_category(
                requests_api.RequestCategoryCreate(key="housekeeping", name="Уборка")
            )
        request = await requests_api.create_request(
            requests_api.ServiceRequestCreate(
                category_id=category.id,
                origin=requests_api.ServiceRequestOrigin.GUEST_CHAT,
                summary="нужны полотенца",
                details="гость просил два комплекта",
                room_number="305",
            ),
            stay_id=uuid.uuid4(),
        )
        if done_with_note is not None:
            await requests_api.change_request_status(
                request.id, requests_api.RequestStatus.IN_PROGRESS
            )
            await requests_api.change_request_status(
                request.id, requests_api.RequestStatus.DONE, resolution_note=done_with_note
            )
        async with session_scope() as session:
            await session.execute(
                text("UPDATE service_requests SET created_at = :ts WHERE id = :id"),
                {"ts": _days_ago(age_days), "id": request.id},
            )
        return request


async def test_old_messages_are_deleted_fresh_are_kept(demo_tenant: uuid.UUID) -> None:
    """DoD issue #42: сообщения старше срока удаляются, свежие — нет."""
    await _make_conversation(
        demo_tenant, external_id="1", updated_days_ago=FRESH, message_ages_days=(OLD, FRESH)
    )

    stats = await enforce_guest_text_retention(RETENTION_DAYS)

    assert stats.messages_deleted == 1
    assert await _count(demo_tenant, Message) == 1  # свежая реплика жива


async def test_stale_empty_conversation_is_deleted_with_request_origin(
    demo_tenant: uuid.UUID,
) -> None:
    """Пустой давно не обновлявшийся диалог уходит; каскадом — его привязка
    заявки (`request_origins`); согласие — доказательная запись «как у диалога»
    (PII_REGISTRY) — умирает вместе с ним."""
    conversation_id = await _make_conversation(demo_tenant, external_id="1", updated_days_ago=OLD)
    with tenant_context(demo_tenant):
        await record_request_origin(uuid.uuid4(), conversation_id)

    stats = await enforce_guest_text_retention(RETENTION_DAYS)

    assert stats.conversations_deleted == 1
    assert await _count(demo_tenant, Conversation) == 0
    assert await _count(demo_tenant, RequestOrigin) == 0


async def test_conversation_with_fresh_messages_survives(demo_tenant: uuid.UUID) -> None:
    """Живой диалог не трогается: свежие сообщения держат его, даже если сам
    `updated_at` старый (запись сообщений его не обновляет)."""
    await _make_conversation(
        demo_tenant, external_id="1", updated_days_ago=OLD, message_ages_days=(FRESH,)
    )

    stats = await enforce_guest_text_retention(RETENTION_DAYS)

    assert stats.conversations_deleted == 0
    assert await _count(demo_tenant, Conversation) == 1


async def test_recently_updated_empty_conversation_survives(demo_tenant: uuid.UUID) -> None:
    """Пустой, но недавно обновлённый диалог (pending_action, только что данное
    согласие) — жив: `updated_at` внутри срока."""
    await _make_conversation(demo_tenant, external_id="1", updated_days_ago=FRESH)

    stats = await enforce_guest_text_retention(RETENTION_DAYS)

    assert stats.conversations_deleted == 0


async def test_conversation_emptied_by_same_run_is_deleted(demo_tenant: uuid.UUID) -> None:
    """Диалог, чьё последнее сообщение удалено этим же прогоном, уходит сразу
    (spec 0032 §2: порядок «сообщения → диалоги» внутри тенанта)."""
    await _make_conversation(
        demo_tenant, external_id="1", updated_days_ago=OLD, message_ages_days=(OLD, OLD)
    )

    stats = await enforce_guest_text_retention(RETENTION_DAYS)

    assert stats.messages_deleted == 2
    assert stats.conversations_deleted == 1
    assert await _count(demo_tenant, Conversation) == 0


async def test_old_request_texts_are_anonymized_aggregates_survive(
    demo_tenant: uuid.UUID,
) -> None:
    """Свободный текст старой заявки обезличен, агрегаты для отчётов целы
    (решение основателя в issue #42: не удалять — анонимизировать)."""
    request = await _make_request(demo_tenant, age_days=OLD, done_with_note="выдал один комплект")

    stats = await enforce_guest_text_retention(RETENTION_DAYS)

    assert stats.requests_anonymized == 1
    with tenant_context(demo_tenant):
        stored = await requests_api.get_request(request.id)
    assert stored.summary == requests_api.REQUEST_TEXT_ANONYMIZED_PLACEHOLDER
    assert stored.details is None
    assert stored.resolution_note is None
    # Обезличенная заявка не ведёт к проживанию человека (spec 0054 §3).
    assert request.stay_id is not None
    assert stored.stay_id is None
    # Отчёты живут: статус, категория, комната, дневной номер не тронуты.
    assert stored.status is requests_api.RequestStatus.DONE
    assert stored.category_id == request.category_id
    assert stored.room_number == "305"
    assert stored.daily_number == request.daily_number


async def test_fresh_request_texts_are_kept(demo_tenant: uuid.UUID) -> None:
    """Свежая заявка нетронута — обезличивание только за границей срока; статус
    роли не играет (обезличивается и открытая, если стара)."""
    fresh = await _make_request(demo_tenant, age_days=FRESH)
    stale_open = await _make_request(demo_tenant, age_days=OLD)

    stats = await enforce_guest_text_retention(RETENTION_DAYS)

    assert stats.requests_anonymized == 1
    with tenant_context(demo_tenant):
        stored_fresh = await requests_api.get_request(fresh.id)
        stored_stale = await requests_api.get_request(stale_open.id)
    assert stored_fresh.summary == "нужны полотенца"
    assert fresh.stay_id is not None
    assert stored_fresh.stay_id == fresh.stay_id
    assert stored_stale.summary == requests_api.REQUEST_TEXT_ANONYMIZED_PLACEHOLDER
    assert stored_stale.status is requests_api.RequestStatus.NEW


async def test_run_is_idempotent(demo_tenant: uuid.UUID) -> None:
    """P-8: повторный прогон не находит работы — все счётчики нулевые."""
    await _make_conversation(
        demo_tenant, external_id="1", updated_days_ago=OLD, message_ages_days=(OLD,)
    )
    await _make_request(demo_tenant, age_days=OLD)

    first = await enforce_guest_text_retention(RETENTION_DAYS)
    second = await enforce_guest_text_retention(RETENTION_DAYS)

    assert first.messages_deleted == 1
    assert second == retention.RetentionRunStats(
        tenants=1,
        messages_deleted=0,
        conversations_deleted=0,
        requests_anonymized=0,
        staff_actions_deleted=0,
        turnover_notes_cleared=0,
        guest_files_deleted=0,
        unanswered_questions_deleted=0,
        act_requests_anonymized=0,
        act_requests_abandoned_deleted=0,
        mentor_messages_deleted=0,
        mentor_summaries_cleared=0,
        mentor_ideas_deleted=0,
        room_service_orders_detached=0,
        room_service_orders_abandoned_deleted=0,
        table_bookings_detached=0,
        table_bookings_abandoned_deleted=0,
        showroom_requests_anonymized=0,
        showroom_requests_abandoned_deleted=0,
        feedback_comments_cleared=0,
        memos_deleted=0,
        staff_help_unanswered_deleted=0,
        staff_problem_reports_deleted=0,
        stays_deleted=0,
        guests_deleted=0,
        consent_records_deleted=0,
        erased_staff_records_cleared=0,
        sales_inquiries_anonymized=0,
        sales_clients_anonymized=0,
        sales_contacts_deleted=0,
        sales_substitutions_deleted=0,
        sales_receipts_anonymized=0,
        sales_messages_deleted=0,
        sales_attachments_deleted=0,
        sales_rooming_rows_deleted=0,
        sales_tasks_deleted=0,
        sales_targets_deleted=0,
        sales_news_deleted=0,
    )


async def test_staff_action_log_shares_the_guest_text_term(demo_tenant: uuid.UUID) -> None:
    """Spec 0041 §2.5: у журнала изменений свой срок не заведён — строки старше
    срока текстов гостей уходят тем же прогоном, свежие остаются, счётчик —
    в итогах прогона, повторный прогон ничего не находит."""
    staff_login = unique_login()
    actor = StaffActor(
        user_id=await create_staff_user(
            staff_login, tenant_id=demo_tenant, role=StaffRole.STAFF, service_keys=RECEPTION
        ),
        display_name="Test Staff",
        login=staff_login,
    )
    with tenant_context(demo_tenant):
        async with session_scope() as session:
            for room, age_days in (("old", OLD), ("fresh", FRESH)):
                record_staff_action(
                    session,
                    actor,
                    StaffActionRecord(action=StaffAction.STAY_CHECKED_IN, room_number=room),
                )
                (row,) = list(session.new)
                assert isinstance(row, StaffActionLog)
                row.occurred_at = _days_ago(age_days)
                await session.flush()

    first = await enforce_guest_text_retention(RETENTION_DAYS)
    second = await enforce_guest_text_retention(RETENTION_DAYS)

    assert first.staff_actions_deleted == 1
    assert second.staff_actions_deleted == 0
    with tenant_context(demo_tenant):
        async with session_scope() as session:
            rooms = list(await session.scalars(select(StaffActionLog.room_number)))
    assert rooms == ["fresh"]


async def test_turnover_notes_share_the_guest_text_term(demo_tenant: uuid.UUID) -> None:
    """Spec 0046 §8: замечание хаускипинга о номере может пересказывать гостя —
    старое обнуляется тем же прогоном, свежее остаётся, путь номера живёт."""
    with tenant_context(demo_tenant):
        ids = {}
        for room in ("old", "fresh"):
            ids[room] = (await housekeeping_api.report_checkout(room)).turnover.id
            await housekeeping_api.change_turnover_status(
                ids[room], housekeeping_api.TurnoverStatus.INSPECTED, inspection_note="Минибар"
            )
        async with session_scope() as session:
            await session.execute(
                text("UPDATE room_turnovers SET created_at = :at WHERE id = :id"),
                {"at": _days_ago(OLD), "id": ids["old"]},
            )

    first = await enforce_guest_text_retention(RETENTION_DAYS)
    second = await enforce_guest_text_retention(RETENTION_DAYS)

    assert first.turnover_notes_cleared == 1
    assert second.turnover_notes_cleared == 0
    with tenant_context(demo_tenant):
        old = await housekeeping_api.get_turnover(ids["old"])
        fresh = await housekeeping_api.get_turnover(ids["fresh"])
    assert old.inspection_note is None
    assert old.status is housekeeping_api.TurnoverStatus.INSPECTED
    assert fresh.inspection_note == "Минибар"


async def test_mentor_texts_share_the_guest_text_term(demo_tenant: uuid.UUID) -> None:
    """Spec 0048 §4: вопрос сотрудника «Наставнику» может назвать гостя — старая
    реплика уходит тем же прогоном, свежая остаётся."""
    user_id = await create_staff_user(
        unique_login(), tenant_id=demo_tenant, role=StaffRole.STAFF, service_keys=RECEPTION
    )
    with tenant_context(demo_tenant):
        await mentor_api.append_messages(
            user_id,
            mentor_api.ConversationMode.ASK,
            [
                mentor_api.NewMentorMessage(
                    role=mentor_api.MessageRole.USER, text=text_, created_at=_days_ago(age)
                )
                for text_, age in (("старый", OLD), ("свежий", FRESH))
            ],
        )

    first = await enforce_guest_text_retention(RETENTION_DAYS)
    second = await enforce_guest_text_retention(RETENTION_DAYS)

    assert (first.mentor_messages_deleted, second.mentor_messages_deleted) == (1, 0)
    with tenant_context(demo_tenant):
        conversation = await mentor_api.get_conversation(user_id, mentor_api.ConversationMode.ASK)
    assert conversation is not None
    assert [m.text for m in conversation.messages] == ["свежий"]


async def test_feedback_comments_share_the_guest_text_term(demo_tenant: uuid.UUID) -> None:
    """Spec 0076 §4.5: комментарий гостя к оценке — его текст; старый обнуляется по
    времени комментария, оценка остаётся, свежий не трогается. Строки — сырым SQL:
    таблица модуля feedback каналу недоступна (R-5), а путь оценки проверен в модуле."""
    with tenant_context(demo_tenant):
        async with session_scope() as session:
            for comment, age in (("старый", OLD), ("свежий", FRESH)):
                await session.execute(
                    text(
                        "INSERT INTO request_feedback (id, tenant_id, request_id, category_id, "
                        "rating, comment, comment_at, created_at, updated_at) VALUES (:id, "
                        ":tenant, :request, :category, 'down', :comment, :at, :at, :at)"
                    ),
                    {
                        "id": uuid.uuid4(),
                        "tenant": demo_tenant,
                        "request": uuid.uuid4(),
                        "category": uuid.uuid4(),
                        "comment": comment,
                        "at": _days_ago(age),
                    },
                )

    first = await enforce_guest_text_retention(RETENTION_DAYS)
    second = await enforce_guest_text_retention(RETENTION_DAYS)

    assert (first.feedback_comments_cleared, second.feedback_comments_cleared) == (1, 0)
    with tenant_context(demo_tenant):
        async with session_scope() as session:
            rows = (
                await session.execute(
                    text("SELECT rating, comment FROM request_feedback ORDER BY comment_at")
                )
            ).all()
    assert [tuple(row) for row in rows] == [("down", None), ("down", "свежий")]


async def test_complaint_texts_share_the_guest_text_term(demo_tenant: uuid.UUID) -> None:
    """Spec 0119 §9: слова гостя и связь с ним у старого дела обнуляются, причина и номер
    остаются. Строки — сырым SQL: таблица модуля feedback каналу недоступна (R-5)."""
    with tenant_context(demo_tenant):
        async with session_scope() as session:
            for number, age in ((1, OLD), (2, FRESH)):
                await session.execute(
                    text(
                        "INSERT INTO complaints (id, tenant_id, number, source, client_key, text, "
                        "cause, severity, stay_id, card_request_id, created_at, updated_at) "
                        "VALUES (:id, :tenant, :number, 'guest_chat', :key, 'шумно', 'noise', "
                        "'normal', :stay, :card, :at, :at)"
                    ),
                    {
                        "id": uuid.uuid4(),
                        "tenant": demo_tenant,
                        "number": number,
                        "key": f"key-{number}",
                        "stay": uuid.uuid4(),
                        "card": uuid.uuid4(),
                        "at": _days_ago(age),
                    },
                )

    first = await enforce_guest_text_retention(RETENTION_DAYS)
    second = await enforce_guest_text_retention(RETENTION_DAYS)

    assert (first.complaint_texts_cleared, second.complaint_texts_cleared) == (1, 0)
    with tenant_context(demo_tenant):
        async with session_scope() as session:
            rows = (
                await session.execute(
                    text(
                        "SELECT number, cause, text, stay_id IS NULL FROM complaints "
                        "ORDER BY number"
                    )
                )
            ).all()
    assert [tuple(row) for row in rows] == [
        (1, "noise", None, True),
        (2, "noise", "шумно", False),
    ]


async def test_guest_files_share_the_guest_text_term(
    demo_tenant: uuid.UUID, fake_file_storage: FileStoragePort
) -> None:
    """Spec 0047 §6 + spec 0032: документ и фото к заявке старше срока уходят
    тем же прогоном — файл из хранилища и строка; свежий документ остаётся, а
    старое фото блюда не трогается (его срок — пока живёт позиция меню)."""
    with tenant_context(demo_tenant):
        old_document = await files.store_upload(FilePurpose.GUEST_DOCUMENT, PDF_BYTES, "old.pdf")
        old_photo = await files.store_upload(FilePurpose.REQUEST_PHOTO, PNG_BYTES, "lamp.png")
        old_menu = await files.store_upload(FilePurpose.MENU_PHOTO, PNG_BYTES, "plov.png")
        fresh_document = await files.store_upload(FilePurpose.GUEST_DOCUMENT, PDF_BYTES, "new.pdf")
        async with session_scope() as session:
            await session.execute(
                text("UPDATE uploaded_files SET created_at = :at WHERE id = ANY(:ids)"),
                {"at": _days_ago(OLD), "ids": [old_document.id, old_photo.id, old_menu.id]},
            )
            old_guest_keys = list(
                await session.scalars(
                    select(files.UploadedFile.storage_key).where(
                        files.UploadedFile.id.in_([old_document.id, old_photo.id])
                    )
                )
            )

    first = await enforce_guest_text_retention(RETENTION_DAYS)
    second = await enforce_guest_text_retention(RETENTION_DAYS)

    assert first.guest_files_deleted == 2
    assert second.guest_files_deleted == 0
    with tenant_context(demo_tenant):
        async with session_scope() as session:
            left = set(await session.scalars(select(files.UploadedFile.id)))
        assert left == {old_menu.id, fresh_document.id}
        assert (await files.read_file(fresh_document.id)).data == PDF_BYTES
        assert (await files.read_file(old_menu.id)).data
    # Ушла не только строка: объектов гостя в хранилище тоже нет.
    for storage_key in old_guest_keys:
        with pytest.raises(StoredObjectNotFoundError):
            await fake_file_storage.get(storage_key)


async def test_all_tenants_are_walked_even_without_config(
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    """P-4 + spec 0032 §3: прогон обходит всех тенантов (оба без конфига —
    онбординг не завершён), работая с каждым под его `tenant_context`; свежие
    данные соседа не задеты."""
    tenant_a, tenant_b = two_tenants
    await _make_conversation(
        tenant_a, external_id="a", updated_days_ago=OLD, message_ages_days=(OLD,)
    )
    await _make_conversation(
        tenant_b, external_id="b", updated_days_ago=FRESH, message_ages_days=(FRESH,)
    )

    stats = await enforce_guest_text_retention(RETENTION_DAYS)

    assert stats.tenants == 2
    assert stats.messages_deleted == 1
    assert await _count(tenant_a, Message) == 0
    assert await _count(tenant_b, Message) == 1


async def test_failure_on_one_tenant_does_not_stop_the_others(
    two_tenants: tuple[uuid.UUID, uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Сбой на одном отеле логируется ERR-CHANNEL-004 и не отменяет ретеншн у
    остальных: обещание политики дано каждому гостю."""
    broken, healthy = two_tenants
    await _make_conversation(
        healthy, external_id="h", updated_days_ago=OLD, message_ages_days=(OLD,)
    )

    original = retention._enforce_tenant

    async def failing_for_broken(
        tenant_id: uuid.UUID, cutoff: datetime
    ) -> retention.RetentionRunStats:
        if tenant_id == broken:
            raise RuntimeError("connection reset")
        return await original(tenant_id, cutoff)

    monkeypatch.setattr(retention, "_enforce_tenant", failing_for_broken)

    stats = await enforce_guest_text_retention(RETENTION_DAYS)  # не бросает

    assert stats.messages_deleted == 1
    assert await _count(healthy, Message) == 0


async def test_act_requests_are_anonymized_and_abandoned_ones_deleted(
    demo_tenant: uuid.UUID, fake_file_storage: FileStoragePort
) -> None:
    """Шаг 7 (spec 0049 §3): запрос АВР старше срока теряет шифртексты, строка
    живёт; запрос без заявки старше суток уходит вместе с файлом."""
    with tenant_context(demo_tenant):
        await requests_api.create_category(
            requests_api.RequestCategoryCreate(key="accounting", name="Бухгалтерия")
        )
        checked_in = await guests_api.check_in(
            guests_api.StayCheckIn(room_number="512", check_out_at=utc_now() + timedelta(days=2))
        )

        def form(bill_to: str) -> documents_api.ActRequestSubmit:
            return documents_api.ActRequestSubmit(
                stay_id=checked_in.stay.id,
                guest_identity_id=uuid.uuid4(),
                client_key=uuid.uuid4().hex,
                language="ru",
                bill_to=bill_to,
            )

        old = await documents_api.submit_act_request(form("ТОО Старая"), [])
        abandoned = await documents_api.submit_act_request(
            form("ТОО Брошенная"), [documents_api.UploadInput(filename="a.png", data=PNG_BYTES)]
        )
        async with session_scope() as session:
            await session.execute(
                text("UPDATE act_requests SET created_at = :at WHERE id = :id"),
                {"at": _days_ago(OLD), "id": old.id},
            )
            # Брошенный: процесс упал до заявки — её нет, отметки тоже.
            await session.execute(
                text(
                    "UPDATE act_requests SET created_at = :at, request_created = false "
                    "WHERE id = :id"
                ),
                {"at": _days_ago(2), "id": abandoned.id},
            )
            await session.execute(
                text("DELETE FROM service_requests WHERE id = :id"), {"id": abandoned.request_id}
            )

    first = await enforce_guest_text_retention(RETENTION_DAYS)
    second = await enforce_guest_text_retention(RETENTION_DAYS)

    assert (first.act_requests_anonymized, first.act_requests_abandoned_deleted) == (1, 1)
    assert (second.act_requests_anonymized, second.act_requests_abandoned_deleted) == (0, 0)
    with tenant_context(demo_tenant):
        async with session_scope() as session:
            left = (
                await session.execute(
                    text("SELECT id, guest_input_ciphertext, anonymized_at FROM act_requests")
                )
            ).all()
            files_left = await session.scalar(select(func.count()).select_from(files.UploadedFile))
    assert [(row.id, row.guest_input_ciphertext) for row in left] == [(old.id, None)]
    assert left[0].anonymized_at is not None
    assert files_left == 0
