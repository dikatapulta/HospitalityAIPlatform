"""Вкладка «Отчёт» раздела «Жалобы» и её Excel (spec 0119 §7, §11 — PR 5; #1941).

Граница месяца — по поясу отеля, повтор — от трёх дел одной пары «служба и причина», слов
гостя, мер и итога в файле нет, а право — то же, что у списка дел.
"""

from __future__ import annotations

import html
import io
import re
import uuid
import zipfile
from datetime import UTC, date, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from structlog.testing import capture_logs

from hospitality.modules.feedback import api as feedback_api
from hospitality.shared.db import session_scope
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import complaint_report
from hospitality.staff_portal.tests.complaint_desk import (
    PAGE,
    SERVICE_KEY,
    WORDS,
    act,
    complain,
    enter,
    open_desk,
)
from hospitality.staff_portal.tests.conftest import PortalHotel, submit_login

REPORT = f"{PAGE}/report"
EXPORT = f"{REPORT}/export"
Cause = feedback_api.ComplaintCause
TODAY = date(2026, 12, 31)


@pytest.mark.parametrize(
    ("raw", "month"),
    [
        (None, date(2026, 12, 1)),
        ("", date(2026, 12, 1)),
        ("2026-12", date(2026, 12, 1)),
        ("2026-02", date(2026, 2, 1)),
        ("2027-01", None),
        ("2026-13", None),
        ("2026-2", None),
        ("0001-01", None),
        ("٢٠٢٦-١١", None),
        ("2026-11-05", None),
    ],
)
def test_month_from_the_address(raw: str | None, month: date | None) -> None:
    assert complaint_report.parse_month(raw, TODAY) == month


async def _move(hotel: PortalHotel, complaint_id: uuid.UUID, created_at: datetime) -> None:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(
                text("UPDATE complaints SET created_at = :at WHERE id = :id"),
                {"at": created_at, "id": complaint_id},
            )


def _text(page: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page)).split())


def _workbook(content: bytes) -> str:
    """Все тексты книги: общая таблица строк."""
    with zipfile.ZipFile(io.BytesIO(content)) as book:
        assert book.testzip() is None
        assert "xl/worksheets/sheet2.xml" in book.namelist()
        return html.unescape(book.read("xl/sharedStrings.xml").decode())


async def test_month_border_is_the_hotel_midnight(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Алматы — UTC+5: ноябрь кончается в 19:00 UTC 30 ноября, а не в полночь UTC."""
    await open_desk(portal_hotel)
    november, december = [await complain(portal_hotel) for _ in range(2)]
    await _move(portal_hotel, november.id, datetime(2026, 11, 30, 18, 59, 59, tzinfo=UTC))
    await _move(portal_hotel, december.id, datetime(2026, 11, 30, 19, 0, tzinfo=UTC))
    await enter(client, portal_hotel, SERVICE_KEY)

    for month, mine in (("2026-11", november), ("2026-12", december)):
        view = (await client.get(EXPORT, params={"month": month})).content
        numbers = re.findall(
            r'<c r="A2" s="\d+"><v>(\d+)</v>',
            zipfile.ZipFile(io.BytesIO(view)).read("xl/worksheets/sheet2.xml").decode(),
        )
        assert numbers == [str(mine.number)], month


async def test_two_complaints_are_not_a_repeat_and_three_are(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    ids = await open_desk(portal_hotel)
    await enter(client, portal_hotel, SERVICE_KEY)
    pair = {"cause": Cause.CLEANLINESS, "category_id": ids["housekeeping"]}
    # Та же причина у другой службы и та же служба с другой причиной в пару не идут.
    await complain(portal_hotel, cause=Cause.CLEANLINESS)
    await complain(portal_hotel, cause=Cause.LOSS, category_id=ids["housekeeping"])
    first = await complain(portal_hotel, room_number="305", **pair)
    await complain(portal_hotel, **pair)

    two = _text((await client.get(REPORT)).text)
    third = await complain(portal_hotel, room_number=None, place_key="lift", **pair)
    page = (await client.get(REPORT)).text
    three = _text(page)

    assert "Повторов нет" in two and "Уборка · Чистота" not in two
    assert "Уборка · Чистота 3 жалобы" in three and "Повторов нет" not in three
    assert f"№{first.number} Комната 305" in three and f"№{third.number} Лифт" in three
    assert f'href="{PAGE}/{third.id}"' in page
    assert "Служба не ясна · Чистота" not in three
    # Разбивки: всего и серьёзных; пропажа — серьёзная причина.
    assert "Всего жалоб 5 Серьёзных 1" in three
    assert "Уборка 4 1 Не ясно 1 0" in three
    assert "Чистота 4 0 Пропажа или порча вещей 1 1" in three


async def test_excel_has_the_cases_but_not_the_words(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    ids = await open_desk(portal_hotel)
    await enter(client, portal_hotel, SERVICE_KEY, name="Дана")
    case = await complain(
        portal_hotel,
        gist="СУТЬ-ЖАЛОБЫ",
        cause=Cause.LONG_WAIT,
        category_id=ids["maintenance"],
    )
    # Буквы — нарочно: «777» находилось внутри случайного UUID журнала, и тест краснел сам.
    duplicate = await complain(portal_hotel, room_number="Люкс-7")
    done = {"measures": "СЕКРЕТ-МЕРЫ", "outcome": "СЕКРЕТ-ИТОГ"}
    assert (await act(client, case.id, "resolve", done)).status_code == 200
    assert (await act(client, case.id, "answer", {"answer": "resolved"})).status_code == 200
    cancelled = await act(client, duplicate.id, "cancel", {"reason": "duplicate"})
    assert cancelled.status_code == 200

    page = (await client.get(REPORT)).text
    with capture_logs() as logs:
        exported = await client.get(EXPORT)

    assert exported.status_code == 200
    assert exported.headers["cache-control"] == "no-store"
    assert "attachment" in exported.headers["content-disposition"]
    words = _workbook(exported.content)
    for shown in ("Комната 512", "Инженерная служба", "Долго ждал", "Решена", "Да, всё хорошо"):
        assert shown in words, shown
    for hidden in (WORDS, "СУТЬ", "СЕКРЕТ", "Дана", "Люкс-7"):
        assert hidden not in words and hidden not in str(logs), hidden
    for hidden in (WORDS, "СУТЬ", "СЕКРЕТ", "Люкс-7"):
        assert hidden not in page, hidden
    assert "Да, всё хорошо 1" in _text(page)
    events = [log for log in logs if log["event"] == "staff.complaint_report_exported"]
    assert [event["complaints"] for event in events] == [1]


async def test_answers_count_the_last_one_and_say_so(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """«Не решено» и новый итог: прежний ответ снят — отчёт не выдаёт ноль за всю историю."""
    await open_desk(portal_hotel)
    await enter(client, portal_hotel, SERVICE_KEY)
    case = await complain(portal_hotel)
    done = {"measures": "меры", "outcome": "итог"}
    assert (await act(client, case.id, "resolve", done)).status_code == 200
    assert (await act(client, case.id, "answer", {"answer": "not_resolved"})).status_code == 200
    unhappy = _text((await client.get(REPORT)).text)
    assert (await act(client, case.id, "resolve", done)).status_code == 200

    page = _text((await client.get(REPORT)).text)

    assert "Нет, не решено 1" in unhappy
    assert "Нет, не решено 0" in page and "Считается последний ответ гостя" in page
    assert "Считается последний ответ гостя" in _workbook((await client.get(EXPORT)).content)


async def test_empty_and_wrong_months(client: AsyncClient, portal_hotel: PortalHotel) -> None:
    await open_desk(portal_hotel)
    await complain(portal_hotel)
    await submit_login(client, portal_hotel.login)

    past = (await client.get(REPORT, params={"month": "2020-01"})).text
    wrong = (await client.get(REPORT, params={"month": "3000-01"})).text

    assert "Январь 2020" in past and "За этот месяц жалоб нет" in past
    # Раньше листать некуда и выгружать нечего; кривой месяц — нынешний, без «следующего».
    assert "Прошлый месяц" not in past and "Скачать Excel" not in past
    assert "Месяц ещё идёт" in wrong and "Следующий месяц" not in wrong
    assert (await client.get(EXPORT, params={"month": "3000-01"})).status_code == 404
    listed = (await client.get(PAGE)).text
    assert f'href="{REPORT}"' in listed
    # В меню на отчёте отмечен тот же раздел, что на списке.
    marked = re.compile(rf'<a[^>]*href="{PAGE}"[^>]*aria-current="page"')
    assert marked.search(wrong) and marked.search(listed)
