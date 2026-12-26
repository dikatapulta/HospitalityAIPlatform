"""Напоминание об «Уроке дня» на телефон (spec 0114 §8, §12 PR 3; #1617).

Идёт настоящим проходом `run_push_sweep`, как его зовёт воркер; служба пуша — Fake-адаптер.
Часы подменены только у шага урока: «сейчас» — заданное время отеля (Алматы). Помощники — из
`test_push_sweep.py` и тестов модуля `mentor`.
"""

# ruff: noqa: F811

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from structlog.testing import capture_logs

from hospitality.integrations.web_push import FakeWebPushAdapter
from hospitality.modules.mentor import api as mentor_api
from hospitality.modules.mentor.tests.conftest import (
    LESSON_CHAPTERS,
    answer_lesson,
    assign_lesson,
    check_translations,
    lesson_codex,
)
from hospitality.platform.config import mutate_tenant_config
from hospitality.platform.models import AiRecipient, StaffRole, StaffSession
from hospitality.platform.staff_logins import staff_acted_since
from hospitality.shared.db import platform_session_scope
from hospitality.shared.ports.web_push import PushDelivery, PushOutcome, PushTarget, set_web_push
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import lesson_push, push_sweep
from hospitality.staff_portal.tests.conftest import store_hotel_config
from hospitality.staff_portal.tests.test_queue import _make_request
from tests.test_push_sweep import (  # noqa: F401  (фикстура-реимпорт)
    HOUSEKEEPING,
    RECEPTION,
    _hotel,
    _journal,
    _phone,
    _sweep,
    _titles,
    fake_push,
)
from tests.test_staff_auth import create_staff_user, unique_login

ZONE = ZoneInfo("Asia/Almaty")
NOON = datetime(2026, 12, 25, 12, tzinfo=ZONE)
TODAY = NOON.date()
KEY = "lesson:2026-12-25"


class _Clock:
    now = NOON


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    clock = _Clock()
    monkeypatch.setattr(lesson_push, "utc_now", lambda: clock.now)
    return clock


async def _lesson_flag(tenant_id: uuid.UUID, **flags: bool) -> None:
    async with platform_session_scope() as session:
        await mutate_tenant_config(session, tenant_id, lambda c: c.model_copy(update=flags))


async def _lesson_hotel(slug: str) -> uuid.UUID:
    """Отель с включённым уроком: кодекс и глава «Консьерж» (две статьи) — всем."""
    tenant_id = await _hotel(slug)
    await store_hotel_config(tenant_id)
    await _lesson_flag(tenant_id, mentor_enabled=True, mentor_lesson_enabled=True)
    with tenant_context(tenant_id):
        await lesson_codex()
        await assign_lesson(["Консьерж"])
    return tenant_id


@pytest.fixture
async def hotel(canonical_database: None, fake_push: FakeWebPushAdapter, clock: _Clock) -> Any:
    return await _lesson_hotel("lesson-hotel")


async def _acted(user_id: uuid.UUID, at: datetime, *, used: datetime | None = None) -> None:
    async with platform_session_scope() as session:
        session.add(
            StaffSession(
                user_id=user_id,
                token_hash=uuid.uuid4().hex,
                last_used_at=used or at,
                last_acted_at=at,
                expires_at=at + timedelta(days=30),
                remembered=True,
            )
        )


async def _employee(
    hotel: uuid.UUID,
    name: str,
    *,
    services: tuple[str, ...] = RECEPTION,
    consents: tuple[AiRecipient, ...] = (AiRecipient.OPENAI,),
    acted: datetime | None = NOON - timedelta(hours=3),
) -> tuple[uuid.UUID, str]:
    """Сотрудник с телефоном, прошедшим первое включение; `acted` — его действие в кабинете."""
    user_id = await create_staff_user(
        unique_login(),
        tenant_id=hotel,
        role=StaffRole.STAFF,
        service_keys=services,
        ai_consents=consents,
    )
    endpoint = await _phone(hotel, user_id, name)
    await _sweep()
    if acted is not None:
        await _acted(user_id, acted)
    return user_id, endpoint


async def test_employee_on_shift_is_called_once_a_day(
    hotel: uuid.UUID, fake_push: FakeWebPushAdapter, clock: _Clock
) -> None:
    """Одно уведомление в день, без номера и названия статьи; назавтра — новое."""
    user_id, phone = await _employee(hotel, "phone")
    await _sweep()
    await _sweep()

    (sent,) = fake_push.sent
    assert json.loads(sent.payload) == {
        "title": "Урок дня",
        "body": "2 вопроса по стандартам отеля, около двух минут",
        "url": "/staff/lesson-hotel/mentor/lesson",
        "tag": "mentor-lesson",
    }
    assert await _journal(hotel) == {user_id: {KEY}}

    clock.now = NOON + timedelta(days=1)
    await _sweep()
    assert len(fake_push.sent) == 1  # выходной: сегодня в кабинете ещё не был
    await _acted(user_id, clock.now - timedelta(hours=1))
    await _sweep()
    await _sweep()
    assert _titles(fake_push, phone) == ["Урок дня"] * 2
    assert await _journal(hotel) == {user_id: {"lesson:2026-12-26"}}


async def test_call_comes_in_the_language_of_the_lesson(
    hotel: uuid.UUID, fake_push: FakeWebPushAdapter
) -> None:
    """Выбран казахский (spec 0116 §6): слова уведомления — казахские, пока у отеля есть
    проверенный перевод; соседу с русским — русские."""
    chosen, phone = await _employee(hotel, "kazakh", acted=None)
    other, neighbour = await _employee(hotel, "russian", acted=None)
    await _lesson_flag(hotel, mentor_kazakh_enabled=True)
    with tenant_context(hotel):
        await mentor_api.set_learner_language(chosen, mentor_api.LearnerLanguage.KK)
        await lesson_codex(kazakh="Такси")
        await check_translations(chosen, "2")
    for user_id in (chosen, other):
        await _acted(user_id, NOON - timedelta(hours=3))
    await _sweep()
    sent = {push.endpoint: json.loads(push.payload) for push in fake_push.sent}
    assert (sent[phone]["title"], sent[phone]["body"]) == (
        "Күн сабағы",
        "Қонақүй стандарттары бойынша 2 сұрақ, шамамен екі минут",
    )
    assert sent[neighbour]["title"] == "Урок дня"


@pytest.mark.parametrize(
    ("hour", "minute", "called"), [(10, 59, 0), (11, 0, 1), (19, 59, 1), (20, 0, 0)]
)
async def test_only_from_eleven_to_twenty_by_hotel_clock(
    hotel: uuid.UUID,
    fake_push: FakeWebPushAdapter,
    clock: _Clock,
    hour: int,
    minute: int,
    called: int,
) -> None:
    await _employee(hotel, "phone", acted=NOON.replace(hour=0, minute=1))
    clock.now = NOON.replace(hour=hour, minute=minute)
    await _sweep()
    assert len(fake_push.sent) == called


async def test_open_tab_on_a_day_off_does_not_call(
    hotel: uuid.UUID, fake_push: FakeWebPushAdapter
) -> None:
    """Вкладку оставили открытой: опрос сегодня был, действия — нет (n8 ревью PR #1704)."""
    yesterday = NOON.replace(hour=0) - timedelta(minutes=1)
    user_id, _ = await _employee(hotel, "phone", acted=None)
    await _acted(user_id, yesterday, used=NOON)
    await _sweep()
    assert fake_push.sent == [] and await _journal(hotel) == {}


async def test_without_consent_mark_nobody_is_called(
    hotel: uuid.UUID, fake_push: FakeWebPushAdapter
) -> None:
    """Раздел без отметки «Наставник» закрыт (n2 ревью PR #1704); чужая отметка не в счёт."""
    await _employee(hotel, "none", consents=())
    await _employee(hotel, "other", consents=(AiRecipient.ANTHROPIC,))
    await _sweep()
    assert fake_push.sent == [] and await _journal(hotel) == {}


async def test_passed_or_unassigned_lesson_does_not_call(
    canonical_database: None, fake_push: FakeWebPushAdapter, clock: _Clock
) -> None:
    hotel = await _lesson_hotel("lesson-passed")
    with tenant_context(hotel):
        await mentor_api.archive_lesson_assignment(
            (await mentor_api.list_lesson_assignments())[0].id
        )
        await assign_lesson(["Консьерж"], RECEPTION)
    passed, _ = await _employee(hotel, "passed", acted=None)
    await _employee(hotel, "maid", services=HOUSEKEEPING)
    with tenant_context(hotel):
        for number in ("2", "3"):
            await answer_lesson(
                passed, number, mentor_api.QuizGrade.CORRECT, TODAY, services=RECEPTION
            )
    await _acted(passed, NOON)
    await _sweep()
    assert fake_push.sent == []
    assert await _journal(hotel) == {passed: {KEY}}  # до завтра урок больше не читается


async def test_started_lesson_says_how_many_questions_are_left(
    hotel: uuid.UUID, fake_push: FakeWebPushAdapter
) -> None:
    user_id, _ = await _employee(hotel, "phone")
    with tenant_context(hotel):
        await answer_lesson(user_id, "2", mentor_api.QuizGrade.WRONG, TODAY)
    await _sweep()
    assert json.loads(fake_push.sent[0].payload)["body"] == "Остался 1 вопрос по стандартам отеля"


async def test_new_codex_edition_does_not_call_again(
    hotel: uuid.UUID, fake_push: FakeWebPushAdapter
) -> None:
    """Загрузка кодекса сбросила непройденный урок (§5) — второго уведомления за день нет."""
    await _employee(hotel, "phone")
    await _sweep()
    with tenant_context(hotel):
        await lesson_codex(LESSON_CHAPTERS | {"Швейцар": [("Дверь", "Дверь открывают гостю.")]})
    await _sweep()
    assert len(fake_push.sent) == 1


@pytest.mark.parametrize("flag", ["mentor_enabled", "mentor_lesson_enabled"])
async def test_switched_off_hotel_is_silent_and_neighbour_is_not(
    hotel: uuid.UUID, fake_push: FakeWebPushAdapter, flag: str
) -> None:
    other = await _lesson_hotel("lesson-other")
    await _lesson_flag(hotel, **{flag: False})
    _, silent = await _employee(hotel, "silent")
    _, called = await _employee(other, "called")
    await _sweep()
    assert _titles(fake_push, silent) == [] and _titles(fake_push, called) == ["Урок дня"]


async def test_undelivered_reminder_is_retried_with_its_own_ttl(
    hotel: uuid.UUID, clock: _Clock
) -> None:
    class Push(FakeWebPushAdapter):
        ttls: list[int]

        async def send(
            self, target: PushTarget, payload: bytes, *, ttl_seconds: int
        ) -> PushDelivery:
            self.ttls.append(ttl_seconds)
            return await super().send(target, payload, ttl_seconds=ttl_seconds)

    push = Push()
    push.ttls = []
    set_web_push(push)  # прежний адаптер вернёт `fake_push`
    _, phone = await _employee(hotel, "phone")
    push.set_outcome(phone, PushOutcome.FAILED)
    await _sweep()
    assert await _journal(hotel) == {}
    push.set_outcome(phone, PushOutcome.DELIVERED)
    await _sweep()
    await _sweep()
    assert push.ttls == [4 * 3600] * 2
    assert _titles(push, phone) == ["Урок дня"]


async def test_lesson_failure_does_not_hold_requests(
    hotel: uuid.UUID, fake_push: FakeWebPushAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Шаг урока упал — заявки зовут, а кого сегодня уже звали, второй раз не позовут."""
    user_id, phone = await _employee(hotel, "phone", services=HOUSEKEEPING)
    await _sweep()

    async def broken(*_: object) -> set[uuid.UUID]:
        raise RuntimeError("database is away")

    monkeypatch.setattr(lesson_push, "staff_acted_since", broken)
    request = await _make_request(hotel)
    with capture_logs() as logs:
        stats = await _sweep()
        await _sweep()
    assert stats.tenants_failed == 0
    failed = [entry for entry in logs if entry["event"] == "staff_push.lesson_failed"]
    assert [entry["log_level"] for entry in failed] == ["error", "warning"]
    assert failed[0]["error_code"] == push_sweep.ERR_PUSH_SWEEP_FAILED
    assert KEY in (await _journal(hotel))[user_id]

    monkeypatch.setattr(lesson_push, "staff_acted_since", staff_acted_since)
    await _sweep()
    assert _titles(fake_push, phone) == ["Урок дня", f"Новая заявка #{request.daily_number}"]


async def test_acted_since_takes_the_latest_session_of_each_employee(hotel: uuid.UUID) -> None:
    here, _ = await _employee(hotel, "here", acted=NOON)
    gone, _ = await _employee(hotel, "gone", acted=NOON - timedelta(days=2))
    await _acted(here, NOON - timedelta(days=5))
    assert await staff_acted_since([here, gone], NOON) == {here}
    assert await staff_acted_since([gone], NOON) == set()
    assert await staff_acted_since([], NOON) == set()
