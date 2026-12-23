"""Записки не копятся — экраны (spec 0077 §14.3–§14.4, #1381).

«Напомнить» по HTTP: автор видит, у кого записка стоит (должностью, без неё — именем), жмёт —
пуш подписанту с номером, без заголовка; повтор в тот же день — 409, на карточке «Уже
напоминали сегодня в …». На вопросе — спросивший напоминает автору, автор видит строку без
кнопки. Утреннее уведомление: только в рабочий день и не раньше часа отеля, одна рассылка на
сутки, только тем, кого ждут, без заголовков записок.
"""

# ruff: noqa: F811
from __future__ import annotations

import json
import uuid
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from httpx import AsyncClient
from sqlalchemy import update

from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import StaffRole, TenantMembership
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.staff_portal import memos_digest, memos_waiting
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.tests.conftest import PortalHotel
from hospitality.staff_portal.tests.test_memos_screens import (
    API,
    MEMOS,
    SAME_ORIGIN,
    TITLE,
    RecordingPush,
    _confirmed,
    _draft,
    _hotel,
    _member,
    _phone,
    _pushes,
    app,  # noqa: F401  (фикстура для pytest)
    fake_push,  # noqa: F401  (фикстура для pytest)
    shared_redis,  # noqa: F401  (фикстура для pytest)
    stand,  # noqa: F401  (фикстура для pytest)
)

ALMATY = ZoneInfo("Asia/Almaty")


async def _job_title(user_id: uuid.UUID, title: str) -> None:
    async with platform_session_scope() as session:
        await session.execute(
            update(TenantMembership)
            .where(TenantMembership.user_id == user_id)
            .values(job_title=title)
        )


async def test_remind_over_http(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, fake_push: RecordingPush
) -> None:
    await _hotel(portal_hotel.tenant_id)
    author, signer, boss = stand["author"], stand["signer"], stand["boss"]
    stranger = stand["stranger"]
    author_id = await _member(author, portal_hotel, "Айгуль Автор")
    signer_id = await _member(signer, portal_hotel, "Дана Подписант")
    boss_id = await _member(boss, portal_hotel, "Ерлан Старший", StaffRole.SENIOR)
    await _member(stranger, portal_hotel, "Посторонний")
    await _job_title(signer_id, "Главный инженер")
    author_phone = await _phone(portal_hotel.tenant_id, author_id)
    signer_phone = await _phone(portal_hotel.tenant_id, signer_id)
    memo_id = await _draft(author, boss_id, [signer_id])
    assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"

    card = (await author.get(f"{MEMOS}/{memo_id}")).text
    assert "Ждёт подписи: Главный инженер · меньше часа" in card
    assert memos_waiting.REMIND_BUTTON in card and "data-memo-remind " in card
    assert memos_waiting.REMIND_BUTTON not in (await signer.get(f"{MEMOS}/{memo_id}")).text

    url = f"{API}/{memo_id}/remind"
    assert (await stranger.post(url, json={}, headers=SAME_ORIGIN)).status_code == 404
    assert (await signer.post(url, json={}, headers=SAME_ORIGIN)).status_code == 409  # не его шаг
    reminded = await author.post(url, json={}, headers=SAME_ORIGIN)
    assert reminded.status_code == 200, reminded.text
    push = _pushes(fake_push, signer_phone)[-1]
    assert push["body"].startswith("Напоминание: СЗ-") and push["body"].endswith("вашей подписи")
    assert TITLE not in json.dumps(push)
    again = await author.post(url, json={}, headers=SAME_ORIGIN)
    assert again.status_code == 409 and again.json()["error"]["code"] == "ERR-MEMO-002"
    card = (await author.get(f"{MEMOS}/{memo_id}")).text
    assert "Уже напоминали сегодня в " in card
    assert f'data-done="{memos_waiting.REMIND_DONE}" disabled' in card

    asked = await signer.post(
        f"{API}/{memo_id}/question", json={"text": "Какой поставщик?"}, headers=SAME_ORIGIN
    )
    assert asked.status_code == 200, asked.text
    author_card = (await author.get(f"{MEMOS}/{memo_id}")).text
    assert "Ждёт вашего ответа на вопрос: Главный инженер · меньше часа" in author_card
    assert "data-memo-remind" not in author_card
    signer_card = (await signer.get(f"{MEMOS}/{memo_id}")).text
    assert "Ждёт ответа автора: Айгуль Автор · меньше часа" in signer_card
    assert texts.WAITING_ANSWER not in signer_card  # строка с возрастом вместо неё
    assert (await signer.post(url, json={}, headers=SAME_ORIGIN)).status_code == 200
    assert _pushes(fake_push, author_phone)[-1]["body"].endswith("ждёт вашего ответа")


def _next_weekday(weekday: int, at: time) -> datetime:
    """Ближайший такой день недели после сегодняшнего, время — по Алматы."""
    day = utc_now().astimezone(ALMATY).date() + timedelta(days=1)
    while day.weekday() != weekday:
        day += timedelta(days=1)
    return datetime.combine(day, at, tzinfo=ALMATY)


async def _digest_at(monkeypatch: pytest.MonkeyPatch, moment: datetime) -> int:
    monkeypatch.setattr("hospitality.staff_portal.memos_digest.utc_now", lambda: moment)
    return await memos_digest.send_memo_digests()


async def test_morning_digest(
    stand: dict[str, AsyncClient],
    portal_hotel: PortalHotel,
    fake_push: RecordingPush,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tuesday = _next_weekday(1, time(9, 5))
    monday = tuesday - timedelta(days=1)
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            portal_hotel.tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                memos_enabled=True,
                holidays=(monday.date(),),
                memo_digest_local_time="09:00",
            ),
        )
    author, signer, boss = stand["author"], stand["signer"], stand["boss"]
    author_id = await _member(author, portal_hotel, "Айгуль Автор")
    signer_id = await _member(signer, portal_hotel, "Дана Подписант")
    boss_id = await _member(boss, portal_hotel, "Ерлан Старший", StaffRole.SENIOR)
    author_phone = await _phone(portal_hotel.tenant_id, author_id)
    signer_phone = await _phone(portal_hotel.tenant_id, signer_id)
    memo_id = await _draft(author, boss_id, [signer_id])
    assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"
    fake_push.sent.clear()

    assert await _digest_at(monkeypatch, tuesday - timedelta(days=3)) == 0  # суббота
    assert await _digest_at(monkeypatch, monday) == 0  # праздник отеля
    assert await _digest_at(monkeypatch, tuesday - timedelta(minutes=10)) == 0  # 08:55
    assert fake_push.sent == []
    assert await _digest_at(monkeypatch, tuesday) == 1
    [push] = _pushes(fake_push, signer_phone)
    assert push["body"].startswith("Вас ждёт 1 записка, уже ")
    assert push["title"] == texts.PUSH_TITLE and TITLE not in json.dumps(push)
    assert push["url"].endswith("/memos/waiting")
    assert _pushes(fake_push, author_phone) == []  # автора ничего не ждёт
    assert await _digest_at(monkeypatch, tuesday + timedelta(hours=1)) == 0  # одна на сутки
    assert len(_pushes(fake_push, signer_phone)) == 1
    # Утро среды воркер простоял: в 12:05 и вечером «утреннее» не догоняет (#1700).
    wednesday = tuesday + timedelta(days=1)
    assert await _digest_at(monkeypatch, wednesday + timedelta(hours=3)) == 0
    assert await _digest_at(monkeypatch, wednesday + timedelta(hours=12)) == 0
    assert len(_pushes(fake_push, signer_phone)) == 1


def test_digest_text_forms() -> None:
    now = datetime(2026, 12, 9, 9, 0, tzinfo=ALMATY)
    two_days = now - timedelta(days=2, hours=3)
    assert memos_waiting.digest_text(1, now - timedelta(hours=5), now) == (
        "Вас ждёт 1 записка, уже 5 ч"
    )
    assert memos_waiting.digest_text(3, two_days, now) == (
        "Вас ждут 3 записки, самая старая — 2 дня"
    )
    assert memos_waiting.digest_text(5, two_days, now).startswith("Вас ждут 5 записок")
    assert memos_waiting.digest_text(21, two_days, now).startswith("Вас ждёт 21 записка")
