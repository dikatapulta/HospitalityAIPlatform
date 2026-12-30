"""«Изменить» и «Отменить мероприятие» и график банкетов на экранах (spec 0117 §6, §9; #1902) по
HTTP: автор меняет со страницы записки, участники узнают на карточке и уведомлением без названия и
сумм, служба из настройки видит график, но не записку. Правила — тесты модуля.

F811 отключён на файл: фикстуры реимпортированы, и параметр теста обязан называться как они.
"""

# ruff: noqa: F811

from __future__ import annotations

import re
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import update

from hospitality.modules.memos import api as memos_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform.models import TenantMembership
from hospitality.shared.db import platform_session_scope
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import memos_banquet_texts as btexts
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.memos import BANQUETS_TITLE, CALENDAR_TITLE
from hospitality.staff_portal.tests.test_memos_banquet_screens import (
    BANQUETS,
    EVENT,
    SEND,
    SETTINGS,
    SIGN,
    _created,
    _event,
    _post,
    _settings,
    hall,  # noqa: F401  (фикстура для pytest)
    ready,  # noqa: F401  (фикстура для pytest)
)
from hospitality.staff_portal.tests.test_memos_execution_screens import (
    Desk,
    _config,
    _configure,
    _marked,
    desk,  # noqa: F401  (фикстура для pytest)
)
from hospitality.staff_portal.tests.test_memos_screens import (
    API,
    MEMOS,
    RecordingPush,
    _confirmed,
    _phone,
    _pushes,
    app,  # noqa: F401  (фикстура для pytest)
    fake_push,  # noqa: F401  (фикстура для pytest)
    shared_redis,  # noqa: F401  (фикстура для pytest)
    stand,  # noqa: F401  (фикстура для pytest)
)
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура для pytest)
from tests.test_staff_auth import PASSWORD

pytestmark = pytest.mark.usefixtures("fake_file_storage")

Kind = memos_api.BanquetChangeKind
CALENDAR = f"{MEMOS}/calendar"
CANCEL = {"kind": "cancel", "reason": "Заказчик <передумал>"}


def _change(**changes: object) -> dict[str, Any]:
    return {"kind": "change", "event": _event(**{"guests": 150, **changes})}


async def _begun(client: AsyncClient, memo_id: str, intent: dict[str, Any]) -> Response:
    return await _post(client, f"{API}/{memo_id}/banquet/begin", {"intent": intent})


async def _closed(client: AsyncClient, memo_id: str, intent: dict[str, Any]) -> str:
    """Окно подтверждения целиком; куда отправит страницу ответ."""
    begun = await _begun(client, memo_id, intent)
    assert begun.status_code == 200, begun.text
    body = {"intent": intent, "challenge_id": begun.json()["challenge_id"], "password": PASSWORD}
    done = await _post(client, f"{API}/{memo_id}/banquet/complete", body)
    assert done.status_code == 200, done.text
    href: str = done.json()["href"]
    return href


def _reason(refused: Response) -> str:
    reason: str = refused.json()["error"]["details"][0]["reason"]
    return reason


async def _sent(desk: Desk) -> list[str]:
    memos = await _created(desk)
    for memo_id in memos:
        assert await _confirmed(desk["author"], memo_id, SEND) == "signing"
    return memos


async def _approved(desk: Desk, memos: list[str]) -> None:
    for memo_id in memos:
        for who in ("signer", "boss"):
            await _confirmed(desk[who], memo_id, SIGN)


async def test_author_changes_the_event_from_a_memo(ready: Desk, fake_push: RecordingPush) -> None:
    """Форма заполнена нынешними данными и со стоимостью, хотя открыта из записки о людях; после
    подтверждения — первый черновик, а на прежних записках сказано, что вместо них."""
    author, clerk, chief = ready["author"], ready["signer"], ready["boss"]
    for who in ("signer", "boss"):
        ready.phones[who] = await _phone(ready.hotel.tenant_id, ready.ids[who])
    memos = await _sent(ready)
    assert await _confirmed(clerk, memos[0], SIGN) == "signing"
    assert await _confirmed(chief, memos[0], SIGN) == "approved"
    accrual, _ = (await _config(ready.hotel.tenant_id)).memo_execution_chains.payroll
    await _marked(clerk, memos[0], {"kind": "done", "step_key": accrual.key})

    card = (await author.get(f"{MEMOS}/{memos[0]}")).text
    assert f'href="{MEMOS}/{memos[0]}/banquet">{btexts.CHANGE}</a>' in card
    assert f'href="{MEMOS}/{memos[0]}/banquet#cancel">{btexts.CANCEL}</a>' in card
    assert f"{memos[0]}/banquet" not in (await clerk.get(f"{MEMOS}/{memos[0]}")).text
    form = (await author.get(f"{MEMOS}/{memos[0]}/banquet")).text
    for filled in (
        f'name="title" maxlength="120" autocomplete="off" value="{EVENT}"',
        'name="day" value="2027-02-14"',
        'name="start" value="18:00"',
        'value="Большой &lt;зал&gt;"',
        'value="101"',
        'value="1000000"',
        'value="cash" checked',
        f'data-event="{memos[0]}/banquet"',
    ):
        assert filled in form, filled
    assert _reason(await _begun(author, memos[0], _change(guests=101))) == "unchanged"

    fake_push.sent.clear()
    href = await _closed(author, memos[0], _change())
    first = href.removeprefix(f"{MEMOS}/").removesuffix("/edit")
    draft = (await author.get(href)).text
    assert "Записка 1 из 3" in draft and "15 чел." in draft and btexts.CHANGE in draft

    numbers = {
        memo_id: re.findall(r"СЗ-\d+/\d+", (await author.get(f"{MEMOS}/{memo_id}")).text)[0]
        for memo_id in memos
    }
    taken_off = btexts.PUSH_CLOSED[Kind.CHANGED, True].format(number=numbers[memos[0]])
    withdrawn = [
        btexts.PUSH_CLOSED[Kind.CHANGED, False].format(number=numbers[memo_id])
        for memo_id in memos[1:]
    ]
    # Кассир подписал первую, начислил и ждал её на кассе — уведомление одно; главный бухгалтер
    # остальных ещё не видел.
    heard = {
        who: [p["body"] for p in _pushes(fake_push, ready.phones[who])] for who in ready.phones
    }
    assert heard == {"signer": [taken_off, *withdrawn], "boss": [taken_off]}
    assert EVENT not in str(fake_push.sent)

    old = (await author.get(f"{MEMOS}/{memos[0]}")).text
    assert "Мероприятие изменил(а) Айгуль Автор" in old and "Снята с исполнения" in old
    assert f'{btexts.REPLACED_BY_DRAFT} <a href="{href}">{btexts.REPLACEMENT_DRAFT}</a>' in old
    assert f'href="{MEMOS}/{memos[0]}/banquet"' not in old and "/based-on" not in old
    places = old[old.index(btexts.MEMOS_TITLE) :]
    assert places.count(">Отозвана</span>") == 2 and "Согласовано" not in places.split("</ol>")[0]
    stale = await author.get(f"{MEMOS}/{memos[0]}/banquet")
    assert (stale.status_code, stale.headers["location"]) == (303, f"{MEMOS}/{memos[0]}")
    seen = (await clerk.get(f"{MEMOS}/{memos[1]}")).text
    assert "Эта записка больше не действует." in seen and btexts.REPLACEMENT_DRAFT not in seen
    assert await _confirmed(author, first, SEND) == "signing"
    assert f"{btexts.REPLACED_BY} СЗ-" in (await clerk.get(f"{MEMOS}/{memos[0]}")).text
    sheet = (await author.get(f"{MEMOS}/{memos[0]}/print")).text
    assert "Мероприятие изменил(а)" in sheet and f"{btexts.REPLACED_BY} СЗ-" in sheet


async def test_cancelled_event_says_why(ready: Desk, fake_push: RecordingPush) -> None:
    ready.phones["signer"] = await _phone(ready.hotel.tenant_id, ready.ids["signer"])
    author, clerk = ready["author"], ready["signer"]
    memos = await _sent(ready)
    fake_push.sent.clear()
    assert await _closed(author, memos[2], CANCEL) == f"{MEMOS}/{memos[2]}"
    bodies = [push["body"] for push in _pushes(fake_push, ready.phones["signer"])]
    assert len(bodies) == 3 and all(body.endswith("мероприятие отменили") for body in bodies)
    card = (await clerk.get(f"{MEMOS}/{memos[1]}")).text
    assert "Мероприятие отменил(а) Айгуль Автор" in card
    assert "Причина: Заказчик &lt;передумал&gt;" in card
    assert 'data-path="/based-on"' not in (await author.get(f"{MEMOS}/{memos[1]}")).text


async def test_paid_event_stays(ready: Desk) -> None:
    """Деньги выданы: кнопок нет, страница объясняет, отказ — своей причиной; чужому записка по
    прямой ссылке — 404, подписанту страница изменения не открывается."""
    author, clerk = ready["author"], ready["signer"]
    memos = await _sent(ready)
    await _approved(ready, memos[:1])
    accrual, till = (await _config(ready.hotel.tenant_id)).memo_execution_chains.payroll
    await _marked(clerk, memos[0], {"kind": "done", "step_key": accrual.key})
    await _marked(clerk, memos[0], {"kind": "done", "step_key": till.key, "number": "77"})
    card = (await author.get(f"{MEMOS}/{memos[1]}")).text
    assert btexts.PAID in card and f'/banquet">{btexts.CHANGE}' not in card
    page = (await author.get(f"{MEMOS}/{memos[1]}/banquet")).text
    assert (
        btexts.PAID in page and "data-banquet-new" not in page and "data-banquet-cancel" not in page
    )
    for intent in (_change(), CANCEL):
        assert _reason(await _begun(author, memos[1], intent)) == "payout_done"
    assert texts.MESSAGES["payout_done"] in (await author.get(f"{MEMOS}/{memos[1]}")).text
    assert (await clerk.get(f"{MEMOS}/{memos[1]}/banquet")).status_code == 303
    assert (await ready["stranger"].get(f"{MEMOS}/{memos[1]}/banquet")).status_code == 404
    assert (await _begun(clerk, memos[1], CANCEL)).status_code == 404


async def test_event_can_be_cancelled_without_banquets(ready: Desk) -> None:
    """Автор банкеты больше не ведёт: изменить нельзя — сказано почему, отменить можно."""
    memos = await _sent(ready)
    settings = _settings(ready, author_ids=[])
    assert (await _post(ready["stranger"], SETTINGS, settings)).status_code == 200
    page = (await ready["author"].get(f"{MEMOS}/{memos[0]}/banquet")).text
    assert btexts.CHANGE_GONE in page and "data-banquet-cancel" in page
    assert _reason(await _begun(ready["author"], memos[0], _change())) == "route_not_configured"
    await _closed(ready["author"], memos[0], CANCEL)


async def test_changed_base_asks_for_the_new_amount(ready: Desk) -> None:
    """Снабжение стали считать от себестоимости: прежняя стоимость под новой подписью не стоит."""
    memos = await _created(ready)
    rules = {"kind": "banquet_supply", "percent": "30", "base": "prime_cost"}
    proposed = await _post(ready["author"], f"{BANQUETS}/standards", {"rules": rules})
    path, intent = f"{BANQUETS}/standards/{proposed.json()['id']}", {"kind": "approve"}
    begun = await _post(ready["boss"], f"{path}/begin", {"intent": intent})
    answer = {"challenge_id": begun.json()["challenge_id"], "password": PASSWORD}
    await _post(ready["boss"], f"{path}/complete", {"intent": intent, **answer})
    draft = (await ready["author"].get(f"{MEMOS}/{memos[2]}/edit")).text
    assert btexts.PROBLEMS["base_changed"] in draft
    form = (await ready["author"].get(f"{MEMOS}/{memos[2]}/banquet")).text
    assert "Себестоимость банкета, ₸" in form and 'value="1000000"' not in form


async def test_calendar_shows_the_month(ready: Desk) -> None:
    """Два банкета в один день по времени, месяц без мероприятий, чужой месяц в адресе; сумм в
    ответе сервера нет."""
    author, chief = ready["author"], ready["boss"]
    for changes in ({"start": "20:00"}, {"start": "12:00", "title": "Очень " * 15 + "длинно"}):
        done = await _post(author, BANQUETS, _event(**changes))
        first = done.json()["href"].removesuffix("/edit").rsplit("/", 1)[1]
        page = (await author.get(f"{MEMOS}/{first}/edit")).text
        memos = [first, *re.findall(rf'<li><a href="{MEMOS}/([0-9a-f-]+)/edit">', page)]
        name = f"<b>{changes.get('title', EVENT)}</b>"
        assert name not in (await author.get(f"{CALENDAR}?month=2027-02")).text
        for memo_id in memos:
            await _confirmed(author, memo_id, SEND)
        await _approved(ready, memos)
    page = (await chief.get(f"{CALENDAR}?month=2027-02")).text
    body = page[page.index("memo-calendar-head") :]
    assert "Февраль 2027" in body and body.count("Воскресенье, 14 февраля") == 1
    assert body.index("12:00") < body.index("20:00") and body.count("гостей: 101") == 2
    assert "Большой &lt;зал&gt;" in body and btexts.CALENDAR_PENDING not in body.split("<ul>")[1]
    assert "₸" not in page and "1000000" not in page and f"{MEMOS}/{memos[0]}" not in page
    # Автору название ведёт на записку мероприятия (#1927); главбуху адреса нет вовсе.
    own = (await author.get(f"{CALENDAR}?month=2027-02")).text
    assert f'<a href="{MEMOS}/{memos[0]}">{name}</a>' in own
    assert f'href="{CALENDAR}?month=2027-01"' in body and "month=2027-03" in body
    for month in ("2027-05", "", "2027-13", "9999-01", "февраль"):
        empty = (await chief.get(CALENDAR, params={"month": month})).text
        assert btexts.CALENDAR_EMPTY in empty, month


async def test_calendar_is_for_named_services(ready: Desk) -> None:
    """Служба из списка видит вкладку и график, но не записку по прямой ссылке; менеджеру вне
    порядков и остальным — 404 и вкладки нет."""
    memos = await _sent(ready)
    await _approved(ready, memos)
    stranger, tenant_id = ready["stranger"], ready.hotel.tenant_id
    with tenant_context(tenant_id):
        kitchen = requests_api.RequestCategoryCreate(key="kitchen", name="Кухня")
        key = (await requests_api.create_category(kitchen)).key
    page = (await stranger.get(f"{MEMOS}/templates")).text
    assert f'value="{key}" data-calendar-service>Кухня</label>' in page
    assert (await stranger.get(CALENDAR)).status_code == 404
    assert CALENDAR_TITLE not in (await stranger.get(f"{MEMOS}/mine")).text
    async with platform_session_scope() as session:
        await session.execute(
            update(TenantMembership)
            .where(TenantMembership.user_id == ready.ids["stranger"])
            .values(service_keys=[key])
        )
    assert (await stranger.get(CALENDAR)).status_code == 404  # службу ещё не назвали
    settings = _settings(ready, calendar_service_keys=[key], calendar_shows_pending=True)
    assert (await _post(stranger, SETTINGS, settings)).status_code == 200
    page = (await stranger.get(f"{CALENDAR}?month=2027-02")).text
    assert EVENT in page and f'aria-current="page">{CALENDAR_TITLE}' in page
    assert btexts.CALENDAR_INTRO_PENDING in page
    for memo_id in memos:
        for path in (memo_id, f"{memo_id}/print", f"{memo_id}/banquet"):
            assert (await stranger.get(f"{MEMOS}/{path}")).status_code == 404
    assert EVENT not in (await stranger.get(f"{MEMOS}/all")).text
    checked = f'value="{key}" data-calendar-service checked>'
    assert checked in (await stranger.get(f"{MEMOS}/templates")).text
    await _closed(ready["author"], memos[0], _change())
    assert btexts.CALENDAR_PENDING in (await stranger.get(f"{CALENDAR}?month=2027-02")).text
    await _configure(tenant_id)
    assert (await stranger.get(CALENDAR)).status_code == 404


async def test_banquet_pages_highlight_the_section(ready: Desk) -> None:
    """Пункт «Служебные записки» подсвечен на всех банкетных страницах, у вложенных есть «назад»."""
    memos = await _created(ready)
    for path, nested in (
        ("banquets", False),
        ("calendar", False),
        ("banquets/new", True),
        (f"{memos[0]}/banquet", True),
    ):
        page = (await ready["author"].get(f"{MEMOS}/{path}")).text
        assert re.search(rf'href="{MEMOS}" aria-current="page"', page), path
        assert ('class="page-back"' in page) is nested, path
    assert BANQUETS_TITLE in page
