"""«Подписать здесь паролем» (spec 0103 §6, #1565) в настоящем браузере против `live`.

Что видит только браузер: знаки чужого пароля скрыты, а поле — не `type="password"`, по
которому браузер предлагает сохранить; замечание — только у принимающего; пароль уходит
один раз и в поле не остаётся; подписано — страница перечитывается. Ответы сервера
подменены: Redis у `live` нет, и подтверждение там не открывается (правила сервера —
`staff_portal/tests/test_handover_colleague.py`).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from hospitality.modules.shift_handover import api as handover_api
from hospitality.platform.config import load_tenant_config, mutate_tenant_config
from hospitality.platform.models import MembershipStatus, StaffRole, TenantMembership, User
from hospitality.platform.shift_handover_config import ShiftHandoverConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import platform_session_scope, utc_now
from tests.browser.chrome import Tab
from tests.browser.live import Live
from tests.browser.test_staff_paths import staff_login
from tests.test_staff_auth import RECEPTION, create_staff_user, unique_login

pytestmark = pytest.mark.browser

BUTTON = '[data-action="sign-here"]'
SECRET = "#colleague-password"
SUBMIT = "[data-colleague-form] button[type=submit]"
REMARK = "[data-colleague-remark-box]"
STATUS = "[data-colleague-status]"
PEOPLE = ("Алия Сдающая", "Берик Принимающий")
# Ответ — по адресу: первый `complete` — «пароль не подошёл», дальше — подписано.
ANSWERS = """
  window.__sent = JSON.parse(sessionStorage.getItem("sent") || "[]");
  const refused = {error: {code: "ERR-AUTH-017", details: [{reason: "password"}]}};
  const real = window.fetch;
  window.fetch = async (url, init) => {
    if (!/\\/(begin|complete)$/.test(String(url))) return real(url, init);
    const step = String(url).split("/").pop();
    window.__sent.push([step, JSON.parse(init.body), document.querySelector("#SECRET").value]);
    sessionStorage.setItem("sent", JSON.stringify(window.__sent));
    if (step === "begin") return Response.json({challenge_id: "c-1", options: null});
    const tries = window.__sent.filter((one) => one[0] === "complete").length;
    return tries === 1 ? Response.json(refused, {status: 403}) : Response.json({status: "closed"});
  };
""".replace("#SECRET", SECRET)


@pytest.fixture(autouse=True)
def _restore_hotel(live: Live) -> Iterator[None]:
    """`live` один на прогон, и после теста отель — как до него. Сотрудники теста отключены:
    их строки в «Сотрудниках» сдвигали карточки других путей под нижнюю панель разделов,
    и касание по ним не проходило. Настройка передачи смены — прежняя."""

    async def read() -> ShiftHandoverConfig:
        async with platform_session_scope() as session:
            return (await load_tenant_config(session, live.tenant_id)).shift_handover

    before = live.check(read)
    yield

    async def restore() -> None:
        async with platform_session_scope() as session:
            await mutate_tenant_config(
                session,
                live.tenant_id,
                lambda config: config.model_copy(update={"shift_handover": before}),
            )
            await session.execute(
                update(TenantMembership)
                .where(
                    TenantMembership.tenant_id == live.tenant_id,
                    TenantMembership.user_id.in_(
                        select(User.id).where(User.display_name.in_(PEOPLE))
                    ),
                )
                .values(status=MembershipStatus.REVOKED)
            )

    live.check(restore)


def _frozen_shift(live: Live, days_ago: int) -> tuple[str, uuid.UUID, uuid.UUID]:
    """Зафиксированная прошлая смена (у каждого теста своя): менеджера в составе нет."""
    manager = uuid.UUID(live.staff[0]["user_id"])
    shift_date = (utc_now() - timedelta(days=days_ago)).date()

    async def prepare() -> tuple[uuid.UUID, uuid.UUID]:
        rules = ShiftHandoverConfig(
            enabled=True,
            banks=("Банк Альфа",),
            signatures_enabled=True,
            colleague_confirm_enabled=True,
        )
        async with platform_session_scope() as session:
            await mutate_tenant_config(
                session,
                live.tenant_id,
                lambda config: config.model_copy(update={"shift_handover": rules}),
            )
        people = [
            await create_staff_user(
                unique_login(),
                tenant_id=live.tenant_id,
                role=StaffRole.STAFF,
                display_name=name,
                service_keys=RECEPTION,
            )
            for name in PEOPLE
        ]
        staff = StaffContext(
            tenant_id=live.tenant_id,
            role_key=StaffRole.MANAGER,
            service_keys=frozenset(),
            session_id=uuid.uuid4(),
            user_id=manager,
            display_name="Менеджер",
            is_platform_admin=False,
            tenant_slug=live.slug,
            tenant_name=live.slug,
        )
        handover = await handover_api.open_handover(staff, shift_date, "day")
        for name, user_id in zip(("out.1", "in.1"), people, strict=True):
            change = handover_api.FieldChange(name=name, value=str(user_id))
            await handover_api.save_field(staff, handover.id, change)
        await handover_api.freeze(staff, handover.id)
        return people[0], people[1]

    giver, taker = live.check(prepare)
    page = f"{live.base}/staff/{live.slug}/handover?date={shift_date.isoformat()}&shift=day"
    return page, giver, taker


def _open_page(tab: Tab, page: str) -> None:
    """Приложение видит новую настройку отеля не сразу — кэш конфига другого процесса."""
    for _ in range(8):
        tab.goto(page)
        if tab.eval(f"Boolean(document.querySelector('{BUTTON}'))"):
            return
        tab.sleep(1)


def _open_window(tab: Tab) -> None:
    # Сначала — на середину экрана: у края кнопку накрывает нижняя панель разделов.
    tab.eval(f"document.querySelector('{BUTTON}').scrollIntoView({{block: 'center'}}); 1")
    tab.tap(BUTTON)
    tab.wait("document.querySelector('[data-colleague-confirm]').open")


def _pick(tab: Tab, user_id: uuid.UUID) -> None:
    tab.eval(
        f"""(() => {{ const box = document.querySelector("[data-colleague-signer]");
        box.value = "{user_id}"; box.dispatchEvent(new Event("change", {{bubbles: true}})); }})()"""
    )


def test_colleague_signs_on_the_desk_screen(tab: Tab, live: Live) -> None:
    page, giver, taker = _frozen_shift(live, 2)
    tab.init_script(ANSWERS)
    staff_login(tab, live)
    _open_page(tab, page)
    assert not tab.eval("document.querySelector('[data-colleague-confirm]').open")
    tab.eval("sessionStorage.clear(); window.__sent.length = 0; window.__page = 1")
    _open_window(tab)

    masked = tab.eval(
        f"""(() => {{ const field = document.querySelector("{SECRET}");
        return [field.type, getComputedStyle(field).webkitTextSecurity]; }})()"""
    )
    assert masked == ["text", "disc"]
    # Не выбран подписант — ничего не уходит.
    tab.type(SECRET, "typed-too-early")
    tab.tap(SUBMIT)
    assert tab.wait(f"document.querySelector('{STATUS}').textContent") == (
        "Выберите, кто подтверждает."
    )
    # Замечание — только у принимающего; сменили человека — вписанный пароль стёрт.
    _pick(tab, giver)
    assert tab.eval(f"document.querySelector('{SECRET}').value") == ""
    assert tab.eval(f"document.querySelector('{REMARK}').hidden")
    _pick(tab, taker)
    assert not tab.eval(f"document.querySelector('{REMARK}').hidden")
    assert tab.eval("window.__sent.length") == 0

    tab.type("[data-colleague-remark]", " Сейф пересчитан ")
    tab.type(SECRET, "not-this-one")
    tab.tap(SUBMIT)
    tab.wait(f"document.querySelector('{STATUS}').textContent === 'Пароль не подошёл.'")
    assert tab.eval("document.querySelector('[data-colleague-confirm]').open")
    tab.type(SECRET, "right-password")
    tab.tap(SUBMIT)
    tab.wait("window.__page !== 1 && document.readyState === 'complete'")  # перечитана

    sent = json.loads(tab.eval("sessionStorage.getItem('sent')"))
    intent = {
        "kind": "sign_here",
        "signer": str(taker),
        "revision": 1,
        "remark": "Сейф пересчитан",
    }
    assert [(step, body) for step, body, _ in sent] == [
        ("begin", {"intent": intent}),
        ("complete", {"intent": intent, "challenge_id": "c-1", "password": "not-this-one"}),
        ("begin", {"intent": intent}),
        ("complete", {"intent": intent, "challenge_id": "c-1", "password": "right-password"}),
    ]
    assert {left for _, _, left in sent} == {""}, "пароль остался в поле, пока шёл запрос"


def test_unmasked_field_falls_back_to_password_type(tab: Tab, live: Live) -> None:
    """Браузер стиля не знает или стили не загрузились — знаков на экране всё равно нет."""
    page, _, _ = _frozen_shift(live, 3)
    staff_login(tab, live)
    _open_page(tab, page)
    tab.eval(f"document.querySelector('{SECRET}').classList.remove('colleague-secret'); 1")
    _open_window(tab)
    assert tab.eval(f"document.querySelector('{SECRET}').type") == "password"
