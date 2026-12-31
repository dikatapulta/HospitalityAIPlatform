"""Доработка любой служебной записки — экраны и печать (spec 0095 §5.2, #1957) по HTTP.

Путь основателя целиком (тело #1957): финдиректор на своём этапе поручает автору, тот сдаёт с новым
счётом, финдиректор подписывает, ветка идёт дальше, в печати — лист новой редакции и первая
приложением с подписями. Утверждающий, подписавший до правки, подтверждает её — без него записка не
закрывается. Правила — тесты модуля (`test_revisions.py`, `test_revision_approvals.py`,
`test_revision_files.py`), скрипты страниц — `tests/browser/test_memo_rework.py`.

F811 отключён на файл: фикстуры реимпортированы, и параметр теста обязан называться как они.
"""

# ruff: noqa: F811

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any

import pytest
from httpx import AsyncClient, Response

from hospitality.modules.budgets.api import PurchaseState
from hospitality.platform.config import mutate_tenant_config
from hospitality.platform.models import StaffAction, StaffRole
from hospitality.platform.staff_team import deactivate_member
from hospitality.shared.db import platform_session_scope
from hospitality.staff_portal import memos_revision_texts as rtexts
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal import memos_waiting
from hospitality.staff_portal.tests.conftest import PortalHotel
from hospitality.staff_portal.tests.test_budgets_purchases import drafted, make_desk, purchase_of
from hospitality.staff_portal.tests.test_memos_attachments_paper import PDF
from hospitality.staff_portal.tests.test_memos_attachments_screens import _upload
from hospitality.staff_portal.tests.test_memos_deposit_screens import _journal
from hospitality.staff_portal.tests.test_memos_execution_screens import (
    Desk,
    desk,  # noqa: F401  (фикстура для pytest)
)
from hospitality.staff_portal.tests.test_memos_payout_screens import (
    ROOMS,
    _drafted,
    _keys,
    payouts,  # noqa: F401  (фикстура для pytest)
)
from hospitality.staff_portal.tests.test_memos_revision_screens import (
    _bodies,
    _post,
    _revised,
    _steps,
)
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
    app,  # noqa: F401  (фикстура для pytest)
    fake_push,  # noqa: F401  (фикстура для pytest)
    shared_redis,  # noqa: F401  (фикстура для pytest)
    stand,  # noqa: F401  (фикстура для pytest)
)
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура для pytest)
from tests.test_staff_auth import PASSWORD

pytestmark = pytest.mark.usefixtures("fake_file_storage")

APPROVERS = f"{API}/templates/approvers"
NEW_TITLE = "Закупка 42 полотенец"
NEW_BODY = "Прошу закупить 42 полотенца.\nК пятнице."


@dataclass
class Trio:
    """Автор, этап 1 «Снабжение», этап 2 «Финдиректор» и посторонний; записка со счётом — на
    этапе 2: снабжение подписало."""

    stand: dict[str, AsyncClient]
    ids: dict[str, uuid.UUID]
    phones: dict[str, str]
    memo_id: str
    old_file: dict[str, str]

    def __getitem__(self, who: str) -> AsyncClient:
        return self.stand[who]

    async def card(self, who: str) -> str:
        page = await self.stand[who].get(f"{MEMOS}/{self.memo_id}")
        assert page.status_code == 200, page.text
        return page.text

    @property
    def number(self) -> str:
        return self._number

    async def read_number(self) -> None:
        found = re.search(r"СЗ-\d{4}/\d+", await self.card("author"))
        assert found is not None
        self._number = found.group(0)


async def _switch(hotel: PortalHotel, **fields: object) -> None:
    async with platform_session_scope() as session:
        await mutate_tenant_config(
            session, hotel.tenant_id, lambda config: config.model_copy(update=fields)
        )


async def _trio(
    stand: dict[str, AsyncClient], hotel: PortalHotel, *approvers: str, **fields: object
) -> Trio:
    await _hotel(hotel.tenant_id)
    names = {
        "author": "Айгуль Автор",
        "signer": "Бекжан Снабженец",
        "boss": "Дана Финдиректор",
        "stranger": "Посторонний",
    }
    roles = {"boss": StaffRole.MANAGER}
    ids = {
        who: await _member(stand[who], hotel, name, roles.get(who, StaffRole.STAFF))
        for who, name in names.items()
    }
    await _switch(
        hotel,
        **{
            "memo_attachments_enabled": True,
            "memo_revisions_enabled": True,
            "memo_approver_ids": tuple(ids[who] for who in approvers),
            **fields,
        },
    )
    phones = {who: await _phone(hotel.tenant_id, user_id) for who, user_id in ids.items()}
    memo_id = await _draft(stand["author"], ids["boss"], [ids["signer"]])
    old_file = await _upload(stand["author"], memo_id, PDF, "Счёт.pdf", "application/pdf")
    assert await _confirmed(stand["author"], memo_id, {"kind": "send"}) == "signing"
    assert await _confirmed(stand["signer"], memo_id, {"kind": "sign"}) == "signing"
    trio = Trio(stand, ids, phones, memo_id, old_file)
    await trio.read_number()
    return trio


async def _stage(client: AsyncClient, memo_id: str, data: bytes, name: str) -> Response:
    return await client.post(
        f"{API}/{memo_id}/revision/files",
        files={"file": (name, data, "application/pdf")},
        headers=SAME_ORIGIN,
    )


def _change(base: int, *files: str, title: str = NEW_TITLE, body: str = NEW_BODY) -> dict[str, Any]:
    return {
        "kind": "revise",
        "base_revision": base,
        "title": title,
        "body": body,
        "attachment_ids": list(files),
    }


async def _approve(client: AsyncClient, memo_id: str, revision: int) -> Response:
    """«Подтвердить» окном целиком; отказ начала — его ответ."""
    intent = {"kind": "approve_revision", "revision": revision}
    path = f"{API}/{memo_id}/revision/approval"
    begun = await client.post(f"{path}/begin", json={"intent": intent}, headers=SAME_ORIGIN)
    if begun.status_code != 200:
        return begun
    answer = {"challenge_id": begun.json()["challenge_id"], "password": PASSWORD}
    return await client.post(
        f"{path}/complete", json={"intent": intent, **answer}, headers=SAME_ORIGIN
    )


def _reason(response: Response) -> tuple[int, str | None]:
    details = response.json()["error"].get("details") or [{}]
    return response.status_code, details[0].get("reason")


def _order(page: str, *marks: str) -> bool:
    """Каждая метка есть после предыдущей."""
    place = 0
    for mark in marks:
        place = page.find(mark, place)
        if place < 0:
            return False
    return True


async def test_founder_path_from_rework_to_the_printed_stack(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, fake_push: RecordingPush
) -> None:
    trio = await _trio(stand, portal_hotel)
    author, supply, finance, memo_id = trio["author"], trio["signer"], trio["boss"], trio.memo_id

    # Две кнопки с пояснениями, окно словами основателя, автор первым; прежних слов нет.
    card = await trio.card("boss")
    for text in (rtexts.REWORK, rtexts.REWORK_HINT, rtexts.RETURN, rtexts.RETURN_HINT):
        assert text in card
    assert rtexts.COMMENT_LABEL in card and f">{texts.ACTION_RETURN}</button>" not in card
    window = card[card.index("data-rework aria") :]
    assert _order(
        window, rtexts.TO_WHOM, rtexts.AUTHOR_FIRST, "Айгуль Автор", rtexts.OTHER_PEOPLE,
        "Бекжан Снабженец", rtexts.STEP_NOTE, rtexts.SEND,
    )  # fmt: skip
    # Подписавшему и автору кнопок нет, поручить им нечего.
    assert "data-rework-open" not in await trio.card("signer") + await trio.card("author")
    assert await _post(supply, memo_id, "assign", _steps((trio.ids["author"], "Иначе"))) == 409

    note = "В счёте другая сумма"
    assert await _post(finance, memo_id, "assign", _steps((trio.ids["author"], note))) == 200
    assert _bodies(fake_push, trio.phones["author"])[-1] == rtexts.PUSH_ASSIGNED.format(
        number=trio.number
    )
    card = await trio.card("author")
    assert f"Дана Финдиректор просит доработать записку: {note}" in card
    assert rtexts.SUBMIT in card and f'value="{TITLE}"' in card and "Счёт.pdf" in card

    # Новый счёт — только у приложившего, пока доработку не сдали.
    denied = await author.post(
        f"{API}/{memo_id}/revision/files", files={"file": ("2.pdf", PDF, "application/pdf")}
    )
    assert denied.status_code == 403  # без Origin — щит загрузки
    assert (await _stage(finance, memo_id, PDF, "Чужой.pdf")).status_code == 409
    assert (await _stage(trio["stranger"], memo_id, PDF, "Чужой.pdf")).status_code == 404
    extra = (await _stage(author, memo_id, PDF, "Лишний.pdf")).json()
    staged = await _stage(author, memo_id, PDF + b"%2", "Счёт 2.pdf")
    assert staged.status_code == 200, staged.text
    new_file = staged.json()
    assert (new_file["name"], new_file["meta"]) == ("Счёт 2.pdf", "PDF, 1 КБ")
    assert f'data-id="{new_file["id"]}" data-staged' in await trio.card("author")
    assert "Счёт 2.pdf" not in await trio.card("boss")
    assert (await finance.get(new_file["href"])).status_code == 404
    drop = f"{API}/{memo_id}/revision/files/{extra['id']}/remove"
    assert (await finance.post(drop, json={}, headers=SAME_ORIGIN)).status_code == 404
    assert (await author.post(drop, json={}, headers=SAME_ORIGIN)).status_code == 200
    assert "Лишний.pdf" not in await trio.card("author")

    assert await _revised(author, memo_id, _change(1, new_file["id"])) == 200
    assert _bodies(fake_push, trio.phones["boss"])[-1] == rtexts.PUSH_SUBMITTED.format(
        number=trio.number
    )
    changed = (
        f"В записку {trio.number} внесены изменения. Ваша подпись осталась под первой редакцией"
    )
    assert _bodies(fake_push, trio.phones["signer"])[-1] == changed

    # Финдиректору — изменения по словам и файлам, первая редакция — приложением сама.
    card = await trio.card("boss")
    assert "<del>40</del><ins>42</ins>" in card and rtexts.TITLE_CHANGED in card
    assert rtexts.FILE_ADDED in card and rtexts.FILE_REMOVED in card
    assert "Вложения (2)" in card and "Первая редакция от " in card
    assert f'href="{MEMOS}/{memo_id}/print?edition=1"' in card
    assert changed not in card and f"{changed}." in await trio.card("signer")
    # Старая страница не подпишет новую редакцию; с новой записка согласована — этап 1 не нужен.
    stale = await finance.post(
        f"{API}/{memo_id}/begin",
        json={"intent": {"kind": "sign", "revision": 1}},
        headers=SAME_ORIGIN,
    )
    assert _reason(stale) == (409, "outdated")
    assert await _confirmed(finance, memo_id, {"kind": "sign", "revision": 2}) == "approved"

    # Стопка: записка, новый счёт, первая редакция с подписями под ней, её счёт.
    page = (await author.get(f"{MEMOS}/{memo_id}/print")).text
    sheets = f"{MEMOS}/{memo_id}/attachments/{{}}/sheets"
    assert _order(
        page, "2. <span class=\"memo-paper-edition\">Первая редакция от ",
        sheets.format(new_file["id"]), f"Приложение 2 к записке {trio.number}", "РЕДАКЦИЯ 1",
        "Подпись: Бекжан Снабженец", "заменена редакцией 2", sheets.format(trio.old_file["id"]),
    )  # fmt: skip
    assert page.count('class="memo-paper-running"') == 1 and note not in page
    edition = page[page.index("Приложение 2 к записке") :]
    assert TITLE in edition and NEW_TITLE not in edition and "Подпись: Дана" not in edition
    mark = (await author.get(sheets.format(trio.old_file["id"]))).json()["sheets"][0]["mark"]
    assert mark.startswith(f"Приложение 1 к записке {trio.number}, редакция 1")
    # Лист первой редакции — и отдельной страницей; последней и несуществующей так не открыть.
    alone = await supply.get(f"{MEMOS}/{memo_id}/print?edition=1")
    assert "РЕДАКЦИЯ 1" in alone.text and sheets.format(trio.old_file["id"]) in alone.text
    assert sheets.format(new_file["id"]) not in alone.text
    for number in (2, 0, 7):
        gone = await supply.get(f"{MEMOS}/{memo_id}/print?edition={number}")
        assert gone.status_code == 404
    assert (await trio["stranger"].get(f"{MEMOS}/{memo_id}/print?edition=1")).status_code == 404


async def test_approver_sees_everything_changed_since_his_signature(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, fake_push: RecordingPush
) -> None:
    """Утверждает этап 1; правок после него две — на карточке видны обе. Подписали все — записка
    ждёт его: строка у него, у автора и в «Напомнить»; подтвердил — согласована, автору пуш."""
    trio = await _trio(stand, portal_hotel, "signer")
    author, approver, finance = trio["author"], trio["signer"], trio["boss"]
    memo_id, number, old = trio.memo_id, trio.number, trio.old_file["id"]
    ask = rtexts.APPROVE_ASK.format(number=number)
    assert await _revised(finance, memo_id, _change(1, old, body=f"{NEW_BODY} Срочно.")) == 200
    assert _bodies(fake_push, trio.phones["signer"])[-1] == ask

    # Пока записка на доработке, подтверждать рано; «Забрать» — снова пора, и пуш об этом.
    assert await _post(finance, memo_id, "assign", _steps((trio.ids["author"], "Срок"))) == 200
    assert "data-revision-approve" not in await trio.card("signer")
    assert (await _approve(approver, memo_id, 2)).status_code == 409
    fake_push.sent.clear()
    assert await _post(finance, memo_id, "recall") == 200
    assert _bodies(fake_push, trio.phones["signer"]) == [ask]

    final = _change(2, title="Закупка 42 полотенец для бассейна")
    assert await _revised(finance, memo_id, final) == 200
    card = await trio.card("signer")
    assert ask in card and rtexts.APPROVE in card and 'data-revision="3"' in card
    # Сравнение — с первой редакцией, под которой его подпись, а не со второй.
    assert rtexts.DIFF_HINT.format(number=1) in card and "<ins>42</ins>" in card
    assert rtexts.FILE_REMOVED in card and "ред. 1; ред. 3 не подтверждена" in card
    assert rtexts.PATH_APPROVE in card and "Вложения (2)" in card
    other = await trio.card("boss")
    assert rtexts.PATH_AWAITING in other and "data-revision-approve" not in other

    assert await _confirmed(finance, memo_id, {"kind": "sign", "revision": 3}) == "signing"
    assert rtexts.LIST_APPROVE in (await approver.get(MEMOS)).text
    mine = await author.get(f"{MEMOS}/mine")
    assert rtexts.LIST_AWAITING.format(who="Бекжан Снабженец") in mine.text
    card = await trio.card("author")
    assert "Ждёт подтверждения изменений: Бекжан Снабженец · " in card
    assert "Ждёт подписи: " not in card
    reminded = await author.post(f"{API}/{memo_id}/remind", json={}, headers=SAME_ORIGIN)
    assert reminded.status_code == 200
    assert _bodies(fake_push, trio.phones["signer"])[-1] == (
        memos_waiting.PUSH_REMIND_APPROVE.format(number=number)
    )

    assert _reason(await _approve(approver, memo_id, 2)) == (409, "outdated")
    assert (await _approve(finance, memo_id, 3)).status_code == 409
    assert (await _approve(trio["stranger"], memo_id, 3)).status_code == 404
    done = await _approve(approver, memo_id, 3)
    assert (done.status_code, done.json()) == (200, {"status": "approved"})
    assert _bodies(fake_push, trio.phones["author"])[-1] == texts.PUSH_DECIDED
    card = await trio.card("signer")
    assert "ред. 3 подтверждена: подтверждено паролем кабинета" in card
    assert ask not in card and "Ваша подпись осталась" not in card


async def test_without_the_flag_nothing_changes(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    """Флаг снят: у обычной записки прежние кнопки и слова, поручить и приложить файл нельзя;
    карточки «Кто утверждает записки» у менеджера нет."""
    trio = await _trio(stand, portal_hotel, memo_revisions_enabled=False)
    card = await trio.card("boss")
    assert f'value="return">{texts.ACTION_RETURN}<' in card and texts.COMMENT_LABEL in card
    for gone in (rtexts.REWORK, rtexts.RETURN, "data-revision-open", "data-rework"):
        assert gone not in card
    steps = _steps((trio.ids["author"], "Исправьте"))
    assert await _post(trio["boss"], trio.memo_id, "assign", steps) == 409
    assert (await _stage(trio["boss"], trio.memo_id, PDF, "2.pdf")).status_code == 409
    assert rtexts.APPROVERS_TITLE not in (await trio["boss"].get(f"{MEMOS}/templates")).text
    body = {"user_ids": [], "password": PASSWORD}
    saved = await trio["boss"].post(APPROVERS, json=body, headers=SAME_ORIGIN)
    assert saved.status_code == 404


async def test_payout_goes_to_rework_only_to_its_author(payouts: Desk) -> None:
    """В окне — один автор и почему; заголовка в форме нет: его ведёт порядок. Автор ушёл из
    отеля — поручить некому, править самому можно."""
    await _switch(payouts.hotel, memo_revisions_enabled=True)
    memo_id = (await _drafted(payouts["author"], (await _keys(payouts))[ROOMS])).json()["id"]
    assert await _confirmed(payouts["author"], memo_id, {"kind": "send"}) == "signing"
    card = (await payouts["signer"].get(f"{MEMOS}/{memo_id}")).text
    assert rtexts.ONLY_AUTHOR in card and card.count("data-revision-person ") == 1
    assert f'value="{payouts.ids["author"]}" data-revision-person' in card
    form = card[card.index("data-revision-edit") :]
    assert 'name="title"' not in form and rtexts.FIXED_TITLE in form
    refused = await payouts["signer"].post(
        f"{API}/{memo_id}/revision/assign",
        json=_steps((payouts.ids["boss"], "Проверьте")),
        headers=SAME_ORIGIN,
    )
    assert _reason(refused) == (422, "author_revises")

    await deactivate_member(
        payouts.ids["author"], payouts.hotel.tenant_id, actor_user_id=payouts.ids["stranger"]
    )
    card = (await payouts["signer"].get(f"{MEMOS}/{memo_id}")).text
    assert "data-rework" not in card and "data-revision-open" in card and rtexts.RETURN in card


async def test_purchase_keeps_its_text_and_changes_the_invoice(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    """Под закупкой занята сумма (spec 0093 §4): заголовок и текст — только для чтения, счёт
    заменить можно; правка текста мимо формы — отказ словами «Бюджетов»."""
    desk = await make_desk(stand, portal_hotel)
    await _switch(portal_hotel, memo_revisions_enabled=True)
    author, signer = stand["author"], stand["signer"]
    memo_id = await drafted(author, desk, "50000")
    await _upload(author, memo_id, PDF, "Счёт.pdf", "application/pdf")
    assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"
    card = (await signer.get(f"{MEMOS}/{memo_id}")).text
    form = card[card.index("data-revision-edit") :]
    assert rtexts.PURCHASE_LOCKED in form and " readonly>" in form and 'name="title"' not in form
    found = re.search(r" readonly>([^<]*)</textarea>", form)
    assert found is not None
    body = found.group(1)
    new_file = (await _stage(signer, memo_id, PDF, "Счёт 2.pdf")).json()["id"]
    intent = {"kind": "revise", "base_revision": 1, "body": body, "attachment_ids": [new_file]}
    path = f"{API}/{memo_id}/revision/begin"
    changed = {**intent, "body": f"{body} И ещё 10."}
    refused = await signer.post(path, json={"intent": changed}, headers=SAME_ORIGIN)
    assert _reason(refused) == (422, "purchase_form")
    assert await _revised(signer, memo_id, intent) == 200


async def test_purchase_is_approved_by_the_approvers_confirmation(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    """Последним записку закрывает «Подтвердить» утверждающего, а не подпись: закупка обязана узнать
    об этом той же транзакцией, иначе сумма осталась бы «на согласовании»."""
    desk = await make_desk(stand, portal_hotel)
    await _switch(portal_hotel, memo_revisions_enabled=True, memo_approver_ids=(desk.signer_id,))
    author, approver, boss = stand["author"], stand["signer"], stand["boss"]
    memo_id = await drafted(author, desk, "50000", desk.signer_id, desk.boss_id)
    await _upload(author, memo_id, PDF, "Счёт.pdf", "application/pdf")
    assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"
    assert await _confirmed(approver, memo_id, {"kind": "sign"}) == "signing"
    form = (await boss.get(f"{MEMOS}/{memo_id}")).text
    found = re.search(r" readonly>([^<]*)</textarea>", form)
    assert found is not None
    new_file = (await _stage(boss, memo_id, PDF, "Счёт 2.pdf")).json()["id"]
    intent = {"base_revision": 1, "body": found.group(1), "attachment_ids": [new_file]}
    assert await _revised(boss, memo_id, {"kind": "revise", **intent}) == 200
    assert await _confirmed(boss, memo_id, {"kind": "sign", "revision": 2}) == "signing"
    assert (await purchase_of(desk, memo_id)).state is PurchaseState.PENDING
    assert (await _approve(approver, memo_id, 2)).json() == {"status": "approved"}
    assert (await purchase_of(desk, memo_id)).state is PurchaseState.APPROVED


async def test_acknowledger_sees_the_change_but_not_the_signed_sheet(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    """Ознакомляемому — текст с изменениями и строка о первой редакции; лист с подписями ему не
    открыть (spec 0077 §13.4), «Что исправить» он не видит."""
    trio = await _trio(stand, portal_hotel, memo_acknowledgements_enabled=True)
    author, finance, reader = trio["author"], trio["boss"], trio["stranger"]
    draft = {
        "title": TITLE,
        "body": "Прошу закупить 40 полотенец.",
        "recipient_ids": [str(trio.ids["boss"])],
        "ack_user_ids": [str(trio.ids["stranger"])],
    }
    made = await author.post(f"{API}/drafts", json=draft, headers=SAME_ORIGIN)
    memo_id = made.json()["id"]
    assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"
    steps = _steps((trio.ids["author"], "Число другое"))
    assert await _post(finance, memo_id, "assign", steps) == 200
    assert await _revised(author, memo_id, _change(1)) == 200
    assert await _confirmed(finance, memo_id, {"kind": "sign", "revision": 2}) == "approved"
    card = (await reader.get(f"{MEMOS}/{memo_id}")).text
    assert "<ins>" in card and "Первая редакция от " in card and "Число другое" not in card
    assert "print?edition" not in card and rtexts.EDITION_OPEN not in card
    assert (await reader.get(f"{MEMOS}/{memo_id}/print?edition=1")).status_code == 404
    # У записки без файлов стопка — из одной первой редакции.
    page = (await author.get(f"{MEMOS}/{memo_id}/print")).text
    assert "data-print-files" in page and "РЕДАКЦИЯ 1" in page and "data-sheets-href" not in page


async def test_manager_names_the_approvers(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    """С паролем того, кто сохраняет, и строкой журнала (sec#44); только действующие сотрудники, не
    больше пяти, только менеджер."""
    trio = await _trio(stand, portal_hotel)
    manager, signer = trio["boss"], trio.ids["signer"]
    page = (await manager.get(f"{MEMOS}/templates")).text
    assert rtexts.APPROVERS_TITLE in page and rtexts.APPROVERS_NONE in page

    async def save(client: AsyncClient, *ids: uuid.UUID, password: str | None = PASSWORD) -> int:
        body = {"user_ids": [str(user_id) for user_id in ids], "password": password}
        return (await client.post(APPROVERS, json=body, headers=SAME_ORIGIN)).status_code

    assert await save(trio["signer"], signer) == 403
    assert await save(manager, signer, password=None) == 403
    assert await save(manager, signer, password="wrong-password!") == 403
    assert await save(manager, uuid.uuid4()) == 422
    assert await save(manager, *(uuid.uuid4() for _ in range(6))) == 422
    assert await _journal(portal_hotel.tenant_id) == []

    assert await save(manager, signer, signer) == 200
    assert await _journal(portal_hotel.tenant_id) == [StaffAction.MEMO_APPROVERS_SAVED]
    page = (await manager.get(f"{MEMOS}/templates")).text
    assert f'value="{signer}" data-approver checked' in page
    # Настройка действует: правка после его подписи просит подтвердить.
    change = _change(1, trio.old_file["id"])
    assert await _revised(manager, trio.memo_id, change) == 200
    assert "data-revision-approve" in await trio.card("signer")
