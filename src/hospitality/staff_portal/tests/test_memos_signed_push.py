"""О возврате и отказе узнают и подписавшие раньше (spec 0077 §3.4, §9; #1871).

Пуш — всем, кто записку уже подписал, на прошлых этапах и на этом же, каждому один раз и с
решением в тексте; автору — свой текст. Не получают: вернувший или отказавший, не подписавший
на своём этапе и тот, до кого очередь не дошла. Согласование и отзыв подписавшим не шлются.

F811 отключён на файл: фикстуры реимпортированы, и параметр теста обязан называться как они.
"""

# ruff: noqa: F811

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping

import pytest
from httpx import AsyncClient
from sqlalchemy import update

from hospitality.platform.models import StaffRole, TenantMembership
from hospitality.shared.db import platform_session_scope
from hospitality.staff_portal import memos_deposit_texts as dtexts
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.tests import test_memos_deposit_screens as deposit
from hospitality.staff_portal.tests.conftest import PortalHotel
from hospitality.staff_portal.tests.test_memos_screens import (
    API,
    MEMOS,
    SAME_ORIGIN,
    TITLE,
    RecordingPush,
    _confirmed,
    _hotel,
    _member,
    _phone,
    _pushes,
    app,  # noqa: F401  (фикстура для pytest)
    fake_push,  # noqa: F401  (фикстура для pytest)
    shared_redis,  # noqa: F401  (фикстура для pytest)
    stand,  # noqa: F401  (фикстура для pytest)
)

NAMES = {
    "author": "Айгуль Автор",
    "signer": "Дана Подписант",
    "stranger": "Сауле Вторая",
    "boss": "Ерлан Старший",
}
SIGN = {"kind": "sign"}
COMMENT = "Уточните сумму"
RETURNED = "Записку {number}, которую вы подписали, вернули на переделку"
REJECTED = "Записку {number}, которую вы подписали, отклонили"


async def _people(
    stand: dict[str, AsyncClient], hotel: PortalHotel, *, no_phone: tuple[str, ...] = ()
) -> tuple[dict[str, uuid.UUID], dict[str, str]]:
    """Четверо вошли в кабинет; телефоны с уведомлениями — у всех, кроме `no_phone`."""
    await _hotel(hotel.tenant_id)
    ids = {
        who: await _member(stand[who], hotel, name, StaffRole.SENIOR) for who, name in NAMES.items()
    }
    phones = {
        who: await _phone(hotel.tenant_id, user_id)
        for who, user_id in ids.items()
        if who not in no_phone
    }
    return ids, phones


async def _sent(
    author: AsyncClient, ids: Mapping[str, uuid.UUID], route: Mapping[str, int]
) -> tuple[str, str]:
    """Записка отправлена по маршруту «кто — этап»; id и номер."""
    async with platform_session_scope() as session:
        for who, stage in route.items():
            await session.execute(
                update(TenantMembership)
                .where(TenantMembership.user_id == ids[who])
                .values(memo_stage=stage)
            )
    created = await author.post(
        f"{API}/drafts",
        json={"title": TITLE, "body": "Прошу.", "recipient_ids": [str(ids[who]) for who in route]},
        headers=SAME_ORIGIN,
    )
    assert created.status_code == 200, created.text
    memo_id: str = created.json()["id"]
    assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"
    return memo_id, await _number(author, memo_id)


async def _number(author: AsyncClient, memo_id: str) -> str:
    page = (await author.get(f"{MEMOS}/{memo_id}")).text
    start = page.index("СЗ-")
    return page[start:].split("<")[0].split()[0].rstrip("»,.")


def _bodies(fake: RecordingPush, endpoint: str) -> list[str]:
    return [push["body"] for push in _pushes(fake, endpoint)]


@pytest.mark.parametrize(
    ("kind", "status", "text"), [("return", "returned", RETURNED), ("reject", "rejected", REJECTED)]
)
async def test_closed_on_third_stage_tells_both_signers(
    stand: dict[str, AsyncClient],
    portal_hotel: PortalHotel,
    fake_push: RecordingPush,
    kind: str,
    status: str,
    text: str,
) -> None:
    ids, phones = await _people(stand, portal_hotel)
    memo_id, number = await _sent(stand["author"], ids, {"signer": 1, "stranger": 2, "boss": 3})
    await _confirmed(stand["signer"], memo_id, SIGN)
    await _confirmed(stand["stranger"], memo_id, SIGN)
    closed = await _confirmed(stand["boss"], memo_id, {"kind": kind, "comment": COMMENT})
    assert closed == status

    for who in ("signer", "stranger"):
        assert _bodies(fake_push, phones[who]) == [texts.PUSH_SIGN, text.format(number=number)]
        assert _pushes(fake_push, phones[who])[-1]["url"].endswith(f"/memos/{memo_id}")
    assert _bodies(fake_push, phones["author"]) == [texts.PUSH_DECIDED]
    assert _bodies(fake_push, phones["boss"]) == [texts.PUSH_SIGN]
    # Пуш видно на заблокированном экране: без темы, имён и причины (§9).
    sent = " ".join(
        json.dumps(_pushes(fake_push, phone), ensure_ascii=False) for phone in phones.values()
    )
    assert all(hidden not in sent for hidden in (TITLE, COMMENT, *NAMES.values()))


async def test_same_stage_signer_is_told_and_the_rest_are_not(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, fake_push: RecordingPush
) -> None:
    """Этап 1 на двоих: подписавший узнаёт о возврате соседа; этап 2 записки не видел."""
    ids, phones = await _people(stand, portal_hotel)
    route = {"signer": 1, "stranger": 1, "boss": 2}
    memo_id, number = await _sent(stand["author"], ids, route)
    await _confirmed(stand["signer"], memo_id, SIGN)
    returned = {"kind": "return", "comment": COMMENT}
    assert await _confirmed(stand["stranger"], memo_id, returned) == "returned"
    told = RETURNED.format(number=number)
    assert _bodies(fake_push, phones["signer"]) == [texts.PUSH_SIGN, told]
    assert _bodies(fake_push, phones["stranger"]) == [texts.PUSH_SIGN]
    assert _bodies(fake_push, phones["boss"]) == []
    assert _bodies(fake_push, phones["author"]) == [texts.PUSH_DECIDED]


async def test_first_answer_tells_only_the_author(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, fake_push: RecordingPush
) -> None:
    """Возврат первым же ответом: сосед по этапу не подписал — пуша о возврате ему нет."""
    ids, phones = await _people(stand, portal_hotel)
    memo_id, _ = await _sent(stand["author"], ids, {"signer": 1, "stranger": 1, "boss": 2})
    returned = {"kind": "return", "comment": COMMENT}
    assert await _confirmed(stand["signer"], memo_id, returned) == "returned"
    assert _bodies(fake_push, phones["author"]) == [texts.PUSH_DECIDED]
    assert _bodies(fake_push, phones["signer"]) == [texts.PUSH_SIGN]
    assert _bodies(fake_push, phones["stranger"]) == [texts.PUSH_SIGN]
    assert _bodies(fake_push, phones["boss"]) == []


async def test_signer_without_a_phone_breaks_nothing(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, fake_push: RecordingPush
) -> None:
    ids, phones = await _people(stand, portal_hotel, no_phone=("signer",))
    memo_id, number = await _sent(stand["author"], ids, {"signer": 1, "stranger": 2, "boss": 3})
    await _confirmed(stand["signer"], memo_id, SIGN)
    await _confirmed(stand["stranger"], memo_id, SIGN)
    returned = {"kind": "return", "comment": COMMENT}
    assert await _confirmed(stand["boss"], memo_id, returned) == "returned"
    assert _bodies(fake_push, phones["stranger"])[-1] == RETURNED.format(number=number)
    assert _bodies(fake_push, phones["author"]) == [texts.PUSH_DECIDED]


async def test_approval_and_withdrawal_do_not_tell_signers(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, fake_push: RecordingPush
) -> None:
    ids, phones = await _people(stand, portal_hotel)
    route = {"signer": 1, "boss": 2}
    memo_id, _ = await _sent(stand["author"], ids, route)
    await _confirmed(stand["signer"], memo_id, SIGN)
    assert await _confirmed(stand["boss"], memo_id, SIGN) == "approved"
    assert _bodies(fake_push, phones["signer"]) == [texts.PUSH_SIGN]

    memo_id, _ = await _sent(stand["author"], ids, route)
    await _confirmed(stand["signer"], memo_id, SIGN)
    withdrawn = await stand["author"].post(
        f"{API}/{memo_id}/withdraw", json={}, headers=SAME_ORIGIN
    )
    assert withdrawn.status_code == 200, withdrawn.text
    assert _bodies(fake_push, phones["signer"]) == [texts.PUSH_SIGN] * 2


async def test_signer_of_two_steps_is_told_once_and_never_about_own_refusal(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, fake_push: RecordingPush
) -> None:
    """«Возврат депозита»: главбух стоит на шагах 1 и 3. Подписал оба — пуш один; сам отказал
    на шаге 3 — о своём отказе не узнаёт, хотя на шаге 1 подписал. Автор, принявший возврат
    к исполнению, получает только свой текст."""
    ids, phones = await _people(stand, portal_hotel)
    await deposit._hotel(portal_hotel.tenant_id)
    author, accountant, gm, cashier = (
        stand[who] for who in ("author", "signer", "boss", "stranger")
    )
    async with platform_session_scope() as session:
        await session.execute(
            update(TenantMembership)
            .where(TenantMembership.user_id == ids["boss"])
            .values(role_key=StaffRole.MANAGER)
        )
    execute = [str(ids[who]) for who in ("signer", "stranger", "author")]
    settings = deposit._settings(ids["signer"], ids["boss"], execute_ids=execute)
    saved = await gm.post(f"{API}/templates/deposit", json=settings, headers=SAME_ORIGIN)
    assert saved.status_code == 200, saved.text

    async def act(client: AsyncClient, memo_id: str, intent: dict[str, object]) -> str:
        shown = deposit._shown(await client.get(f"{MEMOS}/{memo_id}"))
        return await _confirmed(client, memo_id, {**intent, "revision": shown})

    async def decided() -> tuple[str, str]:
        created = await author.post(
            f"{API}/drafts",
            json={
                "template_key": "deposit_refund",
                "title": TITLE,
                "body": "Заказчик: ТОО «Банкет». Куда вернуть: на счёт.",
                "deposit": deposit.FIELDS,
            },
            headers=SAME_ORIGIN,
        )
        assert created.status_code == 200, created.text
        memo_id: str = created.json()["id"]
        assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"
        await act(accountant, memo_id, dict(SIGN))
        await act(gm, memo_id, {"kind": "decide", "decision": "no_retention"})
        return memo_id, await _number(author, memo_id)

    refuse: dict[str, object] = {"kind": "reject", "comment": COMMENT}
    memo_id, number = await decided()
    assert await act(accountant, memo_id, dict(SIGN)) == "signing"
    assert await act(author, memo_id, dict(SIGN)) == "signing"
    assert await act(cashier, memo_id, refuse) == "rejected"
    told = REJECTED.format(number=number)
    assert _bodies(fake_push, phones["signer"]) == [texts.PUSH_SIGN, texts.PUSH_SIGN, told]
    assert _bodies(fake_push, phones["boss"]) == [dtexts.PUSH_DECIDE, told]
    assert told not in _bodies(fake_push, phones["stranger"])
    assert _bodies(fake_push, phones["author"]) == [texts.PUSH_SIGN, texts.PUSH_DECIDED]

    memo_id, number = await decided()
    assert await act(accountant, memo_id, refuse) == "rejected"
    told = REJECTED.format(number=number)
    assert _bodies(fake_push, phones["boss"])[-1] == told
    assert told not in _bodies(fake_push, phones["signer"])
