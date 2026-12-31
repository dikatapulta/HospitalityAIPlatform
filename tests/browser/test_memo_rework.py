"""Доработка любой записки (spec 0095 §5.2, #1957) против `live`: окно «На доработку», форма правки
с файлами, «Подтвердить» утверждающего, прежняя редакция в стопке печати, «Кто утверждает записки».

Окно с цепочкой, «Убрать» и «Вернуть» прежнего файла, загрузку нового и намерения окна подтверждения
делает только скрипт страницы — тест сервера их не видит. Вошедший — менеджер сида; подтверждению
нужен Redis, а у `live` его нет: записку до него доводят функции модуля, ответы окна подменены.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest

from hospitality.modules.memos import api as memos_api
from hospitality.platform.config import load_tenant_config
from hospitality.platform.config_cache import clear_tenant_config_cache
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_memo_stages import set_member_memo_stage
from hospitality.shared.db import platform_session_scope
from hospitality.staff_portal import memos_revision_texts as rtexts
from tests.browser.chrome import Tab
from tests.browser.live import Live
from tests.browser.test_memo_execution import (
    _click,
    _open,
    _staff,
    _switch,
    _text,
    desk,  # noqa: F401  (фикстура для pytest)
)
from tests.browser.test_memo_print_files import (
    NO_DIALOG,
    WITH_FILES,
    _paper,
    _press,
    _printed,
)
from tests.browser.test_memo_print_files import _text as _page
from tests.test_file_pages import make_pdf
from tests.test_staff_auth import PASSWORD

pytestmark = pytest.mark.browser

DOCK = ".memo-dock [data-rework-open]"
FORM = "[data-revision-edit]"
APPROVERS = "[data-approvers]"
STROKES = memos_api.SignatureStrokes(strokes=(((10, 20), (300, 200), (600, 120)),))
# Окно подтверждения паролем: что ушло на сервер, переживает перезагрузку карточки.
CONFIRMED = """
const real = window.fetch;
const answer = (body) => Promise.resolve(new Response(JSON.stringify(body),
    {status: 200, headers: {"Content-Type": "application/json"}}));
window.fetch = (url, options) => {
    if (/\\/begin$/.test(url)) return answer({challenge_id: "c", options: null});
    if (/\\/complete$/.test(url)) {
        sessionStorage.setItem("sent", JSON.stringify({url: url, body: JSON.parse(options.body)}));
        return answer({status: "done"});
    }
    return real(url, options);
};
1
"""


async def _confirm(staff: StaffContext, memo_id: uuid.UUID, intent: Any) -> None:
    request = await memos_api.begin_action(staff, memo_id, intent)
    answer = memos_api.PasswordAnswer(
        challenge_id=request.challenge_id, password=PASSWORD, client_ip="test"
    )
    await memos_api.complete_action(staff, memo_id, intent, answer)


async def _sent(live: Live, *signers: tuple[StaffContext | uuid.UUID, int]) -> tuple[Any, Any]:
    """Записка со счётом, отправленная автором получателям с этапами; автор и id записки."""
    author = await _staff(live, "Айгуль Автор")
    chief = uuid.UUID(live.staff[1]["user_id"])
    ids = []
    for signer, stage in signers:
        user_id = signer if isinstance(signer, uuid.UUID) else signer.user_id
        await set_member_memo_stage(
            user_id, live.tenant_id, stage, required=False, actor_user_id=chief
        )
        ids.append(user_id)
    await memos_api.set_signature_sample(author, STROKES)
    memo_id = await memos_api.create_draft(
        author,
        memos_api.MemoDraftInput(
            title="Закупка 40 полотенец",
            body="Прошу закупить 40 банных полотенец.\nСумма — 120 000 ₸, счёт приложен.",
            recipient_ids=tuple(ids),
        ),
    )
    await memos_api.attach_file(author, memo_id, make_pdf(1), "Счёт.pdf")
    await _confirm(author, memo_id, memos_api.SendIntent())
    return author, memo_id


async def _at_the_manager(live: Live) -> tuple[Any, Any]:
    """Этап 1 подписал, записка у менеджера сида."""
    await _switch(live, memo_routes_enabled=False, memo_revisions_enabled=True)
    first = await _staff(live, "Бекжан Снабженец")
    await memos_api.set_signature_sample(first, STROKES)
    author, memo_id = await _sent(live, (first, 1), (uuid.UUID(live.staff[0]["user_id"]), 2))
    await _confirm(first, memo_id, memos_api.SignIntent())
    return author, memo_id


def _sent_intent(tab: Tab) -> tuple[str, dict[str, Any]]:
    """Ввести пароль в окне подтверждения; куда ушло и какое намерение."""
    tab.wait("document.querySelector('[data-memo-confirm]').open")
    tab.wait("!document.querySelector('[data-confirm-password-box]').hidden")
    tab.type("[data-confirm-password]", "любой")
    _click(tab, "[data-confirm-password-box] button[type=submit]")
    sent = json.loads(tab.wait('sessionStorage.getItem("sent")'))
    return sent["url"].split("/revision/", 1)[1], sent["body"]["intent"]


def test_recipient_sends_the_memo_to_rework(tab: Tab, desk: Live) -> None:  # noqa: F811
    """Две кнопки с пояснениями; окно: автор первым, комментарий из панели — уже в «Что исправить»,
    второй человек встаёт в очередь; «Отправить» — записка на доработке у автора."""
    author, memo_id = desk.check(lambda: _at_the_manager(desk))
    _open(tab, desk, f"memos/{memo_id}", DOCK)
    assert _text(tab, DOCK) == f"{rtexts.REWORK}{rtexts.REWORK_HINT}"
    assert _text(tab, ".memo-dock [value=return]") == f"{rtexts.RETURN}{rtexts.RETURN_HINT}"

    tab.type("#memo-comment", "Сумма в счёте другая")
    tab.tap(DOCK)
    tab.wait("document.querySelector('[data-rework]').open")
    first = "[data-rework] [data-people-group]:first-of-type"
    assert _text(tab, f"{first} legend") == rtexts.AUTHOR_FIRST
    status = "[data-rework] [data-revision-status]"
    _click(tab, "[data-rework] button[type=submit]")
    assert _text(tab, status) == rtexts.MESSAGES["pick"]
    tab.tap(f'{first} [data-revision-person][value="{author.user_id}"]')
    note = "[data-revision-chain] li:nth-child({}) textarea"
    assert tab.eval(f"document.querySelector('{note.format(1)}').value") == "Сумма в счёте другая"
    other = desk.staff[1]["user_id"]
    _click(tab, f'[data-revision-person][value="{other}"]')
    _click(tab, "[data-rework] button[type=submit]")
    assert _text(tab, status) == rtexts.MESSAGES["notes"]
    _click(tab, "[data-revision-chain] li:nth-child(2) [data-step-remove]")
    assert not tab.eval(
        f"document.querySelector('[data-revision-person][value=\"{other}\"]').checked"
    )
    _click(tab, "[data-rework] button[type=submit]")

    tab.wait("document.querySelector('.memo-chain-current')")
    assert "На доработке — Айгуль Автор" in _text(tab, ".memo-leaf-head")
    assert _text(tab, ".memo-chain-current .memo-body") == "Сумма в счёте другая"


def test_recipient_edits_the_title_and_replaces_the_file(
    tab: Tab,
    desk: Live,  # noqa: F811
    tmp_path: Path,
) -> None:
    """«Изменить»: без правки — «Вы ничего не изменили»; убранный счёт возвращается и убирается
    снова, новый грузится сразу; в намерении — заголовок и только новый файл."""
    _, memo_id = desk.check(lambda: _at_the_manager(desk))
    _open(tab, desk, f"memos/{memo_id}", "[data-revision-open]")
    tab.eval(CONFIRMED)
    _click(tab, "[data-revision-open]")
    assert not tab.eval(f"document.querySelector('{FORM}').hidden")
    _click(tab, f"{FORM} button[type=submit]")
    assert _text(tab, f"{FORM} [data-revision-status]") == rtexts.MESSAGES["unchanged"]

    old = f"{FORM} [data-file]:not([data-staged])"
    for word, removed in (("Вернуть", True), ("Убрать", False), ("Вернуть", True)):
        _click(tab, f"{old} [data-file-remove]")
        assert _text(tab, f"{old} [data-file-remove]") == word
        assert tab.eval(f"document.querySelector('{old}').matches('.is-removed')") is removed
    invoice = tmp_path / "Счёт 2.pdf"
    invoice.write_bytes(make_pdf(1))
    tab.upload(f"{FORM} [data-files-input]", str(invoice))
    new_id = tab.wait(f"document.querySelector('{FORM} [data-staged]')?.dataset.id")
    assert "Счёт 2.pdf" in _text(tab, f"{FORM} [data-staged]")

    tab.eval(f"document.querySelector('{FORM} [name=title]').value = 'Закупка 42 полотенец'; 1")
    _click(tab, f"{FORM} button[type=submit]")
    where, intent = _sent_intent(tab)
    assert where == "complete"
    assert intent == {
        "kind": "revise",
        "base_revision": 1,
        "title": "Закупка 42 полотенец",
        "body": "Прошу закупить 40 банных полотенец.\nСумма — 120 000 ₸, счёт приложен.",
        "attachment_ids": [new_id],
    }
    # Файл уже на сервере: после перезагрузки он в форме, и сама по себе это правка.
    tab.goto(f"{desk.base}/staff/{desk.slug}/memos/{memo_id}")
    assert tab.eval(f"document.querySelector('{FORM} [data-staged]').dataset.id") == new_id
    _click(tab, "[data-revision-open]")
    _click(tab, f"{FORM} [data-staged] [data-file-remove]")
    tab.wait(f"!document.querySelector('{FORM} [data-staged]')")
    _click(tab, f"{FORM} button[type=submit]")
    assert _text(tab, f"{FORM} [data-revision-status]") == rtexts.MESSAGES["unchanged"]


async def _changed_after_the_manager(live: Live) -> Any:
    """Менеджер сида — утверждающий и подписал на этапе 1; этап 2 исправил и заменил счёт."""
    manager = uuid.UUID(live.staff[0]["user_id"])
    await _switch(
        live, memo_routes_enabled=False, memo_revisions_enabled=True, memo_approver_ids=(manager,)
    )
    editor = await _staff(live, "Дана Главбух")
    _, memo_id = await _sent(live, (manager, 1), (editor, 2))
    boss = StaffContext(
        **{**editor.__dict__, "user_id": manager, "login": live.staff[0]["login"]},
    )
    await memos_api.set_signature_sample(boss, STROKES)
    intent = memos_api.SignIntent()
    request = await memos_api.begin_action(boss, memo_id, intent)
    answer = memos_api.PasswordAnswer(
        challenge_id=request.challenge_id, password=live.staff[0]["password"], client_ip="test"
    )
    await memos_api.complete_action(boss, memo_id, intent, answer)
    new_file = await memos_api.attach_revision_file(editor, memo_id, make_pdf(1), "Счёт 2.pdf")
    draft = memos_api.RevisionDraft(
        base_revision=1,
        title="Закупка 42 полотенец",
        body="Прошу закупить 42 банных полотенца.\nСумма — 126 000 ₸, счёт приложен.",
        attachment_ids=(new_file.id,),
    )
    revision = await memos_api.begin_revision(editor, memo_id, draft)
    await memos_api.complete_revision(
        editor,
        memo_id,
        draft,
        memos_api.PasswordAnswer(
            challenge_id=revision.challenge_id, password=PASSWORD, client_ip="test"
        ),
    )
    return memo_id


def test_approver_confirms_the_shown_revision(tab: Tab, desk: Live) -> None:  # noqa: F811
    """Утверждающему — просьба, изменения и одна кнопка; в намерении — номер показанной редакции."""
    memo_id = desk.check(lambda: _changed_after_the_manager(desk))
    _open(tab, desk, f"memos/{memo_id}", "[data-revision-approve]")
    tab.eval(CONFIRMED)
    assert "изменили после вашей подписи. Посмотрите и подтвердите" in _text(tab, ".memo-dock-ask")
    assert _text(tab, ".memo-diff-title ins") == "42"
    assert "Счёт.pdf" in _text(tab, ".memo-file-gone del")
    tab.tap("[data-revision-approve]")
    assert _sent_intent(tab) == ("approval/complete", {"kind": "approve_revision", "revision": 2})


def test_paper_carries_the_first_edition_as_an_attachment(
    tab: Tab,
    desk: Live,  # noqa: F811
) -> None:
    """«Печать с приложениями»: записка, новый счёт, первая редакция с подписями и убранный счёт —
    каждый со своей страницы, пустых нет, номер записки — на каждой."""
    memo_id = desk.check(lambda: _changed_after_the_manager(desk))
    tab.init_script(NO_DIALOG)
    _open(tab, desk, f"memos/{memo_id}/print", WITH_FILES)
    assert len(_paper(tab)) == 1
    _press(tab, WITH_FILES)
    assert _printed(tab, 1) == 2
    memo, invoice, edition, removed = (_page(page) for page in _paper(tab))
    assert "Закупка 42 полотенец" in memo and "2. Первая редакция от" in memo
    assert "Приложение 2 к" not in memo
    assert "лист 1 из 1" in invoice and "редакция" not in invoice
    assert "РЕДАКЦИЯ 1" in edition and "Закупка 40 полотенец" in edition
    assert "Приложение 2 к записке" in edition and "заменена редакцией 2" in edition
    assert ", редакция 1 · лист 1 из 1" in removed and "Приложение 1 к записке" in removed
    for place, page in enumerate((memo, invoice, edition, removed), start=1):
        assert f"Стр. {place} из 4" in page and page.count("Служебная записка № ") == 1


def test_manager_names_the_approvers(tab: Tab, live: Live) -> None:
    """Без пароля не уходит; с паролем список сохранён, и «не отмечен никто» пропадает."""
    chosen = live.staff[1]["user_id"]

    async def prepare() -> None:
        await _switch(live, memo_revisions_enabled=True, memo_approver_ids=())

    async def saved() -> tuple[uuid.UUID, ...]:
        clear_tenant_config_cache()  # сохраняет другой процесс — приложение
        async with platform_session_scope() as session:
            return (await load_tenant_config(session, live.tenant_id)).memo_approver_ids

    live.check(prepare)
    _open(tab, live, "memos/templates", f"{APPROVERS} [data-approvers-none]:not([hidden])")
    status = f"{APPROVERS} [data-approvers-status]"
    _click(tab, f'{APPROVERS} [data-approver][value="{chosen}"]')
    _click(tab, f"{APPROVERS} button[type=submit]")
    assert _text(tab, status) == rtexts.APPROVERS_MESSAGES["password"]
    tab.type(f"{APPROVERS} [name=password]", live.staff[0]["password"])
    _click(tab, f"{APPROVERS} button[type=submit]")
    tab.wait(f"document.querySelector('{status}').textContent === 'Сохранено.'")
    assert tab.eval(f"document.querySelector('{APPROVERS} [data-approvers-none]').hidden")
    assert live.check(saved) == (uuid.UUID(chosen),)
