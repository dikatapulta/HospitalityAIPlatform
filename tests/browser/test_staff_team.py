"""«Сотрудники» против настоящего приложения (`live`): введённое в карточке не пропадает (#1813).

В карточке у каждого поля своя кнопка. Нажали соседнюю — правка остаётся на экране со
строкой, какой кнопкой её сохранить, — и без перезагрузки, и после неё.
"""

from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import select

from hospitality.platform.models import StaffRole, TenantMembership, User
from hospitality.platform.staff_services import HOUSEKEEPING_SERVICE_KEY
from hospitality.shared.db import platform_session_scope
from tests.browser.chrome import Tab
from tests.browser.live import Live
from tests.browser.test_staff_paths import staff_login
from tests.test_staff_auth import create_staff_user

pytestmark = pytest.mark.browser

OLD_NAME, NEW_NAME = "Марат Прежний", "Марат Новый"
# Служба отеля сида, которой у сотрудника ещё нет.
ADDED_SERVICE = "maintenance"


def _member(live: Live, login: str) -> str:
    """Свой сотрудник теста: остальные пути делят отель и чужих имён не ждут."""

    async def create() -> uuid.UUID:
        return await create_staff_user(
            login,
            tenant_id=live.tenant_id,
            role=StaffRole.STAFF,
            display_name=OLD_NAME,
            service_keys=[HOUSEKEEPING_SERVICE_KEY],
        )

    return str(live.check(create))


def _stored(live: Live, user_id: str) -> tuple[str, list[str]]:
    async def read() -> tuple[str, list[str]]:
        async with platform_session_scope() as session:
            row = (
                await session.execute(
                    select(User.display_name, TenantMembership.service_keys)
                    .join(TenantMembership, TenantMembership.user_id == User.id)
                    .where(User.id == uuid.UUID(user_id))
                )
            ).one()
            return row[0], sorted(row[1])

    return live.check(read)


def _visible(tab: Tab, selector: str) -> bool:
    """Элемент внутри экрана телефона: строка вверху длинной карточки не считается показанной."""
    return bool(
        tab.eval(
            f"(() => {{ const r = document.querySelector({json.dumps(selector)})"
            ".getBoundingClientRect();"
            " return r.height > 0 && r.top >= 0 && r.bottom <= innerHeight; })()"
        )
    )


def _value(tab: Tab, selector: str) -> str:
    return str(tab.eval(f"document.querySelector({json.dumps(selector)}).value"))


def _open_card(tab: Tab, live: Live, user_id: str) -> str:
    """Менеджер открыл карточку; страница помечена — перезагрузка метку сотрёт."""
    staff_login(tab, live)
    tab.goto(f"{live.base}/staff/{live.slug}/team")
    tab.tap(f'[data-card-open="member-{user_id}"]')
    tab.wait(f'!document.getElementById("member-{user_id}").hidden')
    tab.eval("window.__same = true")
    return f"#member-{user_id}"


def _retype_name(tab: Tab, name_form: str) -> None:
    tab.eval(f"document.querySelector({json.dumps(name_form + ' [name=display_name]')}).select()")
    tab.type(f"{name_form} [name=display_name]", NEW_NAME)


def test_wrong_button_keeps_the_typed_name(tab: Tab, live: Live) -> None:
    """Вписали имя и нажали нижнюю кнопку: ни запроса, ни перезагрузки, имя на месте."""
    user_id = _member(live, "MARA")
    card = _open_card(tab, live, user_id)
    name_form, access_form = f"{card} [data-name-form]", f"{card} [data-access-form]"
    assert "Сохранить уровень и службы" in tab.eval(
        f"document.querySelector({json.dumps(access_form)}).textContent"
    )
    tab.eval(
        "window.__sent = []; const send = window.fetch;"
        " window.fetch = (url, ...rest) => { __sent.push(String(url)); return send(url, ...rest); }"
    )
    _retype_name(tab, name_form)

    tab.tap(f"{access_form} button[type=submit]")
    tab.wait(f"!document.querySelector({json.dumps(name_form + ' [data-unsaved]')}).hidden")
    tab.sleep(0.5)

    assert tab.eval("window.__same === true"), "страница перезагрузилась"
    assert not [url for url in tab.eval("window.__sent") if "/api/team/" in url]
    assert _value(tab, f"{name_form} [name=display_name]") == NEW_NAME
    assert _visible(tab, f"{name_form} [data-unsaved]"), "строка о несохранённом вне экрана"
    assert _stored(live, user_id) == (OLD_NAME, [HOUSEKEEPING_SERVICE_KEY])

    # Вернули прежнее имя — строка уходит, говорить не о чем.
    tab.eval(f"document.querySelector({json.dumps(name_form + ' [name=display_name]')}).select()")
    tab.type(f"{name_form} [name=display_name]", OLD_NAME)
    assert tab.eval(f"document.querySelector({json.dumps(name_form + ' [data-unsaved]')}).hidden")


def test_typed_name_survives_saving_services(tab: Tab, live: Live) -> None:
    """Поменяли имя и службы: службы сохранились, имя пережило перезагрузку и сохраняется
    следом; пароль перезагрузку не переживает."""
    user_id = _member(live, "MARB")
    card = _open_card(tab, live, user_id)
    name_form, access_form = f"{card} [data-name-form]", f"{card} [data-access-form]"
    _retype_name(tab, name_form)
    tab.type(f"{name_form} [name=password]", live.staff[0]["password"])
    tab.tap(f'{access_form} label.chip:has(input[value="{ADDED_SERVICE}"])')

    tab.tap(f"{access_form} button[type=submit]")
    tab.wait('window.__same !== true && document.readyState === "complete"')
    tab.wait(f"!document.querySelector({json.dumps(name_form + ' [data-unsaved]')}).hidden")

    both = sorted([HOUSEKEEPING_SERVICE_KEY, ADDED_SERVICE])
    assert _stored(live, user_id) == (OLD_NAME, both)
    assert _value(tab, f"{name_form} [name=display_name]") == NEW_NAME
    assert _visible(tab, f"{name_form} [data-unsaved]"), "строка о несохранённом вне экрана"
    assert _visible(tab, f"{name_form} [name=password]"), "поле пароля не открылось"
    assert _value(tab, f"{name_form} [name=password]") == ""
    assert tab.eval("sessionStorage.getItem('team-unsaved')") is None
    # Сохранённое несохранённым не называется.
    assert tab.eval(f"document.querySelector({json.dumps(access_form + ' [data-unsaved]')}).hidden")

    tab.eval("window.__same = true")
    tab.type(f"{name_form} [name=password]", live.staff[0]["password"])
    tab.tap(f"{name_form} button[type=submit]")
    tab.wait('window.__same !== true && document.readyState === "complete"')
    tab.wait(f'!document.getElementById("member-{user_id}").hidden')
    assert _stored(live, user_id) == (NEW_NAME, both)
    assert tab.eval(f"document.querySelector({json.dumps(name_form + ' [data-unsaved]')}).hidden")


LONG_NAME = "Айгерим-Жанар Сапарбекова-Нурмухамедова"
LONG_TITLE = "Старший администратор службы приёма и размещения гостей"
LONG_LOGIN = "AIGERIMSAPAR"  # 12 знаков — наибольший логин (spec 0037 §2)


def test_login_fits_the_phone_and_copies(tab: Tab, live: Live) -> None:
    """Логин в строке и в карточке (#1816): длинные имя, должность и логин не раздвигают
    телефон вбок; «Скопировать» кладёт логин в буфер и говорит «Скопировано»."""

    async def create() -> uuid.UUID:
        user_id = await create_staff_user(
            LONG_LOGIN, tenant_id=live.tenant_id, role=StaffRole.STAFF, display_name=LONG_NAME
        )
        async with platform_session_scope() as session:
            membership = await session.scalar(
                select(TenantMembership).where(TenantMembership.user_id == user_id)
            )
            assert membership is not None
            membership.job_title = LONG_TITLE
        return user_id

    user_id = str(live.check(create))
    staff_login(tab, live)
    tab.goto(f"{live.base}/staff/{live.slug}/team")

    own = live.staff[0]["login"]
    assert f"Логин: {own}" in tab.eval("document.querySelector('.app-sheet-head').textContent")
    row = f'[data-team-row]:has([data-card-open="member-{user_id}"])'
    assert f"логин {LONG_LOGIN}" in tab.eval(
        f"document.querySelector({json.dumps(row)}).textContent"
    )
    assert tab.eval("document.documentElement.scrollWidth") <= Tab.WIDTH

    tab.tap(f'[data-card-open="member-{user_id}"]')
    tab.wait(f'!document.getElementById("member-{user_id}").hidden')
    assert tab.eval("document.documentElement.scrollWidth") <= Tab.WIDTH
    tab.eval("navigator.clipboard.writeText = async (text) => { window.__copied = text; }")
    copy = f'#member-{user_id} [data-login-copy="{LONG_LOGIN}"]'
    tab.tap(copy)
    tab.wait(f"document.querySelector({json.dumps(copy)}).textContent === 'Скопировано'")
    assert tab.eval("window.__copied") == LONG_LOGIN
    tab.wait(f"document.querySelector({json.dumps(copy)}).textContent === 'Скопировать'", 4.0)
