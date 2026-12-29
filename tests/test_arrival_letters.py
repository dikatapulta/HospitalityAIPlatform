"""Письмо до заезда — шаг `send_arrival_invites` (spec 0101 §6, #1553).

Отчёт кладёт Fake PMS, письма ложатся в «Отправленные» Fake-ящика, часы двигает тест
(`arrival_letters.Clock`). Отказ от писем по ссылке — `test_arrival_letter_optout.py`,
место шага в воркере — `test_worker_arrivals.py`.
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text, update

from hospitality.integrations.mailbox import FakeMailboxAdapter
from hospitality.integrations.pms import FakePmsAdapter
from hospitality.modules.prearrival import api as prearrival_api
from hospitality.modules.prearrival.letter_texts import render_letter
from hospitality.modules.prearrival.models import ArrivalInvite, LinkDelivery, MessageState
from hospitality.shared.config import get_settings
from hospitality.shared.db import session_scope
from hospitality.shared.ports.mailbox import OutgoingMail, SentMail
from hospitality.shared.tenancy import tenant_context
from tests.arrival_letters import (  # noqa: F401  (фикстуры для pytest)
    ARRIVAL,
    EMAIL,
    MAILBOX,
    Clock,
    booking,
    clock,
    configure,
    field_key,
    letters,
    letters_hotel,
    recipients,
    report,
)
from tests.conftest import (  # noqa: F401  (реимпорт общих фикстур для pytest)
    canonical_database,
    fake_mailbox,
    migrated_database_name,
)
from tests.prearrival_hotel import (  # noqa: F401  (фикстуры для pytest)
    add_hotel,
    invite_links,
    invites,
    pms,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
send = prearrival_api.send_arrival_invites


class Alerts(list[str]):
    """Канал команды: тексты алертов по порядку."""

    async def __call__(self, message: str) -> None:
        self.append(message)


async def state_of(hotel: uuid.UUID, ref: str) -> MessageState:
    return (await invites(hotel))[ref].message_state


# --- Одно письмо на бронь ----------------------------------------------------


async def test_one_letter_the_day_before_and_none_on_repeat(
    pms: FakePmsAdapter, fake_mailbox: FakeMailboxAdapter, letters_hotel: uuid.UUID, clock: Clock
) -> None:
    ref = "NO 100200"  # с пробелом: в случайном токене ссылки не встретится
    clock.at(11, 59)
    await report(pms, letters_hotel, clock, booking(ref, lang="ru"))
    assert await send() == 0  # час письма ещё не пришёл

    clock.at(12, 0)
    assert await send() == 1
    assert [await send(), await send()] == [0, 0]
    await report(pms, letters_hotel, clock, booking(ref, lang="ru"))
    clock.at(12, 0, day=ARRIVAL)
    assert await send() == 0  # новый отчёт и новый день — письмо уже было

    (mail,) = letters(fake_mailbox, letters_hotel)
    assert mail.to_addresses == (EMAIL,)
    assert mail.subject == "hotel-letters: ждём вас 14 января"
    invite = (await invites(letters_hotel))[ref]
    (link,) = await invite_links(letters_hotel, invite.id)
    url = next(line for line in mail.text.splitlines() if line.startswith("http"))
    token = url.rsplit("/b/", 1)[1]
    assert url.endswith(f"/w/hotel-letters/b/{token}")
    assert mail.list_unsubscribe == f"{url}/letters"
    assert mail.text.endswith(f"\n\nНе присылать такие письма: {url}/letters\n")
    assert link.token_hash == prearrival_api.hash_arrival_token(token)
    assert (link.delivered_via, link.revoked_at) == (LinkDelivery.EMAIL, None)
    assert invite.message_state is MessageState.SENT
    assert ref not in mail.text + mail.subject  # номера брони в письме нет


async def test_address_stays_out_of_the_tables(
    pms: FakePmsAdapter, fake_mailbox: FakeMailboxAdapter, letters_hotel: uuid.UUID, clock: Clock
) -> None:
    await report(pms, letters_hotel, clock, booking("A1"))
    await send()

    with tenant_context(letters_hotel):
        async with session_scope() as session:
            rows = [
                str(row)
                for table in ("arrival_invites", "arrival_links", "prearrival_sync_state")
                for row in await session.execute(text(f"SELECT * FROM {table}"))  # noqa: S608
            ]
    assert len(rows) == 3
    assert not any(EMAIL in row for row in rows)
    assert len((await invites(letters_hotel))["A1"].email_hmac or "") == 64


async def test_late_booking_is_written_at_once_but_not_in_quiet_hours(
    pms: FakePmsAdapter, fake_mailbox: FakeMailboxAdapter, letters_hotel: uuid.UUID, clock: Clock
) -> None:
    clock.at(20, 59)
    await report(pms, letters_hotel, clock, booking("EVENING", "evening@example.com"))
    assert await send() == 1

    clock.at(21, 0)
    await report(pms, letters_hotel, clock, booking("NIGHT", "night@example.com"))
    assert await send() == 0
    clock.at(8, 59, day=ARRIVAL)
    await report(pms, letters_hotel, clock, booking("NIGHT", "night@example.com"))
    assert await send() == 0
    clock.at(9, 0, day=ARRIVAL)
    assert await send() == 1  # в день заезда — ещё не поздно
    assert recipients(fake_mailbox, letters_hotel) == ["evening@example.com", "night@example.com"]


async def test_guest_in_house_and_yesterdays_booking_get_nothing(
    pms: FakePmsAdapter, fake_mailbox: FakeMailboxAdapter, letters_hotel: uuid.UUID, clock: Clock
) -> None:
    clock.at(12, 5, day=ARRIVAL)
    await report(
        pms,
        letters_hotel,
        clock,
        booking("HOUSE"),
        booking("LATE", "late@example.com", arrival=ARRIVAL - timedelta(days=1)),
    )
    with tenant_context(letters_hotel):
        async with session_scope() as session:
            await session.execute(
                update(ArrivalInvite)
                .where(ArrivalInvite.booking_ref == "HOUSE")
                .values(stay_seen_at=clock.now)
            )
    assert await send() == 0
    assert letters(fake_mailbox, letters_hotel) == []


# --- Кому не пишем -----------------------------------------------------------


async def test_no_address_opted_out_and_shared_address_are_skipped(
    pms: FakePmsAdapter, fake_mailbox: FakeMailboxAdapter, letters_hotel: uuid.UUID, clock: Clock
) -> None:
    with tenant_context(letters_hotel):
        await prearrival_api.add_letter_optout("Refused@Example.com")
    await report(
        pms,
        letters_hotel,
        clock,
        booking("NONE", None),
        booking("CYRILLIC", "гость@example.com"),
        booking("REFUSED", "refused@example.com"),
        *(booking(f"AGENT{n}", "Agent@example.com" if n else "agent@example.com") for n in "012"),
        *(booking(f"PAIR{n}", "pair@example.com") for n in "12"),
    )

    assert await send() == 2

    assert recipients(fake_mailbox, letters_hotel) == ["pair@example.com"] * 2
    found = await invites(letters_hotel)
    assert {ref for ref, i in found.items() if i.message_state is MessageState.SKIPPED} == {
        "NONE",
        "CYRILLIC",
        "REFUSED",
        "AGENT0",
        "AGENT1",
        "AGENT2",
    }


async def test_address_added_later_gets_its_letter(
    pms: FakePmsAdapter,
    fake_mailbox: FakeMailboxAdapter,
    letters_hotel: uuid.UUID,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Решение «не пишем» — до следующего отчёта; тот же отчёт почту второй раз не открывает."""
    reads = 0
    fetch = pms.fetch_arrival_contacts

    async def counted(tenant_id: uuid.UUID) -> Any:
        nonlocal reads
        reads += 1
        return await fetch(tenant_id)

    monkeypatch.setattr(pms, "fetch_arrival_contacts", counted)
    await report(pms, letters_hotel, clock, booking("A1", None))
    assert [await send(), await send(), await send()] == [0, 0, 0]
    assert reads == 1

    clock.forward(hours=1)
    await report(pms, letters_hotel, clock, booking("A1"))
    assert [await send(), await send()] == [1, 0]
    assert reads == 2


async def test_day_old_report_or_one_not_applied_yet_gives_no_address(
    pms: FakePmsAdapter, fake_mailbox: FakeMailboxAdapter, letters_hotel: uuid.UUID, clock: Clock
) -> None:
    await report(pms, letters_hotel, clock, booking("A1"))
    pms.set_arrivals(letters_hotel, [booking("A1", "other@example.com")], taken_at=clock.now)
    assert await send() == 0  # новый файл сверка ещё не применила

    await prearrival_api.sync_arrivals_from_pms()
    clock.forward(days=1)
    assert await send() == 0
    assert await state_of(letters_hotel, "A1") is MessageState.NONE


# --- Отказ транспорта и неясный исход ----------------------------------------


async def test_refused_letter_is_retried_three_times_with_new_links(
    pms: FakePmsAdapter, fake_mailbox: FakeMailboxAdapter, letters_hotel: uuid.UUID, clock: Clock
) -> None:
    await report(pms, letters_hotel, clock, booking("A1"))
    fake_mailbox.set_available(False)
    for minutes in (0, 9, 1, 29, 1, 59, 1, 10, 60):  # попытки — в 0, 10, 40 и 100 минут
        clock.forward(minutes=minutes)
        assert await send() == 0

    invite = (await invites(letters_hotel))["A1"]
    links = await invite_links(letters_hotel, invite.id)
    assert (invite.message_state, invite.message_attempts) == (MessageState.FAILED, 4)
    assert len({link.token_hash for link in links}) == 4
    assert all(link.revoked_at is not None for link in links)

    fake_mailbox.set_available(True)
    clock.at(12, 0, day=ARRIVAL)
    assert await send() == 0  # повторы кончились — у гостя остаётся листок


async def test_retry_delivers_once_and_never_after_two_hours(
    pms: FakePmsAdapter, fake_mailbox: FakeMailboxAdapter, letters_hotel: uuid.UUID, clock: Clock
) -> None:
    await report(pms, letters_hotel, clock, booking("A1"), booking("B1", "b@example.com"))
    fake_mailbox.set_available(False)
    await send()
    fake_mailbox.set_available(True)
    fake_mailbox.reject_next_send(letters_hotel, MAILBOX)
    clock.forward(minutes=10)
    assert await send() == 1  # первому отказали снова, второе ушло
    clock.forward(hours=2)
    assert await send() == 0

    assert recipients(fake_mailbox, letters_hotel) == ["b@example.com"]
    found = await invites(letters_hotel)
    alive = [
        link for link in await invite_links(letters_hotel, found["B1"].id) if not link.revoked_at
    ]
    assert len(alive) == 1


@pytest.mark.parametrize("delivered", [True, False])
async def test_unclear_outcome_is_not_retried_and_link_lives(
    pms: FakePmsAdapter,
    fake_mailbox: FakeMailboxAdapter,
    letters_hotel: uuid.UUID,
    clock: Clock,
    delivered: bool,
) -> None:
    await report(pms, letters_hotel, clock, booking("A1"))
    fake_mailbox.break_next_send(
        letters_hotel, MAILBOX, delivered=delivered, sent_folder_readable=False
    )
    assert await send() == 0
    clock.forward(minutes=30)
    assert await send() == 0

    invite = (await invites(letters_hotel))["A1"]
    (link,) = await invite_links(letters_hotel, invite.id)
    assert (invite.message_state, link.revoked_at) == (MessageState.UNKNOWN, None)
    assert len(letters(fake_mailbox, letters_hotel)) == int(delivered)


async def test_adapter_crash_and_dead_process_leave_unknown(
    pms: FakePmsAdapter,
    fake_mailbox: FakeMailboxAdapter,
    letters_hotel: uuid.UUID,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def crash(*args: object, **kwargs: object) -> SentMail:
        raise RuntimeError("socket died")

    await report(pms, letters_hotel, clock, booking("A1"), booking("DEAD", "dead@example.com"))
    with tenant_context(letters_hotel):
        async with session_scope() as session:  # процесс упал посреди письма
            await session.execute(
                update(ArrivalInvite)
                .where(ArrivalInvite.booking_ref == "DEAD")
                .values(message_state=MessageState.SENDING, message_at=clock.now)
            )
    with monkeypatch.context() as patch:
        patch.setattr(fake_mailbox, "send_message", crash)
        assert await send() == 0
    assert await state_of(letters_hotel, "DEAD") is MessageState.SENDING

    clock.forward(minutes=11)
    assert await send() == 0
    assert await state_of(letters_hotel, "A1") is MessageState.UNKNOWN
    assert await state_of(letters_hotel, "DEAD") is MessageState.UNKNOWN
    assert letters(fake_mailbox, letters_hotel) == []


# --- Режимы и предохранители -------------------------------------------------


async def test_off_and_dry_run_never_touch_the_mailbox(
    pms: FakePmsAdapter,
    fake_mailbox: FakeMailboxAdapter,
    letters_hotel: uuid.UUID,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def forbidden(*args: object, **kwargs: object) -> SentMail:
        raise AssertionError("порт почты не зовётся")

    await report(pms, letters_hotel, clock, booking("A1"), booking("B1", None))
    with monkeypatch.context() as patch:
        patch.setattr(fake_mailbox, "send_message", forbidden)
        await configure(letters_hotel, messages="off")
        assert await send() == 0
        assert await state_of(letters_hotel, "A1") is MessageState.NONE

        await configure(letters_hotel, messages="dry_run")
        assert [await send(), await send()] == [0, 0]
    invite = (await invites(letters_hotel))["A1"]
    assert (invite.message_state, invite.email_hmac) == (MessageState.DRY_RUN, None)
    assert await invite_links(letters_hotel, invite.id) == []
    assert await state_of(letters_hotel, "B1") is MessageState.SKIPPED

    await configure(letters_hotel, messages="auto")
    assert [await send(), await send()] == [1, 0]  # письма ещё не было — теперь уходит


async def test_daily_cap_holds_the_whole_pass_and_alerts_once(
    pms: FakePmsAdapter, fake_mailbox: FakeMailboxAdapter, letters_hotel: uuid.UUID, clock: Clock
) -> None:
    alerts = Alerts()
    await configure(letters_hotel, daily_cap=2)
    first = [booking("A1", "a@example.com")]
    await report(pms, letters_hotel, clock, *first)
    assert await send(alert_sender=alerts) == 1

    many = [booking(f"B{n}", f"b{n}@example.com") for n in range(2)]
    await report(pms, letters_hotel, clock, *first, *many)
    assert [await send(alert_sender=alerts) for _ in range(2)] == [0, 0]  # 1 + 2 больше двух
    assert len(letters(fake_mailbox, letters_hotel)) == 1
    assert len(alerts) == 1
    assert alerts[0].startswith("🔴")
    assert prearrival_api.ERR_PREARRIVAL_LETTERS_OVER_CAP in alerts[0]

    await configure(letters_hotel, daily_cap=3)
    assert await send(alert_sender=alerts) == 2
    assert len(alerts) == 2 and alerts[1].startswith("✅")


async def test_failing_transport_alerts_once_and_recovers(
    pms: FakePmsAdapter, fake_mailbox: FakeMailboxAdapter, letters_hotel: uuid.UUID, clock: Clock
) -> None:
    alerts = Alerts()
    rows = [booking(f"A{n}", f"a{n}@example.com") for n in range(5)]
    await report(pms, letters_hotel, clock, *rows)
    fake_mailbox.reject_next_send(letters_hotel, MAILBOX)
    assert await send(alert_sender=alerts) == 4
    assert alerts == []  # один из пяти — ровно 20 %

    fake_mailbox.reject_next_send(letters_hotel, MAILBOX)
    clock.forward(minutes=10)
    assert await send(alert_sender=alerts) == 0
    assert await send(alert_sender=alerts) == 0  # писать некому — эпизод идёт дальше
    assert len(alerts) == 1 and prearrival_api.ERR_PREARRIVAL_LETTERS_FAILING in alerts[0]

    clock.forward(minutes=30)
    assert await send(alert_sender=alerts) == 1
    assert len(alerts) == 2 and alerts[1].startswith("✅")


async def test_changed_or_missing_key_stops_letters(
    pms: FakePmsAdapter,
    fake_mailbox: FakeMailboxAdapter,
    letters_hotel: uuid.UUID,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alerts = Alerts()
    await report(pms, letters_hotel, clock, booking("A1"))
    assert await send(alert_sender=alerts) == 1

    await report(pms, letters_hotel, clock, booking("A1"), booking("B1", "b@example.com"))
    for value in ("bmV3LWtleS1uZXcta2V5LW5ldy1rZXktbmV3LWtleSE=", ""):
        monkeypatch.setenv("FILE_ENCRYPTION_KEY", value)
        get_settings.cache_clear()
        assert await send(alert_sender=alerts) == 0
    assert len(alerts) == 1
    assert prearrival_api.ERR_PREARRIVAL_LETTERS_KEY_CHANGED in alerts[0]

    monkeypatch.undo()
    get_settings.cache_clear()
    assert len(letters(fake_mailbox, letters_hotel)) == 1
    assert await send(alert_sender=alerts) == 1  # вернули прежний ключ — письма пошли сами
    assert len(alerts) == 2 and alerts[1].startswith("✅")


async def test_founders_word_after_a_new_key_releases_letters(
    pms: FakePmsAdapter,
    fake_mailbox: FakeMailboxAdapter,
    letters_hotel: uuid.UUID,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ключ сменён насовсем: команды рунбука (secrets.md, 2в) снимают стоп — дословно."""
    with tenant_context(letters_hotel):
        await prearrival_api.add_letter_optout("old@example.com")
    rows = [booking("A1")]
    await report(pms, letters_hotel, clock, *rows)
    assert await send() == 1
    monkeypatch.setenv("FILE_ENCRYPTION_KEY", "bmV3LWtleS1uZXcta2V5LW5ldy1rZXktbmV3LWtleSE=")
    get_settings.cache_clear()
    rows += [booking("B1", "b@example.com"), booking("C1", "old@example.com")]
    await report(pms, letters_hotel, clock, *rows)
    assert await send() == 0

    runbook = (REPO_ROOT / "docs/runbooks/secrets.md").read_text(encoding="utf-8")
    block = runbook.split("## 2в.", 1)[1].split("```sql\n", 1)[1].split("```", 1)[0]
    commands = [line for line in block.splitlines() if "<tenant_id>" in line]
    assert len(commands) == 3
    with tenant_context(letters_hotel):
        async with session_scope() as session:
            for command in commands:
                await session.execute(text(command.replace("<tenant_id>", str(letters_hotel))))
    try:
        assert await send() == 2  # прежний отказ потерян — об этом и слово основателя
        assert (await invites(letters_hotel))["A1"].email_hmac is None
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


async def test_letters_switched_off_stop_midway(
    pms: FakePmsAdapter,
    fake_mailbox: FakeMailboxAdapter,
    letters_hotel: uuid.UUID,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deliver = fake_mailbox.send_message

    async def then_switch_off(
        tenant_id: uuid.UUID, mailbox: str, message: OutgoingMail, *, idempotency_key: str
    ) -> SentMail:
        await configure(letters_hotel, messages="off")
        return await deliver(tenant_id, mailbox, message, idempotency_key=idempotency_key)

    rows = [booking(f"A{n}", f"a{n}@example.com") for n in range(3)]
    await report(pms, letters_hotel, clock, *rows)
    monkeypatch.setattr(fake_mailbox, "send_message", then_switch_off)
    assert await send() == 1
    assert len(letters(fake_mailbox, letters_hotel)) == 1


async def test_broken_hotel_does_not_stop_the_other(
    pms: FakePmsAdapter,
    fake_mailbox: FakeMailboxAdapter,
    letters_hotel: uuid.UUID,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = await add_hotel("hotel-letters-other")
    await configure(other, messages="auto", mailbox=MAILBOX)
    for hotel in (letters_hotel, other):
        await report(pms, hotel, clock, booking("A1"))
    fetch = pms.fetch_arrival_contacts

    async def broken(tenant_id: uuid.UUID) -> Any:
        if tenant_id == letters_hotel:
            raise RuntimeError("adapter is down")
        return await fetch(tenant_id)

    monkeypatch.setattr(pms, "fetch_arrival_contacts", broken)
    assert await send() == 1
    assert recipients(fake_mailbox, other) == [EMAIL]
    assert letters(fake_mailbox, letters_hotel) == []


async def test_optout_belongs_to_one_hotel(
    pms: FakePmsAdapter, fake_mailbox: FakeMailboxAdapter, letters_hotel: uuid.UUID, clock: Clock
) -> None:
    other = await add_hotel("hotel-letters-other")
    await configure(other, messages="auto", mailbox=MAILBOX)
    with tenant_context(other):
        assert await prearrival_api.add_letter_optout(EMAIL) is True
    for hotel in (letters_hotel, other):
        await report(pms, hotel, clock, booking("A1"))

    assert await send() == 1
    assert recipients(fake_mailbox, letters_hotel) == [EMAIL]
    with tenant_context(letters_hotel):
        assert await prearrival_api.remove_letter_optout(EMAIL) is False  # чужого отказа не видно
        ours = (await invites(letters_hotel))["A1"].email_hmac
        await prearrival_api.add_letter_optout(EMAIL)
    with tenant_context(other):
        async with session_scope() as session:
            theirs = await session.scalar(text("SELECT email_hmac FROM arrival_optouts"))
    assert ours != theirs  # ключ — свой у каждого отеля


# --- Текст -------------------------------------------------------------------


@pytest.mark.parametrize(("lang", "pages"), [("kk", 1), ("ru", 1), ("en", 1), ("de", 3), (None, 3)])
@pytest.mark.parametrize("with_form", [True, False])
def test_letter_speaks_the_guests_language_and_promises_only_what_is_on(
    lang: str | None, pages: int, with_form: bool
) -> None:
    url = "https://hotel.example/w/demo/b/token"
    subject, body = render_letter(
        hotel_name="Demo\nHotel",
        arrival=ARRIVAL,
        url=url,
        optout_url=f"{url}/letters",
        lang=lang,
        with_form=with_form,
    )
    assert body.count(f"\n{url}\n") == pages
    assert body.count(f": {url}/letters\n") == 1  # отказ от писем — последней строкой
    assert "\n" not in subject and subject.startswith("Demo Hotel: ")
    form_words = ("заранее сообщить", "алдын ала", "in advance")
    assert sum(word in body for word in form_words) == (pages if with_form else 0)
    if lang == "ru":
        assert body.startswith("Demo Hotel: ждём вас 14 января. ")
    if lang == "kk":
        assert "14 қаңтарда" in subject
