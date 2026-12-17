"""«Возврат депозита за банкет» — экраны (spec 0095 §3, §4, §6, §8; PR 4а серии #1397).

По HTTP тремя входами: менеджер (он же ГМ) настраивает шаблон на «Шаблонах записок», автор
пишет черновик с полями и видит расчёт и порядок шагов, главбух проверяет, ГМ получает пуш
«ждёт вашего решения» и решает, главбух на шаге 3 видит «Принять к исполнению» (у него две
строки листа — later pr1410-two-steps-sign-button) и принимает; печать несёт «РЕШЕНИЕ».

F811 отключён на файл: фикстуры реимпортированы, и параметр теста обязан называться как они.
"""

# ruff: noqa: F811

from __future__ import annotations

import re
import uuid

from httpx import AsyncClient, Response
from sqlalchemy import select

from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import StaffAction, StaffActionLog, StaffRole
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import memos_deposit_texts as dtexts
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.tests.conftest import PortalHotel
from hospitality.staff_portal.tests.test_memos_screens import (
    API,
    MEMOS,
    SAME_ORIGIN,
    RecordingPush,
    _confirmed,
    _member,
    _phone,
    _pushes,
    app,  # noqa: F401  (фикстура для pytest)
    fake_push,  # noqa: F401  (фикстура для pytest)
    shared_redis,  # noqa: F401  (фикстура для pytest)
    stand,  # noqa: F401  (фикстура для pytest)
)
from tests.test_staff_auth import PASSWORD

FIELDS = {"event_date": "2026-12-20", "cancel_date": "2026-12-15", "prepayment": "150000"}
TIERS = [{"within_days": 3, "percent": 100}, {"within_days": 7, "percent": 50}]


def _shown(card: Response) -> int:
    """Номер редакции, который карточка кладёт в намерение (`data-revision`, spec 0095 §5)."""
    found = re.search(r'data-revision="(\d+)"', card.text)
    assert found is not None, "карточка записки о возврате без номера редакции"
    return int(found.group(1))


async def _hotel(tenant_id: uuid.UUID, *, flag: bool = True) -> None:
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                memos_enabled=True,
                memo_deposit_refund_enabled=flag,
            ),
        )


def _settings(check: uuid.UUID, gm: uuid.UUID | None, **changes: object) -> dict[str, object]:
    return {
        "title": "Возврат депозита за банкет",
        "body": "Заказчик: …",
        "tiers": TIERS,
        "check_ids": [str(check)],
        "decider_id": str(gm) if gm else None,
        "execute_ids": [str(check)],
        "password": PASSWORD,  # люди на шагах решают возврат денег — с паролем (sec#44)
        **changes,
    }


async def _reason(client: AsyncClient, body: dict[str, object]) -> str:
    response = await client.post(f"{API}/templates/deposit", json=body, headers=SAME_ORIGIN)
    assert response.status_code == 422, response.text
    reason: str = response.json()["error"]["details"][0]["reason"]
    return reason


async def test_deposit_memo_over_http(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, fake_push: RecordingPush
) -> None:
    await _hotel(portal_hotel.tenant_id)
    author, accountant, gm = stand["author"], stand["signer"], stand["boss"]
    await _member(author, portal_hotel, "Айгуль Автор")
    accountant_id = await _member(accountant, portal_hotel, "Дана Главбух", StaffRole.SENIOR)
    gm_id = await _member(gm, portal_hotel, "Ерлан Директор", StaffRole.MANAGER)
    phones = {
        "accountant": await _phone(portal_hotel.tenant_id, accountant_id),
        "gm": await _phone(portal_hotel.tenant_id, gm_id),
    }

    # Менеджер: карточка шаблона на «Шаблонах записок»; неполная настройка — названа.
    page = await gm.get(f"{MEMOS}/templates")
    assert page.status_code == 200 and dtexts.SETTINGS_INTRO in page.text
    assert dtexts.NOT_READY in page.text and "Дана Главбух" in page.text
    assert await _reason(gm, _settings(accountant_id, None)) == "people"
    assert await _reason(gm, _settings(accountant_id, gm_id, check_ids=[])) == "people"
    bad_tiers = [{"within_days": 3, "percent": 40}, {"within_days": 7, "percent": 50}]
    assert await _reason(gm, _settings(accountant_id, gm_id, tiers=bad_tiers)) == "tiers"
    assert await _reason(gm, _settings(accountant_id, gm_id, title=" ")) == "fill"
    saved = await gm.post(
        f"{API}/templates/deposit", json=_settings(accountant_id, gm_id), headers=SAME_ORIGIN
    )
    assert saved.status_code == 200, saved.text
    refused = await author.post(
        f"{API}/templates/deposit", json=_settings(accountant_id, gm_id), headers=SAME_ORIGIN
    )
    assert refused.status_code in (403, 404)

    # Автор: шаблон в черновике, расчёт по правилам отеля и порядок шагов.
    form = await author.get(f"{MEMOS}/new")
    assert "data-deposit" in form.text and dtexts.NO_CARD in form.text
    assert "1. Проверка — Дана Главбух" in form.text and "2. Решение — Ерлан Директор" in form.text
    calc = await author.post(f"{API}/deposit/calc", json=FIELDS, headers=SAME_ORIGIN)
    assert calc.status_code == 200
    assert calc.json()["line"] == (
        "По инструкции отеля: отмена за 5 дн. до мероприятия — удержать 50 % "
        "(75 000,00 ₸), вернуть 75 000,00 ₸"
    )
    created = await author.post(
        f"{API}/drafts",
        json={
            "template_key": "deposit_refund",
            "title": "Возврат депозита за банкет",
            "body": "Заказчик: ТОО «Банкет». Куда вернуть: на счёт.",
            "deposit": FIELDS,
        },
        headers=SAME_ORIGIN,
    )
    assert created.status_code == 200, created.text
    memo_id = created.json()["id"]
    assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"
    assert [push["body"] for push in _pushes(fake_push, phones["accountant"])] == [texts.PUSH_SIGN]

    # Главбух — шаг 1: «Подписать»; статус называет шаг, ход — «Шаг 1. Проверка».
    card = await accountant.get(f"{MEMOS}/{memo_id}")
    assert "На шаге «Проверка»" in card.text and "Шаг 1. Проверка" in card.text
    assert 'value="sign">Подписать<' in card.text and "data-memo-decide-form" not in card.text
    assert await _confirmed(accountant, memo_id, {"kind": "sign", "revision": _shown(card)}) == (
        "signing"
    )
    assert [push["body"] for push in _pushes(fake_push, phones["gm"])] == [dtexts.PUSH_DECIDE]

    # ГМ — «Решить» с вариантами; «По инструкции» — с суммами расчёта.
    card = await gm.get(f"{MEMOS}/{memo_id}")
    assert "data-memo-decide-form" in card.text
    assert "Айгуль Автор просит решения по возврату депозита." in card.text
    assert "По инструкции: удержать 50 % — 75 000,00 ₸, вернуть 75 000,00 ₸" in (card.text)
    decide = {"kind": "decide", "decision": "no_retention", "revision": _shown(card)}
    decided = await _confirmed(gm, memo_id, decide)
    assert decided == "signing"

    # Главбух — шаг 3: «Принять к исполнению» на своей второй строке листа и решение ГМ.
    card = await accountant.get(f"{MEMOS}/{memo_id}")
    assert f'value="sign">{dtexts.EXECUTE}<' in card.text
    assert "Решение: Без удержания — вернуть всё — " in card.text
    assert await _confirmed(accountant, memo_id, {"kind": "sign", "revision": _shown(card)}) == (
        "approved"
    )

    card = await author.get(f"{MEMOS}/{memo_id}")
    assert dtexts.STATUS_APPROVED in card.text and dtexts.DECIDED in card.text
    assert dtexts.EXECUTED in card.text
    mine = await author.get(f"{MEMOS}/mine")
    assert dtexts.STATUS_APPROVED in mine.text

    # Печать: поля, «РЕШЕНИЕ» с суммами варианта и строки подписей рукой.
    sheet = await author.get(f"{MEMOS}/{memo_id}/print")
    assert sheet.status_code == 200
    assert dtexts.DECISION_TITLE in sheet.text and dtexts.PAPER_SIGNS in sheet.text
    assert "<dd>Без удержания</dd>" in sheet.text
    assert "Вернуть</dt><dd>150 000,00 ₸</dd>" in sheet.text
    assert f"Статус: {dtexts.STATUS_APPROVED}" in sheet.text


async def test_flag_off_hides_the_template(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    """Флаг снят: карточки на «Шаблонах записок» нет, настройка и расчёт — 404."""
    await _hotel(portal_hotel.tenant_id, flag=False)
    gm = stand["boss"]
    gm_id = await _member(gm, portal_hotel, "Ерлан Директор", StaffRole.MANAGER)
    page = await gm.get(f"{MEMOS}/templates")
    assert page.status_code == 200 and dtexts.SETTINGS_INTRO not in page.text
    saved = await gm.post(
        f"{API}/templates/deposit", json=_settings(gm_id, gm_id), headers=SAME_ORIGIN
    )
    assert saved.status_code == 404
    calc = await gm.post(f"{API}/deposit/calc", json=FIELDS, headers=SAME_ORIGIN)
    assert calc.status_code == 404
    assert "data-deposit" not in (await gm.get(f"{MEMOS}/new")).text


async def _journal(tenant_id: uuid.UUID) -> list[StaffAction]:
    with tenant_context(tenant_id):
        async with session_scope() as session:
            return list(await session.scalars(select(StaffActionLog.action)))


async def test_template_needs_the_savers_password(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    """sec#44: люди на шагах решают возврат денег — без пароля того, кто сохраняет, и с
    неверным — ERR-AUTH-017 и настройки нет; с паролем — строка журнала от него."""
    await _hotel(portal_hotel.tenant_id)
    gm = stand["boss"]
    gm_id = await _member(gm, portal_hotel, "Ерлан Директор", StaffRole.MANAGER)
    page = await gm.get(f"{MEMOS}/templates")
    assert dtexts.SETTINGS_CONFIRM_HINT in page.text and 'name="password"' in page.text

    for password in (None, "wrong-password!"):
        body = {**_settings(gm_id, gm_id), "password": password}
        refused = await gm.post(f"{API}/templates/deposit", json=body, headers=SAME_ORIGIN)
        assert refused.status_code == 403
        assert refused.json()["error"]["code"] == "ERR-AUTH-017"
    assert await _journal(portal_hotel.tenant_id) == []
    assert dtexts.NOT_READY in (await gm.get(f"{MEMOS}/templates")).text

    saved = await gm.post(
        f"{API}/templates/deposit", json=_settings(gm_id, gm_id), headers=SAME_ORIGIN
    )
    assert saved.status_code == 200, saved.text
    assert await _journal(portal_hotel.tenant_id) == [StaffAction.MEMO_DEPOSIT_TEMPLATE_SAVED]
