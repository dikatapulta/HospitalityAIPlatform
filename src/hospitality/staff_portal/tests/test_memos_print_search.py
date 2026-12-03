"""«Служебные записки» — поиск реестра (spec 0077 §5, §12 PR 4б-3; #936).

Поиск: номер или заголовок, имя участника (и подписанта), вид, статус, даты по поясу отеля;
неизвестное значение условия — как пустое; посторонний чужого не находит.
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from httpx import AsyncClient

from hospitality.modules.memos import api as memos_api
from hospitality.staff_portal import memos_search
from hospitality.staff_portal.tests.conftest import PortalHotel
from hospitality.staff_portal.tests.test_memos_screens import (
    API,
    MEMOS,
    SAME_ORIGIN,
    TITLE,
    _confirmed,
    _draft,
    _hotel,
    _member,
    app,  # noqa: F401  (фикстура для pytest)
    shared_redis,  # noqa: F401  (фикстура для pytest)
    stand,  # noqa: F401  (фикстура для pytest)
)

OTHER_TITLE = "Ремонт кондиционера"


async def _sent_to_boss(client: AsyncClient, boss: uuid.UUID, title: str) -> str:
    """Записка одному получателю — руководителю этапа 2 (`_draft` уже поставил этап)."""
    created = await client.post(
        f"{API}/drafts",
        json={"title": title, "body": "Шумит в 412.", "recipient_ids": [str(boss)]},
        headers=SAME_ORIGIN,
    )
    assert created.status_code == 200, created.text
    memo_id: str = created.json()["id"]
    assert await _confirmed(client, memo_id, {"kind": "send"}) == "signing"
    return memo_id


async def test_registry_search(stand: dict[str, AsyncClient], portal_hotel: PortalHotel) -> None:
    await _hotel(portal_hotel.tenant_id)
    author, signer, stranger = stand["author"], stand["signer"], stand["stranger"]
    await _member(author, portal_hotel, "Айгуль Автор")
    signer_id = await _member(signer, portal_hotel, "Дана Подписант")
    await _member(stranger, portal_hotel, "Посторонний")
    first = await _draft(author, portal_hotel.user_id, [signer_id])
    assert await _confirmed(author, first, {"kind": "send"}) == "signing"
    other = await _sent_to_boss(author, portal_hotel.user_id, OTHER_TITLE)
    withdrawn = await author.post(f"{API}/{other}/withdraw", json={}, headers=SAME_ORIGIN)
    assert withdrawn.status_code == 200, withdrawn.text

    async def found(query: str, client: AsyncClient = author) -> str:
        response = await client.get(f"{MEMOS}/all?{query}")
        assert response.status_code == 200
        return response.text

    plain = await found("")
    assert TITLE in plain and OTHER_TITLE in plain and "Найдено" not in plain
    by_title = await found("q=ПОЛОТЕН")
    assert TITLE in by_title and OTHER_TITLE not in by_title and "Найдено: 1" in by_title
    assert " open>" in by_title  # блок поиска раскрыт, когда условие задано
    by_signer = await found("who=дана")
    assert TITLE in by_signer and OTHER_TITLE not in by_signer
    by_status = await found("status=withdrawn")
    assert OTHER_TITLE in by_status and TITLE not in by_status
    nothing = await found("since=2000-01-01&until=2000-01-02")
    assert TITLE not in nothing and "Ничего не нашлось" in nothing
    bogus = await found("status=bogus&kind=x&since=вчера")
    assert TITLE in bogus and OTHER_TITLE in bogus
    assert TITLE not in await found("q=полотен", stranger)


def _summary(**fields: object) -> memos_api.MemoSummary:
    base: dict[str, object] = {
        "id": uuid.uuid4(),
        "kind": memos_api.MemoKind.MEMO,
        "number": "СЗ-2026/14",
        "status": memos_api.MemoStatus.SIGNING,
        "title": "Закупка полотенец",
        "author_id": uuid.uuid4(),
        "addressee_id": None,
        "created_at": datetime(2026, 11, 9, 4, 0, tzinfo=UTC),
        # 01:00 11.11 по Алматы — накануне по UTC.
        "sent_at": datetime(2026, 11, 10, 20, 0, tzinfo=UTC),
        "updated_at": datetime(2026, 11, 10, 20, 0, tzinfo=UTC),
        "current_stage": 1,
        "recipient_ids": [],
        "final_recipient_ids": [],
    }
    return memos_api.MemoSummary.model_validate({**base, **fields})


def test_filter_conditions() -> None:
    zone = ZoneInfo("Asia/Almaty")
    signer = uuid.uuid4()
    memo = _summary(recipient_ids=[signer])
    names = {signer: "Дана Подписант"}

    def hit(**params: str) -> bool:
        condition = memos_search.parse_filter(params)
        return memos_search.matches(memo, condition, lambda user: names.get(user, "?"), zone)

    assert hit() and not memos_search.parse_filter({}).active
    assert hit(q="сз-2026/14") and hit(q="полотенец") and not hit(q="кондиционер")
    assert hit(who="ДАНА") and not hit(who="Ерлан")
    assert hit(kind="memo") and not hit(kind="explanation") and hit(kind="нет такого")
    assert hit(status="signing") and not hit(status="approved")
    # Дата — по поясу отеля: отправлена 11.11 по Алматы, хотя по UTC ещё 10.11.
    assert hit(since="2026-11-11", until="2026-11-11")
    assert not hit(until="2026-11-10") and not hit(since="2026-11-12")
    assert hit(since="не дата")
    draft = _summary(number=None, sent_at=None, status=memos_api.MemoStatus.DRAFT)
    by_created = memos_search.parse_filter({"until": "2026-11-09"})
    assert memos_search.matches(draft, by_created, lambda user: "?", zone)
    long = memos_search.parse_filter({"q": "я" * 500})
    assert len(long.text) == memos_search.QUERY_MAX_CHARS
    assert memos_search.parse_filter({"since": "2026-11-01"}).since == date(2026, 11, 1)
