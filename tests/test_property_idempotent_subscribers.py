"""Тесты на свойства: идемпотентность подписчиков доменных событий (P-8, ADR-005, #1207).

Доставка outbox — at-least-once: воркер, упавший между вызовом подписчика и записью
исхода, доставит то же событие ещё раз, когда истечёт аренда (`shared/events.py`).
Здесь Hypothesis строит жизнь заявок гостя из Telegram и веб-чата — создание, переходы
статусов, «Готово» с примечанием, возврат в работу, — эскалации, недоставленные
реплики и канарейку; события идут настоящим конвейером outbox к подписчикам воркера.
Затем уже доставленные события доставляются снова — любые, в любом порядке, любое
число раз, — и эффект сверяется: что ушло в Telegram и что лежит в базе. Свойство:
повтор не меняет ничего.

Подписчики — те же, что регистрирует воркер (`register_subscribers`), с Fake-отправителем
и Fake-моделью; сверка с `EXPECTED_SUBSCRIBERS` (`test_worker_subscribers.py`) не даст
новому подписчику пройти мимо этого теста. Вне его — `NOT_REDELIVERED` с причиной.

Падение печатает сценарий-контрпример и блоб `@reproduce_failure`; сценарий переносят
обычным тест-примером к тестам подписчика.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any, NamedTuple

import asyncpg
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import select, update

from hospitality.ai.escalation import EscalationContext, EscalationReason
from hospitality.ai.gateway.api import MockLlmProvider
from hospitality.ai.tools.escalate_to_staff import ERR_AI_STAFF_REQUESTED
from hospitality.channels.base import MessageKind, NormalizedMessage
from hospitality.channels.common.events import publish_escalation
from hospitality.channels.common.store import (
    ensure_conversation,
    insert_inbound_message,
    record_request_origin,
)
from hospitality.channels.telegram import notifications as telegram_notifications
from hospitality.channels.telegram import redelivery as telegram_redelivery
from hospitality.channels.telegram import reopen_notice as telegram_reopen_notice
from hospitality.channels.telegram.tests.conftest import RecordingSender
from hospitality.channels.web.documents import messages as act_request_messages
from hospitality.channels.web.menu import messages as room_service_messages
from hospitality.channels.web.table import messages as table_booking_messages
from hospitality.modules.requests import api as requests_api
from hospitality.modules.table_booking import api as table_booking_api
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.events import CanaryCreated, echo_canary_created
from hospitality.platform.models import Tenant, TenantIsolationCanary
from hospitality.shared import events
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.events import OutboxEvent, deliver_pending_events, publish, subscribe
from hospitality.shared.tenancy import tenant_context
from tests.conftest import database_dsn
from tests.test_worker_subscribers import EXPECTED_SUBSCRIBERS

# События, повтор которых этот тест не строит, — с причиной.
NOT_REDELIVERED = {
    # Повтор доставки — повтор сообщения основателю, осознанно: дубль безвреден,
    # пропуск — нет (spec 0044 §6, `platform/superadmin_alerts.py`).
    "staff.superadmin_acted",
    # Рождается загрузкой документа гостем, подписчик — песочница разбора и модель
    # по фото (spec 0049 Р-4); в сценарий не входит, как и заказ и бронь —
    # docs/later/2026-12-02-pr1247-p8-property-orders.md.
    "act_request.submitted",
    # Дожим ответа в WhatsApp (spec 0102 §4.1) — копия канона `telegram_reply.undelivered`
    # с той же опорой на ключ исходящего; повтор доставки — в тестах канала
    # (`channels/whatsapp/tests/test_redelivery.py`), сценарий здесь без диалога WhatsApp.
    "whatsapp_reply.undelivered",
    # Алерт о дневном потолке исходящих WhatsApp (spec 0102 §4.6) — как у суперадмина:
    # повтор доставки — повтор алерта команде, дубль безвреден, пропуск — нет.
    "whatsapp_outbound.ceiling_reached",
    # Задачи продаж по событию (spec 0098 §8, #1514): повтор доставки второй задачи не ставит —
    # `rule_key` UNIQUE в отеле; повтор — в тестах модуля (`sales/tests/test_task_rules.py`),
    # в сценарии заявок гостя событий продаж нет.
    "sales_quote.status_changed",
    "sales_receipt.recorded",
    # Письмо отдела продаж клиенту (spec 0100 §3): ключ повтора — `Message-ID` из id строки,
    # повтор доставки — в тестах модуля (`modules/sales/tests/test_mail_send.py`: письмо
    # уходит один раз); сценарий здесь без «Продаж».
    "sales_mail.queued",
    # Онлайн-оплата заказа в номер (spec 0112 §5): повтор доставки второй отметки и второй
    # строки журнала не даёт — `mark_request_paid_online` отвечает `already_marked`; повтор —
    # в тестах модуля (`room_service/tests/test_online_payment.py`), в сценарии заказов нет.
    # Второй подписчик и оплата на другую сумму — ссылка вехи «Продаж» (spec 0100 §6): ключ
    # поступления — id платежа, повтор — `sales/tests/test_payment_links.py`.
    "payment.succeeded",
    "payment.amount_differs",
    # Жалобы (spec 0119 §5, §6): дел в сценарии заявок нет. Повтор вопроса гостю гасит ключ
    # карточки дела, повтор перевода — уже записанный перевод; оба — в тестах подписчиков:
    # `channels/telegram/tests/test_complaint_question.py`,
    # `ai/tests/test_complaint_translation.py`.
    "complaint.opened",
    "complaint.resolved",
    # Выезд гостя с открытым хвостом (spec 0103 §5): повтор доставки второй отметки не ставит —
    # обновляется только пустой `guest_left_at`; повтор — в тестах модуля
    # (`shift_handover/tests/test_tails.py`,
    # `test_checkout_marks_once_and_the_next_guest_does_not_inherit`), в сценарии выездов нет.
    "stay.checked_out",
}
STAFF_CHAT = "staff-default"
CHATS = {"telegram": "100", "web": "w-1"}
REOPEN = "reopen"


class NewRequest(NamedTuple):
    """Гость просит в чате: заявка из диалога канала."""

    channel: str
    category: str
    language: str | None  # язык гостя на заявке; None — язык отеля


class Move(NamedTuple):
    """Переход заявки — один из допустимых из её нынешнего статуса."""

    request: int  # номер заявки сценария, по модулю их числа
    choice: int  # какой из допустимых переходов, по модулю их числа; «reopen» — возврат
    by_guest: bool
    with_note: bool  # «Готово» с примечанием — частичное выполнение (spec 0030)


class Escalate(NamedTuple):
    channel: str


class Undelivered(NamedTuple):
    text: str


class Canary(NamedTuple):
    note: str


class Deliver(NamedTuple):
    """Воркер доставляет накопленное — посреди сценария, а не только в конце."""


Action = NewRequest | Move | Escalate | Undelivered | Canary | Deliver

actions = st.lists(
    st.one_of(
        st.builds(
            NewRequest,
            channel=st.sampled_from(sorted(CHATS)),
            category=st.sampled_from(("housekeeping", "maintenance")),
            language=st.sampled_from((None, "ru", "en")),
        ),
        st.builds(
            Move,
            request=st.integers(0, 3),
            choice=st.integers(0, 2),
            by_guest=st.booleans(),
            with_note=st.booleans(),
        ),
        st.builds(Escalate, channel=st.sampled_from(sorted(CHATS))),
        st.builds(Undelivered, text=st.sampled_from(("Ваш номер готов", "Готово"))),
        st.builds(Canary, note=st.sampled_from(("a", "b"))),
        st.just(Deliver()),
    ),
    min_size=1,
    max_size=14,
)


@pytest.fixture
def sender() -> RecordingSender:
    """Подписчики воркера (`register_subscribers`) с Fake-отправителем и Fake-моделью.

    Реестр восстановит после теста автофикстура `_isolated_event_subscribers`."""
    events._subscribers.clear()
    events._event_types.clear()
    recording = RecordingSender()
    model = MockLlmProvider(text="Перевод")
    subscribe(CanaryCreated, echo_canary_created)
    telegram_notifications.register(
        sender=recording, default_staff_chat_id=STAFF_CHAT, translate_provider=model
    )
    telegram_reopen_notice.register(sender=recording, translate_provider=model)
    telegram_redelivery.register(sender=recording)
    act_request_messages.register()
    room_service_messages.register()
    table_booking_messages.register()
    subscribe(requests_api.RequestStatusChanged, table_booking_api.withdraw_answer_on_reopen)
    return recording


def test_redelivery_property_covers_every_worker_subscriber(sender: RecordingSender) -> None:
    registered = {
        name: sorted(f"{handler.__module__}.{handler.__qualname__}" for handler in handlers)
        for name, handlers in events._subscribers.items()
    }
    expected = {
        name: handlers
        for name, handlers in EXPECTED_SUBSCRIBERS.items()
        if name not in NOT_REDELIVERED
    }
    assert registered == expected


@pytest.fixture
async def owner(
    canonical_database: None, migrated_database_name: str
) -> AsyncIterator[asyncpg.Connection]:
    """Соединение роли владельца схемы — снимок всей базы мимо RLS (только чтение)."""
    connection = await asyncpg.connect(database_dsn(migrated_database_name))
    try:
        yield connection
    finally:
        await connection.close()


async def _snapshot(owner: asyncpg.Connection, sender: RecordingSender) -> dict[str, Any]:
    """Эффект целиком: каждая строка базы, кроме самой очереди outbox, и всё отправленное."""
    tables = [
        row["tablename"]
        for row in await owner.fetch(
            "SELECT tablename FROM pg_tables WHERE schemaname = current_schema()"
        )
        if row["tablename"] not in {"outbox_events", "alembic_version"}
    ]
    effect: dict[str, Any] = {
        table: sorted(repr(tuple(row)) for row in await owner.fetch(f'SELECT * FROM "{table}"'))
        for table in tables
    }
    effect["telegram"] = (
        list(sender.sent),
        list(sender.markups),
        list(sender.keyboard_edits),
        list(sender.text_edits),
        list(sender.toasts),
    )
    return effect


async def _new_hotel() -> uuid.UUID:
    async with platform_session_scope() as session:
        tenant = Tenant(slug=f"prop-{uuid.uuid4().hex[:12]}", name="Hotel")
        session.add(tenant)
        await session.flush()
        await store_tenant_config(
            session,
            tenant.id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                staff_chats_by_category={"housekeeping": "staff-hk"},
            ),
        )
        return tenant.id


class _Scenario:
    """Состояние сценария внутри одного отеля: диалоги гостя и его заявки."""

    def __init__(self) -> None:
        self.conversations: dict[str, uuid.UUID] = {}
        self.categories: dict[str, uuid.UUID] = {}
        self.requests: list[uuid.UUID] = []

    async def setup(self) -> None:
        for key in ("housekeeping", "maintenance"):
            category = await requests_api.create_category(
                requests_api.RequestCategoryCreate(key=key, name=key)
            )
            self.categories[key] = category.id
        for channel, chat in CHATS.items():
            self.conversations[channel] = await ensure_conversation(channel, chat)

    async def _inbound(self, channel: str, text: str) -> uuid.UUID:
        message_id = await insert_inbound_message(
            self.conversations[channel],
            NormalizedMessage(
                channel=channel,
                chat_id=CHATS[channel],
                external_message_id=uuid.uuid4().hex,
                idempotency_key=f"{channel}:{uuid.uuid4()}",
                kind=MessageKind.TEXT,
                text=text,
            ),
            correlation_id="property",
        )
        assert message_id is not None
        return message_id

    async def play(self, action: Action) -> None:
        match action:
            case NewRequest(channel, category, language):
                await self._inbound(channel, "уберите номер")
                request = await requests_api.create_request(
                    requests_api.ServiceRequestCreate(
                        category_id=self.categories[category],
                        origin=requests_api.ServiceRequestOrigin.GUEST_CHAT,
                        summary="уберите номер",
                        room_number="305",
                        guest_language=language,
                    )
                )
                await record_request_origin(request.id, self.conversations[channel])
                self.requests.append(request.id)
            case Move() if self.requests:
                await self._move(self.requests[action.request % len(self.requests)], action)
            case Escalate(channel):
                message_id = await self._inbound(channel, "позовите человека")
                await publish_escalation(
                    self.conversations[channel],
                    message_id,
                    chat_id=CHATS[channel],
                    guest_message="позовите человека",
                    escalation=EscalationContext(
                        reason=EscalationReason.GUEST_REQUESTED_STAFF,
                        error_code=ERR_AI_STAFF_REQUESTED,
                    ),
                )
            case Undelivered(text):
                await telegram_redelivery.queue_undelivered_reply(
                    self.conversations["telegram"], CHATS["telegram"], text, idempotency_key=None
                )
            case Canary(note):
                async with session_scope() as session:
                    canary = TenantIsolationCanary(note=note)
                    session.add(canary)
                    await session.flush()
                    await publish(session, CanaryCreated(canary_id=canary.id, note=note))
            case Deliver():
                await _deliver_all()

    async def _move(self, request_id: uuid.UUID, move: Move) -> None:
        status = (await requests_api.get_request(request_id)).status
        targets: list[requests_api.RequestStatus | str] = [
            *sorted(requests_api.STATUS_TRANSITIONS[status])
        ]
        if status is requests_api.RequestStatus.DONE:
            targets.append(REOPEN)
        if not targets:
            return
        target = targets[move.choice % len(targets)]
        initiator = requests_api.RequestInitiator.GUEST if move.by_guest else None
        if not isinstance(target, requests_api.RequestStatus):  # REOPEN
            # Возврат вправе отказать (сутки, предел возвратов) — как кнопка, сценарий идёт дальше.
            with contextlib.suppress(AppError):
                await requests_api.reopen_request(request_id, initiator=initiator)
            return
        done = target is requests_api.RequestStatus.DONE
        await requests_api.change_request_status(
            request_id,
            target,
            initiator=initiator,
            resolution_note="полотенец нет" if move.with_note and done else None,
        )


async def _deliver_all() -> None:
    while await deliver_pending_events():
        pass


async def _delivered_events(hotel_id: uuid.UUID) -> list[uuid.UUID]:
    """События отеля после доставки; упавший подписчик — падение здесь, с его ошибкой."""
    async with platform_session_scope() as session:
        rows = (
            await session.execute(
                select(OutboxEvent.id, OutboxEvent.event_name, OutboxEvent.last_error)
                .where(OutboxEvent.tenant_id == hotel_id)
                .order_by(OutboxEvent.occurred_at, OutboxEvent.id)
            )
        ).all()
    assert all(error is None for _id, _name, error in rows), rows
    return [event_id for event_id, _name, _error in rows]


async def _redeliver(event_id: uuid.UUID) -> None:
    """Повтор, как после падения воркера до записи исхода: строка снова не доставлена."""
    async with platform_session_scope() as session:
        await session.execute(
            update(OutboxEvent).where(OutboxEvent.id == event_id).values(processed_at=None)
        )
    assert await deliver_pending_events() == 1


@settings(max_examples=20)
@given(script=actions, data=st.data())
async def test_redelivered_events_change_nothing(
    owner: asyncpg.Connection, sender: RecordingSender, script: list[Action], data: st.DataObject
) -> None:
    def draw_repeats(delivered: list[uuid.UUID]) -> list[uuid.UUID]:
        # Каждое событие — ещё раз в случайном порядке, и сверх того любые — сколько угодно раз.
        return data.draw(st.permutations(delivered), label="each once") + data.draw(
            st.lists(st.sampled_from(delivered), max_size=6), label="extra"
        )

    await _assert_redelivery_changes_nothing(owner, sender, script, draw_repeats)


async def test_reopen_chain_redelivered_changes_nothing(
    owner: asyncpg.Connection, sender: RecordingSender
) -> None:
    """Цепочка «заявка из Telegram → в работу → „Готово“ → возврат» руками: случайный
    `Move` до неё доходит редко, и мутация «убрать дубль поправки» проходила зелёной
    (docs/later 2026-12-02-pr1247-p8-multistep, #1689). Повтор — каждое событие дважды."""
    script: list[Action] = [
        NewRequest("telegram", "housekeeping", None),
        Move(request=0, choice=1, by_guest=False, with_note=False),  # new → in_progress
        Move(request=0, choice=1, by_guest=False, with_note=False),  # in_progress → done
        Deliver(),  # «выполнена» ушла гостю — поправке есть что поправлять
        Move(request=0, choice=0, by_guest=False, with_note=False),  # done → reopen
    ]
    await _assert_redelivery_changes_nothing(
        owner, sender, script, lambda delivered: [*delivered, *delivered]
    )
    reopened = [text for chat, text in sender.sent if chat == CHATS["telegram"]]
    assert len(reopened) == 2 and "ещё не выполнена" in reopened[1]


async def _assert_redelivery_changes_nothing(
    owner: asyncpg.Connection,
    sender: RecordingSender,
    script: list[Action],
    repeats_of: Callable[[list[uuid.UUID]], list[uuid.UUID]],
) -> None:
    hotel_id = await _new_hotel()
    scenario = _Scenario()
    with tenant_context(hotel_id):
        await scenario.setup()
        for action in script:
            await scenario.play(action)
    await _deliver_all()
    delivered = await _delivered_events(hotel_id)
    if not delivered:
        return
    before = await _snapshot(owner, sender)

    for event_id in repeats_of(delivered):
        await _redeliver(event_id)

    # Подписчик, упавший на повторе, откатывает свою транзакцию — база и чат те же, а в
    # бою событие уходит в повторы и dead-letter (ERR-EVENTS-002): его след — `last_error`.
    await _delivered_events(hotel_id)
    after = await _snapshot(owner, sender)
    changed = {key for key in before if before[key] != after[key]}
    assert changed == set(), {key: (before[key], after[key]) for key in changed}
