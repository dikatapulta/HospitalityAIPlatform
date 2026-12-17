"""«Мои поручения» — экран (spec 0095 §5.1, #1621).

По HTTP: главбух поручает доработку цепочкой бухгалтеру и автору — у неё вкладка и обе строки
в «Не исполнено», у бухгалтера — своя строка «От:»; бухгалтер передал дальше — его строка
в «Исполнено» со ссылкой на редакцию 2, и карточка несёт этот якорь. Неучастнику вкладки нет,
а адрес показывает пустые разделы.

F811 отключён на файл: фикстуры реимпортированы, и параметр теста обязан называться как они.
"""

# ruff: noqa: F811

from __future__ import annotations

from httpx import AsyncClient

from hospitality.platform.models import StaffRole
from hospitality.staff_portal import memos, memos_assignments
from hospitality.staff_portal.tests.conftest import PortalHotel
from hospitality.staff_portal.tests.test_memos_deposit_screens import _hotel, _settings
from hospitality.staff_portal.tests.test_memos_revision_screens import (
    _post,
    _revise,
    _revised,
    _sent,
    _steps,
)
from hospitality.staff_portal.tests.test_memos_screens import (
    API,
    MEMOS,
    SAME_ORIGIN,
    _member,
    app,  # noqa: F401  (фикстура для pytest)
    fake_push,  # noqa: F401  (фикстура для pytest)
    shared_redis,  # noqa: F401  (фикстура для pytest)
    stand,  # noqa: F401  (фикстура для pytest)
)

PAGE = f"{MEMOS}/{memos.ASSIGNMENTS_TAB}"
TAB = f'href="{PAGE}"'


async def _sections(client: AsyncClient) -> tuple[str, str]:
    """Страница вкладки — разделы «Не исполнено» и «Исполнено» отдельно."""
    page = await client.get(PAGE)
    assert page.status_code == 200, page.text
    pending, done = page.text.split('data-memo-assignments="done"')
    return pending, done


async def test_assignments_tab_over_http(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    author, accountant, gm, helper = (
        stand["author"],
        stand["signer"],
        stand["boss"],
        stand["stranger"],
    )
    author_id = await _member(author, portal_hotel, "Айгуль Автор")
    accountant_id = await _member(accountant, portal_hotel, "Дана Главбух", StaffRole.SENIOR)
    gm_id = await _member(gm, portal_hotel, "Ерлан Директор", StaffRole.MANAGER)
    helper_id = await _member(helper, portal_hotel, "Бота Бухгалтер")
    saved = await gm.post(
        f"{API}/templates/deposit", json=_settings(accountant_id, gm_id), headers=SAME_ORIGIN
    )
    assert saved.status_code == 200, saved.text
    memo_id = await _sent(author)
    assert TAB not in (await accountant.get(f"{MEMOS}/waiting")).text

    chain = _steps((helper_id, "Сверьте сумму"), (author_id, "Допишите номер договора"))
    assert await _post(accountant, memo_id, "assign", chain) == 200

    # Главбух: вкладка есть, обе строки — в «Не исполнено», очередь у бухгалтера.
    assert TAB in (await accountant.get(f"{MEMOS}/waiting")).text
    pending, done = await _sections(accountant)
    assert memos_assignments.OPEN_TITLE in pending and f"{MEMOS}/{memo_id}" in pending
    assert "Кому: Бота Бухгалтер" in pending and memos_assignments.THEIR_TURN in pending
    assert "Кому: Айгуль Автор" in pending and "ждёт своей очереди" in pending
    assert "Что исправить: Сверьте сумму" in pending and "memo-waiting" in pending
    assert memos_assignments.DONE_EMPTY in done

    # Бухгалтер: только своя строка, от главбуха, его очередь.
    pending, _ = await _sections(helper)
    assert "От: Дана Главбух" in pending and memos_assignments.MY_TURN in pending
    assert "Допишите номер договора" not in pending

    # Неучастник: вкладки нет, адрес — пустые разделы.
    assert TAB not in (await gm.get(f"{MEMOS}/waiting")).text
    pending, done = await _sections(gm)
    assert memos_assignments.OPEN_EMPTY in pending and memos_assignments.DONE_EMPTY in done

    # Бухгалтер передал дальше: его строка — в «Исполнено» со ссылкой на редакцию 2.
    edited = "Заказчик: ТОО «Банкет». Сумма сверена.\nКуда вернуть: на счёт."
    assert await _revised(helper, memo_id, _revise(1, edited, "120000")) == 200
    pending, done = await _sections(accountant)
    assert "Кому: Айгуль Автор" in pending and "Сверьте сумму" not in pending
    assert "Кому: Бота Бухгалтер" in done and "— редакция 2" in done
    assert f'href="{MEMOS}/{memo_id}#revision-2"' in done
    card = await accountant.get(f"{MEMOS}/{memo_id}")
    assert 'id="revision-2"' in card.text and 'id="revision-1"' in card.text
