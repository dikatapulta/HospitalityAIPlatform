"""Пункт «Уведомления» в меню профиля и отметка в «Сотрудниках» (#1362).

Пункт открывает блок `#push` каркаса в состоянии этого телефона — и там, где
страница молчит: подписан, подсказка iPhone скрыта, компьютер. Подстрока в тексте
скрипта этого не стережёт, поэтому `static/push.js` исполняется: настоящий node
(он же разбирает JS в `make check`) и страница-заглушка, чьи состояния взяты из
самого `layout.html` — второго списка состояний нет. Нет node — тест красный.
Отметку «уведомления на телефоне: есть / нет» видит только менеджер, и считает
она подписки своего отеля (RLS).
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient

from hospitality.platform.models import StaffRole, Tenant
from hospitality.platform.staff_push import TEST_DELAY_SECONDS, StaffPushSubscription
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.ports.web_push import set_web_push, web_push_or_none
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel, submit_login
from tests.test_staff_auth import create_staff_user, unique_login

STATIC = Path(__file__).resolve().parents[1]
SCRIPT = STATIC / "static" / "push.js"
LAYOUT = (STATIC / "templates" / "layout.html").read_text(encoding="utf-8")
STATES = ",".join(re.findall(r'data-push-state="([a-z-]+)"', LAYOUT))
RESULTS = ",".join(re.findall(r'data-push-test-result="([a-z-]+)"', LAYOUT))
HOME = f"/staff/{HOTEL_SLUG}"
TEAM_PAGE = f"{HOME}/team"
FCM = "https://fcm.googleapis.com/fcm/send/"

# Страница-заглушка: блок #push с состояниями из layout.html, пункт меню и
# колокольчик; телефон, разрешение и подписка — по сценарию.
_HARNESS = """
const fs = require("node:fs");
const vm = require("node:vm");
const [script, scenario, stateList, resultList, stepList] = process.argv.slice(1);

const ANDROID = "Mozilla/5.0 (Linux; Android 14; Pixel 8) Mobile Safari/537.36";
const IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) Safari/604.1";
const setup = {
  desktop: { ua: "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5)", permission: "default" },
  off: { ua: ANDROID, permission: "default" },
  on: { ua: ANDROID, permission: "granted", subscribed: true },
  // Сверка при открытии страницы ждёт ответа сервера, пока не наступит шаг "answer".
  "on-slow": { ua: ANDROID, permission: "granted", subscribed: true, slow: true },
  // «Проверить» (#1744): ответ на проверку — на шаге "answer": дошло, обрыв сети, отказ сервера.
  "on-check-slow": { ua: ANDROID, permission: "granted", subscribed: true, check: "delivered" },
  "on-check-drop": { ua: ANDROID, permission: "granted", subscribed: true, check: "drop" },
  "on-check-refused": { ua: ANDROID, permission: "granted", subscribed: true, check: "refused" },
  denied: { ua: ANDROID, permission: "denied" },
  "ios-dismissed": { ua: IPHONE, permission: "default", dismissed: true },
  "no-push": { ua: ANDROID, permission: "default", noPush: true },
}[scenario];

function element(dataset, buttons) {
  const listeners = {};
  return {
    dataset, hidden: true, focused: false,
    addEventListener(type, run) { (listeners[type] = listeners[type] || []).push(run); },
    click() { (listeners.click || []).forEach((run) => run({ preventDefault() {} })); },
    querySelector(selector) {
      if (selector === "button") return Object.values(buttons)[0] || null;
      return buttons[selector] || null;
    },
    scrollIntoView() {},
    focus() { this.focused = true; },
    setAttribute(name, value) { this[name] = value; },
  };
}

const BUTTONS = {
  offer: "[data-push-on]", ready: "[data-push-test]",
  "ios-hint": "[data-push-ios-ok]", desktop: "[data-push-close]",
};
const states = stateList.split(",").map((name) => {
  const buttons = BUTTONS[name] ? { [BUTTONS[name]]: element({}, {}) } : {};
  return element({ pushState: name }, buttons);
});
const byName = Object.fromEntries(states.map((state) => [state.dataset.pushState, state]));
const results = resultList.split(",").map((name) => element({ pushTestResult: name }, {}));
const root = {
  dataset: { key: "AQID", subscribeUrl: "/subscribe", deleteUrl: "/delete", testUrl: "/test" },
  querySelectorAll(selector) {
    if (selector === "[data-push-state]") return states;
    return selector === "[data-push-test-result]" ? results : [];
  },
};
const item = element({}, {});
const bell = element({}, {});

function subscription(endpoint) {
  return {
    endpoint, options: {}, unsubscribe: async () => true,
    toJSON: () => ({ endpoint, keys: { p256dh: "p", auth: "a" } }),
  };
}
let current = setup.subscribed ? subscription("FCM-phone") : null;
const registration = {
  pushManager: {
    getSubscription: async () => current,
    subscribe: async () => (current = subscription("FCM-new")),
  },
};
const posts = [];
let answer = () => {};
const answered = setup.slow || setup.check
  ? new Promise((done) => (answer = done)) : Promise.resolve();
const page = {
  document: {
    getElementById: (id) => (id === "push" ? root : null),
    querySelector: (selector) => (selector === "[data-push-bell]" ? bell : null),
    querySelectorAll: (selector) => (selector === "[data-push-open]" ? [item] : []),
  },
  navigator: {
    userAgent: setup.ua,
    serviceWorker: {
      register: async () => registration, ready: Promise.resolve(registration),
      getRegistration: async () => registration,
    },
  },
  Notification: { permission: setup.permission, requestPermission: async () => "granted" },
  fetch: async (url, init) => {
    posts.push([url, JSON.parse(init.body)]);
    if (url === "/test" || !setup.check) await answered;
    if (url === "/test" && setup.check === "drop") throw new TypeError("Load failed");
    if (url === "/test" && setup.check === "refused") {
      return { status: 429, ok: false, json: async () => ({}) };
    }
    return { status: 200, ok: true, json: async () => ({ outcome: "delivered" }) };
  },
  setTimeout,
  localStorage: { getItem: () => (setup.dismissed ? "1" : null), setItem() {} },
  atob: (value) => Buffer.from(value, "base64").toString("binary"),
  matchMedia: () => ({ matches: false }),
};
if (!setup.noPush) page.PushManager = function PushManager() {};
page.window = page;

const settle = () => new Promise((done) => setTimeout(done, 20));
const visible = (list, key) => list.filter((node) => !node.hidden).map((node) => node.dataset[key]);
const steps = {
  menu: () => item.click(),
  enable: () => byName.offer.querySelector("[data-push-on]").click(),
  test: () => byName.ready.querySelector("[data-push-test]").click(),
  close: () => byName.desktop.querySelector("[data-push-close]").click(),
  answer: () => answer(),
};

const check = byName.ready.querySelector("[data-push-test]");
const moment = () => ({ results: visible(results, "pushTestResult"), disabled: !!check.disabled });

(async () => {
  vm.runInNewContext(fs.readFileSync(script, "utf8"), page);
  await settle();
  const shown = [visible(states, "pushState")];
  const trail = [moment()];
  for (const name of stepList.split(",").filter(Boolean)) {
    steps[name]();
    await settle();
    shown.push(visible(states, "pushState"));
    trail.push(moment());
  }
  const focused = states.filter((state) => state.querySelector("button")?.focused);
  console.log(JSON.stringify({
    shown, posts, trail, bell: !bell.hidden, results: visible(results, "pushTestResult"),
    focused: focused.map((state) => state.dataset.pushState),
  }));
})();
"""


def play(scenario: str, *steps: str) -> dict[str, Any]:
    done = subprocess.run(  # noqa: S603 — своя заглушка и свой скрипт
        ["node", "-e", _HARNESS, str(SCRIPT), scenario, STATES, RESULTS, ",".join(steps)],  # noqa: S607 — node из PATH, как js_check
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    result: dict[str, Any] = json.loads(done.stdout)
    return result


def test_layout_carries_every_state_of_the_block() -> None:
    """Состояния блока — один экземпляр в `layout.html`; пункт меню — в меню профиля
    и в «Ещё»."""
    assert STATES.split(",") == [
        "offer",
        "ready",
        "ios-hint",
        "denied",
        "unsupported",
        "old-ios",
        "failed",
        "desktop",
    ]
    assert RESULTS.split(",") == ["waiting", "sent", "not-sent", "unknown"]
    # Подсказка называет паузу сервера тем же числом (#1744).
    assert f"придёт через {TEST_DELAY_SECONDS} секунды." in LAYOUT


def test_computer_menu_says_push_is_enabled_from_the_phone() -> None:
    """Компьютер: страница молчит, пункт меню — «включаются с телефона», «Понятно» прячет."""
    result = play("desktop", "menu", "close")
    assert result["shown"] == [[], ["desktop"], []]
    assert result["posts"] == []


@pytest.mark.parametrize(
    ("scenario", "page", "menu"),
    [
        ("off", ["offer"], ["offer"]),
        ("denied", ["denied"], ["denied"]),
        ("no-push", ["unsupported"], ["unsupported"]),
        # Подсказку iPhone скрыли «Понятно» — страница молчит, пункт меню показывает её снова.
        ("ios-dismissed", [], ["ios-hint"]),
    ],
)
def test_menu_shows_the_state_of_this_phone(
    scenario: str, page: list[str], menu: list[str]
) -> None:
    result = play(scenario, "menu")
    assert result["shown"] == [page, menu]
    assert result["focused"] == ([menu[0]] if menu[0] in ("offer", "ios-hint") else [])


def test_subscribed_phone_menu_shows_on_and_check_calls_send_test() -> None:
    """Подписан: страница молчит (колокольчик), пункт меню — «включены»,
    «Проверить» зовёт `send_test` с адресом этого телефона."""
    result = play("on", "menu", "test")
    assert result["shown"] == [[], ["ready"], ["ready"]]
    assert result["bell"] is True
    assert result["posts"][0] == [
        "/subscribe",
        {"endpoint": "FCM-phone", "keys": {"p256dh": "p", "auth": "a"}},
    ]
    assert result["posts"][1] == ["/test", {"endpoint": "FCM-phone"}]
    assert result["results"] == ["sent"]


@pytest.mark.parametrize(
    ("scenario", "result"),
    [
        ("on-check-slow", "sent"),
        # Обрыв — чаще всего погашенный экран: исход неизвестен, не «не дошло».
        ("on-check-drop", "unknown"),
        ("on-check-refused", "not-sent"),
    ],
)
def test_check_hints_at_once_and_says_not_sent_only_from_the_server(
    scenario: str, result: str
) -> None:
    """#1744: «Заблокируйте экран…» — сразу по нажатию, до ответа, и кнопка
    не нажимается; «не дошло» — только ответом сервера."""
    played = play(scenario, "menu", "test", "answer")
    assert played["posts"][1] == ["/test", {"endpoint": "FCM-phone"}]
    assert played["trail"][2] == {"results": ["waiting"], "disabled": True}
    assert played["trail"][3] == {"results": [result], "disabled": False}


def test_menu_waits_for_the_subscription_check_of_a_subscribed_phone() -> None:
    """#1364: пункт открыли, пока сверка подписки ещё идёт (медленная сеть), — блок
    ждёт её и показывает «включены», а не «выключены» с кнопкой «Включить»."""
    result = play("on-slow", "menu", "answer")
    assert result["shown"] == [[], [], ["ready"]]
    assert result["bell"] is True


def test_enabling_from_menu_turns_it_into_on() -> None:
    """«Включить» в блоке: подписка записана — и страница, и меню говорят «включены»."""
    result = play("off", "menu", "enable", "menu")
    assert result["shown"] == [["offer"], ["offer"], ["ready"], ["ready"]]
    assert result["posts"][0][0] == "/subscribe"
    assert result["bell"] is True


async def test_menu_item_is_in_profile_menu_and_more_sheet(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await submit_login(client, portal_hotel.login)
    page = (await client.get(HOME)).text
    # Пункт — между темой и «Выйти» и там, и там.
    logout = 'action="/staff/logout"'
    profile_menu = page.split('id="app-profile-menu"', 1)[1].split(logout, 1)[0]
    sheet = page.split('id="app-more"', 1)[1].split(logout, 1)[0]
    for place in (profile_menu, sheet):
        assert "data-push-open data-menu-close" in place
        assert "<span>Уведомления</span>" in place
    assert "Тема, уведомления и выход" in page
    assert "Уведомления на этом телефоне выключены." in page
    assert "о новых заявках и записках" in page


async def test_no_menu_item_without_push_on_the_contour(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    previous = web_push_or_none()
    set_web_push(None)
    try:
        await submit_login(client, portal_hotel.login)
        page = (await client.get(HOME)).text
        team = (await client.get(TEAM_PAGE)).text
    finally:
        set_web_push(previous)
    assert "data-push-open" not in page
    assert "Тема и выход" in page
    assert "уведомления на телефоне" not in team


async def _subscribe_directly(tenant_id: Any, user_id: Any, endpoint: str) -> None:
    with tenant_context(tenant_id):
        async with session_scope() as session:
            session.add(
                StaffPushSubscription(
                    user_id=user_id, endpoint=endpoint, p256dh="p" * 87, auth="a" * 22
                )
            )


def _status_line(page: str, name: str) -> str:
    # Отметка — в карточке сотрудника (#1395), а не в строке списка.
    card = page.split(f'-title">{name}</h2>', 1)[1]
    match = re.search(r'<span class="team-status">.*?</span>', card, re.S)
    assert match is not None
    return match.group(0)


async def test_team_marks_phone_push_by_own_hotel_subscriptions(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Подписка того же сотрудника в другом отеле отметку «есть» не даёт: RLS."""
    async with platform_session_scope() as session:
        alien = Tenant(slug="hotel-alien-push", name="Alien Hotel")
        session.add(alien)
        await session.flush()
        alien_id = alien.id
    with_phone = await create_staff_user(
        unique_login(),
        tenant_id=portal_hotel.tenant_id,
        role=StaffRole.STAFF,
        display_name="Айгуль С Телефоном",
    )
    elsewhere = await create_staff_user(
        unique_login(),
        tenant_id=portal_hotel.tenant_id,
        role=StaffRole.STAFF,
        display_name="Ержан Без Телефона",
    )
    await _subscribe_directly(portal_hotel.tenant_id, with_phone, FCM + "here")
    await _subscribe_directly(alien_id, elsewhere, FCM + "there")
    await submit_login(client, portal_hotel.login)

    page = (await client.get(TEAM_PAGE)).text

    assert "уведомления на телефоне: есть" in _status_line(page, "Айгуль С Телефоном")
    assert "уведомления на телефоне: нет" in _status_line(page, "Ержан Без Телефона")


async def test_only_manager_sees_the_push_mark(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    staff_login = unique_login()
    user_id = await create_staff_user(
        staff_login,
        tenant_id=portal_hotel.tenant_id,
        role=StaffRole.SENIOR,
        service_keys=("housekeeping",),
    )
    await _subscribe_directly(portal_hotel.tenant_id, user_id, FCM + "senior")
    await submit_login(client, staff_login)

    response = await client.get(TEAM_PAGE)
    home = (await client.get(HOME)).text

    assert response.status_code == 403
    assert "уведомления на телефоне" not in response.text + home
