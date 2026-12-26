"""«Загрузить оплаты» и «Сверка» (spec 0093 §7, §8) против `live`: файл уходит из формы, итог
переживает перезагрузку, отметка «Запомнить» называет то, что запомнится, отказ виден у своей
карточки.

Это делает только скрипт страницы (`static/budgets.js`): тест сервера его не видит. Права и
числа — `test_budgets_reconcile.py` кабинета и тесты модуля.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hospitality.modules.budgets import api as budgets_api
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import utc_now
from tests.browser.chrome import Tab
from tests.browser.live import Live
from tests.browser.test_budget_purchase import _budget_hotel, _tap
from tests.test_staff_auth import PASSWORD

pytestmark = pytest.mark.browser

HEADER = "Номер документа;Дата;Сумма;Контрагент;Назначение платежа;Подразделение;Статья"
UPLOAD = "[data-budget-upload]"
CARD = ".budgets-expense"


def _open(tab: Tab, live: Live, person: StaffContext, ready: str) -> str:
    """Войти и дождаться раздела: кэш конфига другого процесса видит флаг не сразу."""
    home = f"{live.base}/staff/{live.slug}"
    tab.forget(live.base)
    tab.goto(f"{home}/login")
    tab.type("#login", person.login or "")
    tab.type("#password", PASSWORD)
    tab.tap('button[type="submit"]')
    tab.wait(f'location.pathname !== "/staff/{live.slug}/login"')
    for _ in range(8):
        tab.goto(f"{home}/budgets")
        if tab.eval(f"Boolean(document.querySelector('{ready}'))"):
            break
        tab.sleep(1)
    return f"{home}/budgets"


def _load(tab: Tab, folder: Path, *lines: str) -> None:
    file = folder / "oplaty.csv"
    file.write_text("\n".join([HEADER, *lines]), encoding="utf-8")
    if tab.eval(f"document.querySelector('{UPLOAD}').closest('[data-panel]').hidden"):
        _tap(tab, "[data-toggle=expenses]")
    tab.upload("#expenses-file", str(file))
    _tap(tab, f"{UPLOAD} [type=submit]")


def _choose(tab: Tab, name: str, words: str) -> None:
    tab.eval(
        f"{{ const s = document.querySelector('{CARD} [name={name}]');"
        f"s.value = [...s.options].find((o) => o.text === '{words}').value;"
        "s.dispatchEvent(new Event('change', {bubbles: true})); 1 }"
    )


def test_controller_loads_a_file_and_resolves_a_payment(
    tab: Tab, live: Live, tmp_path: Path
) -> None:
    _, _, controller = _budget_hotel(live, "Прачечная")
    live.check(
        lambda: budgets_api.create_article(controller, budgets_api.NameInput(name="Канцтовары"))
    )
    budgets = _open(tab, live, controller, UPLOAD)
    day = utc_now().strftime("%d.%m.%Y")

    _tap(tab, "[data-toggle=expenses]")
    _tap(tab, f"{UPLOAD} [type=submit]")
    status = f"document.querySelector('{UPLOAD} [data-form-status]').textContent"
    tab.wait(f"{status} === 'Выберите файл.'")
    _load(tab, tmp_path, "00016;вчера;90;ИП Ахметов;Бумага;;")
    tab.wait(f"{status}.includes('не подходят (строка 2)')")
    _load(
        tab,
        tmp_path,
        f"00016;{day};90;ИП Ахметов;Бумага А4;Прачечная (учёт);Офис",
        f"00017;{day};12 500,50;Налоговая служба;Налог за месяц;;",
    )
    tab.wait("!document.querySelector('[data-import-note]')?.hidden")
    note = tab.eval("document.querySelector('[data-import-text]').textContent")
    assert note == ("Оплаты загружены: новых — 2, из них нашли свою закупку — 0, ждут сверки — 2.")
    # Итог показан один раз: перезагрузка его убирает.
    tab.goto(budgets)
    assert tab.eval("document.querySelector('[data-import-note]').hidden")

    tab.goto(f"{budgets}/reconcile")
    _tap(tab, f"{CARD} [data-toggle]")
    remember = f"{CARD} [data-remember]"
    tab.wait(f"document.querySelector('{remember}').hidden")
    _choose(tab, "article_id", "Канцтовары")
    words = f"document.querySelector('{remember} [data-remember-text]').textContent"
    tab.wait(f"{words} === 'Запомнить: «Офис» в учёте — это статья «Канцтовары»'")
    _choose(tab, "department_id", "Прачечная")
    tab.wait(
        f"{words} === 'Запомнить: «Прачечная (учёт)» в учёте — это «Прачечная»; "
        "«Офис» в учёте — это статья «Канцтовары»'"
    )
    _tap(tab, f"{remember} input")
    _tap(tab, f"{CARD} form [type=submit]")
    tab.wait("document.body.textContent.includes('Оплаты без записки — 1')")

    names = live.check(lambda: budgets_api.list_name_maps(controller))
    assert {row.source_name for row in names.maps} == {"Прачечная (учёт)", "Офис"}

    # Телефон: таблицы листаются в своих обёртках, страница вбок не едет.
    assert tab.eval("document.documentElement.scrollWidth <= document.documentElement.clientWidth")

    # Коллега уже решил эту оплату: отказ — у своей карточки, а не внизу страницы.
    [row] = live.check(lambda: budgets_api.list_reconciliation(controller)).unassigned
    live.check(lambda: budgets_api.dismiss_expense(controller, row.id))
    _tap(tab, f'{CARD} [data-path$="/dismiss"]')
    tab.wait(
        f"document.querySelector('{CARD} [data-post-status]').textContent"
        ".includes('обновите страницу')"
    )
