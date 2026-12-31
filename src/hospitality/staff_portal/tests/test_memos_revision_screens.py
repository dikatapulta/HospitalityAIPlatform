"""Доработка записки о возврате депозита — экраны (spec 0095 §5, §6, §8; PR 4б серии #1397).

По HTTP: главбух на шаге проверки поручает доработку цепочкой (слово основателя 11.12) —
бухгалтеру, затем автору; правит тот, чья очередь, остальные пишут примечания; первый передаёт
дальше, последний сдаёт — записка снова у главбуха, на карточке и печати — редакции. Второй
тест — правка самим, «Пропустить», ушедший исполнитель и «Забрать доработку».

F811 отключён на файл: фикстуры реимпортированы, и параметр теста обязан называться как они.
"""

# ruff: noqa: F811

from __future__ import annotations

import re
import uuid

from httpx import AsyncClient

from hospitality.platform.models import StaffRole
from hospitality.platform.staff_team import deactivate_member
from hospitality.staff_portal import memos_revision_texts as rtexts
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.tests.conftest import PortalHotel
from hospitality.staff_portal.tests.test_memos_deposit_screens import (
    FIELDS,
    _hotel,
    _settings,
    _shown,
)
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

BODY = "Заказчик: ТОО «Банкет». Куда вернуть: на счёт."


async def _sent(author: AsyncClient) -> str:
    created = await author.post(
        f"{API}/drafts",
        json={
            "template_key": "deposit_refund",
            "title": "Возврат депозита за банкет",
            "body": BODY,
            "deposit": FIELDS,
        },
        headers=SAME_ORIGIN,
    )
    assert created.status_code == 200, created.text
    memo_id: str = created.json()["id"]
    assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"
    return memo_id


def _revise(base: int, body: str, prepayment: str = "150000") -> dict[str, object]:
    return {
        "kind": "revise",
        "base_revision": base,
        "body": body,
        "deposit": {**FIELDS, "prepayment": prepayment},
    }


async def _revised(client: AsyncClient, memo_id: str, intent: dict[str, object]) -> int:
    """Окно подтверждения новой редакции паролем; код ответа — 200 или отказ начала."""
    begun = await client.post(
        f"{API}/{memo_id}/revision/begin", json={"intent": intent}, headers=SAME_ORIGIN
    )
    if begun.status_code != 200:
        return begun.status_code
    done = await client.post(
        f"{API}/{memo_id}/revision/complete",
        json={"intent": intent, "challenge_id": begun.json()["challenge_id"], "password": PASSWORD},
        headers=SAME_ORIGIN,
    )
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "revised"
    return done.status_code


async def _post(client: AsyncClient, memo_id: str, path: str, body: object = None) -> int:
    response = await client.post(
        f"{API}/{memo_id}/revision/{path}", json=body or {}, headers=SAME_ORIGIN
    )
    return response.status_code


def _steps(*pairs: tuple[uuid.UUID, str]) -> dict[str, object]:
    return {"steps": [{"user_id": str(user_id), "note": note} for user_id, note in pairs]}


def _bodies(fake: RecordingPush, endpoint: str) -> list[str]:
    return [push["body"] for push in _pushes(fake, endpoint)]


async def test_chain_revision_over_http(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, fake_push: RecordingPush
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
    phones = {
        user_id: await _phone(portal_hotel.tenant_id, user_id)
        for user_id in (author_id, accountant_id, helper_id)
    }
    saved = await gm.post(
        f"{API}/templates/deposit", json=_settings(accountant_id, gm_id), headers=SAME_ORIGIN
    )
    assert saved.status_code == 200, saved.text
    memo_id = await _sent(author)
    card_url = f"{MEMOS}/{memo_id}"

    # Главбух на шаге проверки: «Изменить» и «Поручить доработку» с выбором людей.
    card = await accountant.get(card_url)
    assert rtexts.EDIT in card.text and "data-revision-assign" in card.text
    # Флага доработки нет: слова панели — те, что в подписанном положении о записках (§5.2).
    assert f">{rtexts.ASSIGN}</button>" in card.text and rtexts.REWORK_HINT not in card.text
    assert f">{texts.ACTION_RETURN}</button>" in card.text and rtexts.RETURN not in card.text
    assert rtexts.OTHER_PEOPLE in card.text and "Бота Бухгалтер" in card.text
    found = re.search(r"</span> · ([^<]+)</p>", card.text)
    assert found is not None
    number = found.group(1)
    assert await _post(accountant, memo_id, "assign", _steps((accountant_id, "Сам"))) == 422
    chain = _steps((helper_id, "Сверьте сумму"), (author_id, "Допишите номер договора"))
    assert await _post(accountant, memo_id, "assign", chain) == 200
    assert _bodies(fake_push, phones[helper_id])[-1] == rtexts.PUSH_ASSIGNED.format(number=number)

    # Бухгалтер — его очередь: задание, «Готово — передать дальше» и кто следующий.
    card = await helper.get(card_url)
    assert "На доработке — Бота Бухгалтер" in card.text
    assert "Дана Главбух просит доработать записку: Сверьте сумму" in card.text
    assert rtexts.HAND_ON in card.text and "Дальше — Айгуль Автор." in card.text
    assert "Допишите номер договора" in card.text  # чужое задание видно

    # Автор — не его очередь: правки нет, примечание — да; пуш остальным участникам доработки.
    card = await author.get(card_url)
    assert rtexts.NOT_YOUR_TURN in card.text and rtexts.HAND_ON not in card.text
    assert await _revised(author, memo_id, _revise(1, f"{BODY} Иначе.")) == 409
    assert await _post(author, memo_id, "note", {"text": "Договор — в папке банкетов"}) == 200
    note_push = rtexts.PUSH_NOTE.format(number=number)
    assert _bodies(fake_push, phones[accountant_id])[-1] == note_push
    assert _bodies(fake_push, phones[helper_id])[-1] == note_push

    # Бухгалтер передаёт дальше: автору — его очередь и «внесены изменения» (он подписал отправкой).
    edited = "Заказчик: ТОО «Банкет». Сумма сверена.\nКуда вернуть: на счёт."
    assert await _revised(helper, memo_id, _revise(1, edited, "120000")) == 200
    assert _bodies(fake_push, phones[author_id])[-2:] == [
        f"В записку {number} внесены изменения. Ваша подпись осталась под первой редакцией",
        rtexts.PUSH_ASSIGNED.format(number=number),
    ]
    card = await author.get(card_url)
    assert (
        rtexts.SUBMIT in card.text and "После сдачи записка вернётся к Дана Главбух." in card.text
    )
    assert "передал(а) дальше — ред. 2" in card.text
    unchanged = await author.post(
        f"{API}/{memo_id}/revision/begin",
        json={"intent": _revise(2, edited, "120000.00")},
        headers=SAME_ORIGIN,
    )
    assert unchanged.status_code == 422
    assert unchanged.json()["error"]["details"][0]["reason"] == "unchanged"
    final = "Заказчик: ТОО «Банкет», договор № 7. Сумма сверена.\nКуда вернуть: на счёт."
    assert await _revised(author, memo_id, _revise(2, final, "120000")) == 200
    assert _bodies(fake_push, phones[accountant_id])[-1] == rtexts.PUSH_SUBMITTED.format(
        number=number
    )

    # Главбух: записка снова на проверке; текст с изменениями, поля с прежним значением,
    # редакции, «ред. 1» у строки автора, примечания остались.
    card = await accountant.get(card_url)
    assert "На шаге «Проверка»" in card.text and rtexts.EDIT in card.text
    assert "правил(а) Айгуль Автор по поручению Дана Главбух" in card.text
    assert "<ins>" in card.text and "<del>" in card.text
    assert rtexts.PREVIOUS in card.text and "Редакция 1 от " in card.text
    assert "Что исправить: Допишите номер договора" in card.text
    assert "ред. 1" in card.text and "Договор — в папке банкетов" in card.text
    assert _shown(card) == 3
    assert await _confirmed(accountant, memo_id, {"kind": "sign", "revision": 3}) == "signing"

    # Печать: изменения, «ред. k» у подписей, прежние редакции — приложениями с подписями (§5.2).
    sheet = await author.get(f"{MEMOS}/{memo_id}/print")
    assert sheet.status_code == 200
    assert "Первая редакция от " in sheet.text and "Редакция 2 от " in sheet.text
    assert "РЕДАКЦИЯ 1" in sheet.text and "РЕДАКЦИЯ 2" in sheet.text
    assert rtexts.PAPER_TAIL in sheet.text
    memo_sheet = sheet.text[: sheet.text.index("data-memo-files")]
    for editor in ("правил(а) Айгуль Автор", "правил(а) Бота Бухгалтер"):  # кто внёс каждую
        assert f"{editor} по поручению Дана Главбух" in memo_sheet
    assert "ред. 1" in sheet.text and "ред. 3" in sheet.text
    assert "<del>" in sheet.text and "Допишите номер договора" not in sheet.text


async def test_edit_skip_gone_and_recall_over_http(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, fake_push: RecordingPush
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
    author_phone = await _phone(portal_hotel.tenant_id, author_id)
    saved = await gm.post(
        f"{API}/templates/deposit", json=_settings(accountant_id, gm_id), headers=SAME_ORIGIN
    )
    assert saved.status_code == 200, saved.text
    memo_id = await _sent(author)
    card_url = f"{MEMOS}/{memo_id}"

    # «Изменить» — редакция 2 самим главбухом, без «по поручению»; автору — «внесены изменения».
    assert await _revised(accountant, memo_id, _revise(1, f"{BODY} Сверено.")) == 200
    assert _bodies(fake_push, author_phone)[-1].startswith("В записку ")
    card = await accountant.get(card_url)
    assert "Редакция 2 от " in card.text and "правил(а) Дана Главбух" in card.text
    assert "по поручению" not in card.text

    # Поручение одному, «Пропустить» — только поручивший; пропуск последнего — снова подпись.
    assert await _post(accountant, memo_id, "assign", _steps((helper_id, "Проверьте"))) == 200
    # Последнему в цепочке — свой вопрос: следующего нет, доработка закончится (#1418).
    card = await accountant.get(card_url)
    assert rtexts.SKIP_LAST_CONFIRM.format(name="Бота Бухгалтер") in card.text
    assert await _post(helper, memo_id, "skip") == 409
    assert await _post(accountant, memo_id, "skip") == 200
    card = await accountant.get(card_url)
    assert "На шаге «Проверка»" in card.text and f"<h2>{rtexts.TASK_TITLE}</h2>" not in card.text

    # Цепочка двоим; бухгалтер ушёл из отеля — поручивший видит это; «Забрать доработку».
    chain = _steps((helper_id, "Проверьте"), (author_id, "Допишите"))
    assert await _post(accountant, memo_id, "assign", chain) == 200
    card = await accountant.get(card_url)
    assert "Сейчас у Бота Бухгалтер" in card.text
    assert rtexts.SKIP in card.text and rtexts.RECALL in card.text
    assert rtexts.SKIP_CONFIRM.format(name="Бота Бухгалтер") in card.text
    assert rtexts.GONE.format(name="Бота Бухгалтер") not in card.text
    await deactivate_member(helper_id, portal_hotel.tenant_id, actor_user_id=gm_id)
    card = await accountant.get(card_url)
    assert "больше не работает в отеле" in card.text
    assert await _post(accountant, memo_id, "recall") == 200
    card = await author.get(card_url)
    assert f"<h2>{rtexts.TASK_TITLE}</h2>" not in card.text and "На шаге «Проверка»" in card.text
