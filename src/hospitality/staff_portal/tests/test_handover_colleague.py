"""«Подписать здесь паролем» и «Возвращено гостю — подтвердит коллега» в кабинете (spec 0103
§6, #1565): окно есть только с флагом отеля и только для тех, кого ждут; вошедший не
меняется; подписант узнаёт пушем. Имена и банки — выдуманные."""

# ruff: noqa: F811

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from httpx import AsyncClient

from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.staff_passkeys import prove_password
from hospitality.shared.db import platform_session_scope
from hospitality.staff_portal.tests.conftest import PortalHotel, submit_login
from hospitality.staff_portal.tests.test_handover_cash import (
    API,
    BANKS,
    PAGE,
    SHIFT,
    _handover_id,
    _post,
)
from hospitality.staff_portal.tests.test_handover_signatures import _desk, _sign
from hospitality.staff_portal.tests.test_memos_screens import (  # noqa: F401  (фикстуры)
    RecordingPush,
    fake_push,
    shared_redis,
)
from tests.test_staff_auth import PASSWORD
from tests.test_staff_confirm_colleague import _phone

TAILS = f"{API}/tails"


async def _configure(tenant_id: uuid.UUID, *, colleague: bool = True) -> None:
    config = TenantConfig.model_validate(
        {
            "profile": HotelProfile(city="Almaty", country_code="KZ"),
            "timezone": "Asia/Almaty",
            "default_language": "ru",
            "shift_handover": {
                "enabled": True,
                "banks": BANKS,
                "signatures_enabled": True,
                "colleague_confirm_enabled": colleague,
            },
        }
    )
    async with platform_session_scope() as session:
        await store_tenant_config(session, tenant_id, config)


async def _here(
    client: AsyncClient, api: str, intent: dict[str, Any], password: str = PASSWORD
) -> tuple[int, Any]:
    status, begun = await _post(client, f"{api}/begin", {"intent": intent})
    assert status == 200, begun
    assert begun["options"] is None
    answer = {"intent": intent, "challenge_id": begun["challenge_id"], "password": password}
    return await _post(client, f"{api}/complete", answer)


def _change_while_checking(
    monkeypatch: pytest.MonkeyPatch, client: AsyncClient, path: str, body: object = None
) -> None:
    """Пока сервер сверяет пароль коллеги, вошедший меняет ту же запись вторым запросом."""

    async def prove(*args: Any) -> bool:
        proved = await prove_password(*args)
        status, answer = await _post(client, path, body)
        assert status == 200, answer
        return proved

    monkeypatch.setattr("hospitality.platform.staff_confirm_colleague.prove_password", prove)


async def _frozen(client: AsyncClient, out_id: uuid.UUID, in_id: uuid.UUID) -> str:
    api = f"{API}/{_handover_id((await client.get(PAGE, params=SHIFT)).text)}"
    for name, value in (("out.1", out_id), ("in.1", in_id)):
        await _post(client, f"{api}/fields", {"name": name, "value": str(value)})
    assert await _post(client, f"{api}/freeze") == (200, {"status": "frozen"})
    return api


async def test_acceptor_signs_on_desk_screen_and_is_told(
    client: AsyncClient,
    portal_hotel: PortalHotel,
    shared_redis: object,
    fake_push: RecordingPush,
) -> None:
    await _configure(portal_hotel.tenant_id)
    out_login, out_id = await _desk(portal_hotel, "Алия Сдающая")
    _, in_id = await _desk(portal_hotel, "Берик Принимающий")
    phone = await _phone(portal_hotel.tenant_id, in_id)
    await _phone(portal_hotel.tenant_id, out_id)
    await submit_login(client, out_login)
    draft = (await client.get(PAGE, params=SHIFT)).text
    assert "Подписать здесь паролем" not in draft and "data-colleague-confirm" not in draft
    api = await _frozen(client, out_id, in_id)

    page = (await client.get(PAGE, params=SHIFT)).text
    assert 'data-action="sign-here" data-revision="1">Подписать здесь паролем<' in page
    assert f'<option value="{in_id}" data-accept>Берик Принимающий — принимает смену' in page
    assert f'<option value="{out_id}"' not in page.split("data-colleague-signer")[1]
    # Поле чужого пароля: браузеру нечего сохранить, знаки скрывает стиль.
    field = page.split('id="colleague-password"')[1].split(">")[0]
    assert 'type="text"' in field and 'autocomplete="off"' in field
    assert 'class="colleague-secret"' in field

    assert (await _sign(client, api, 1)) == (200, {"status": "frozen"})
    cookies = dict(client.cookies)
    intent = {"kind": "sign_here", "signer": str(in_id), "revision": 1, "remark": "Сейф пуст"}
    assert await _here(client, api, intent) == (200, {"status": "closed"})
    assert dict(client.cookies) == cookies  # вошедший прежний

    page = (await client.get(PAGE, params=SHIFT)).text
    assert "Смена передана" in page and "Берик Принимающий — ✓ принял(а) с замечанием" in page
    assert "Подписать здесь паролем" not in page  # ждать больше некого
    assert "Алия Сдающая" in (await client.get(PAGE)).text
    assert [endpoint for endpoint, _ in fake_push.sent] == [phone]  # своя подпись — без пуша
    told = json.loads(fake_push.sent[0][1])
    assert told["body"].startswith("Смена принята: ") and "на общем экране" in told["body"]
    assert "Берик" not in told["body"] and "Сейф" not in told["body"]
    assert told["url"] == PAGE


async def test_money_returned_by_colleague_on_tails(
    client: AsyncClient,
    portal_hotel: PortalHotel,
    shared_redis: object,
    fake_push: RecordingPush,
) -> None:
    await _configure(portal_hotel.tenant_id)
    login, _ = await _desk(portal_hotel, "Алия Стойка")
    _, giver_id = await _desk(portal_hotel, "Берик Выдавший")
    phone = await _phone(portal_hotel.tenant_id, giver_id)
    await submit_login(client, login)
    body = {"rooms": "307", "kind": "deposit", "amount": "20000", "currency": "", "text": "Суть"}
    _, tail = await _post(client, TAILS, body)
    page = (await client.get(PAGE, params={"tab": "tails"})).text
    assert "Возвращено гостю — подтвердит коллега" in page and "data-colleague-confirm" in page
    assert "Берик Выдавший" in page and "data-colleague-remark-box" not in page

    intent = {"kind": "return_here", "signer": str(giver_id)}
    done = await _here(client, f"{TAILS}/{tail['id']}", intent)
    assert done == (200, {"id": tail["id"], "outcome": "returned", "status": "closed"})
    page = (await client.get(PAGE, params={"tab": "tails"})).text
    assert "Берик Выдавший</span> — закрыт: Возвращено гостю (подтверждено)" in page
    assert [endpoint for endpoint, _ in fake_push.sent] == [phone]
    told = json.loads(fake_push.sent[0][1])["body"]
    assert told.startswith("Возврат гостю по хвосту") and "307" not in told


async def test_signer_is_told_when_signature_was_not_recorded(
    client: AsyncClient,
    portal_hotel: PortalHotel,
    shared_redis: object,
    fake_push: RecordingPush,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Пароль подошёл, а редакцию за это время открыли: подписи нет, но подписант знает."""
    await _configure(portal_hotel.tenant_id)
    out_login, out_id = await _desk(portal_hotel, "Алия Сдающая")
    _, in_id = await _desk(portal_hotel, "Берик Принимающий")
    phone = await _phone(portal_hotel.tenant_id, in_id)
    await submit_login(client, out_login)
    api = await _frozen(client, out_id, in_id)
    _change_while_checking(monkeypatch, client, f"{api}/reopen")

    intent = {"kind": "sign_here", "signer": str(in_id), "revision": 1, "remark": ""}
    status, refused = await _here(client, api, intent)
    assert (status, refused["error"]["code"]) == (409, "ERR-HANDOVER-002")
    assert [endpoint for endpoint, _ in fake_push.sent] == [phone]
    told = json.loads(fake_push.sent[0][1])
    assert told["title"] == "Введён ваш пароль" and told["url"] == PAGE
    assert told["body"].startswith("Подпись смены — на общем экране, ")
    assert "Действие не записано." in told["body"] and "Это не вы?" in told["body"]


@pytest.mark.parametrize(
    ("password", "code", "pushes"),
    [(PASSWORD, "ERR-HANDOVER-002", 1), ("wrong-password!", "ERR-AUTH-017", 0)],
)
async def test_giver_is_told_when_return_was_not_recorded(
    client: AsyncClient,
    portal_hotel: PortalHotel,
    shared_redis: object,
    fake_push: RecordingPush,
    monkeypatch: pytest.MonkeyPatch,
    password: str,
    code: str,
    pushes: int,
) -> None:
    """Хвост изменили, пока шла сверка: о верном пароле владелец узнаёт, о чужом — нет."""
    await _configure(portal_hotel.tenant_id)
    login, _ = await _desk(portal_hotel, "Алия Стойка")
    _, giver_id = await _desk(portal_hotel, "Берик Выдавший")
    phone = await _phone(portal_hotel.tenant_id, giver_id)
    await submit_login(client, login)
    body = {"rooms": "307", "kind": "deposit", "amount": "20000", "currency": "", "text": "Суть"}
    _, tail = await _post(client, TAILS, body)
    api = f"{TAILS}/{tail['id']}"
    _change_while_checking(
        monkeypatch, client, f"{api}/fields", {"name": "amount", "value": "25000"}
    )

    intent = {"kind": "return_here", "signer": str(giver_id)}
    _, refused = await _here(client, api, intent, password)
    assert refused["error"]["code"] == code
    assert [endpoint for endpoint, _ in fake_push.sent] == [phone] * pushes
    if pushes:
        told = json.loads(fake_push.sent[0][1])
        assert told["title"] == "Введён ваш пароль" and told["url"] == f"{PAGE}?tab=tails"
        assert told["body"].startswith("Возврат гостю по хвосту — на общем экране, ")
        assert "Действие не записано." in told["body"] and "307" not in told["body"]


async def test_refusals_and_flag_off(
    client: AsyncClient, portal_hotel: PortalHotel, shared_redis: object
) -> None:
    await _configure(portal_hotel.tenant_id)
    out_login, out_id = await _desk(portal_hotel, "Алия Сдающая")
    _, in_id = await _desk(portal_hotel, "Берик Принимающий")
    await submit_login(client, out_login)
    api = await _frozen(client, out_id, in_id)
    intent = {"kind": "sign_here", "signer": str(in_id), "revision": 1, "remark": ""}
    _, begun = await _post(client, f"{api}/begin", {"intent": intent})
    answer = {"intent": intent, "challenge_id": begun["challenge_id"]}
    status, refused = await _post(
        client, f"{api}/complete", {**answer, "password": "wrong-password!"}
    )
    assert (status, refused["error"]["code"]) == (403, "ERR-AUTH-017")
    assert refused["error"]["details"] == [{"reason": "password"}]
    # Ключ устройства — только в своей сессии; введённое в ответ не возвращается.
    status, refused = await _post(client, f"{api}/complete", {**answer, "credential": "{}"})
    assert status == 422
    both = {**answer, "credential": "{}", "password": "secret-of-colleague"}
    response = await client.post(f"{api}/complete", json=both, headers={"origin": "https://test"})
    assert response.status_code == 422 and "secret-of-colleague" not in response.text

    await _configure(portal_hotel.tenant_id, colleague=False)
    page = (await client.get(PAGE, params=SHIFT)).text
    assert "Берик Принимающий — ждём подписи" in page
    assert "Подписать здесь паролем" not in page and "data-colleague-confirm" not in page
    status, refused = await _post(client, f"{api}/begin", {"intent": intent})
    assert (status, refused["error"]["code"]) == (404, "ERR-HANDOVER-001")
    tails = (await client.get(PAGE, params={"tab": "tails"})).text
    assert "data-colleague" not in tails
