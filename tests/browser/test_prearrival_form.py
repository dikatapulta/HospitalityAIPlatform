"""Карточка «Анкета до заезда» ресепшена (spec 0104 §5, #1555) в настоящем браузере против `live`.

Что видит только браузер: до «Показать данные» на странице пусто; «Скопировать» кладёт в буфер
то, что вносят в Opera; хэш показанного уходит в окно подтверждения и в «Удалить»; ушли со
страницы — «назад» данных не покажет. Ответы окна подтверждения подменены: Redis у `live` нет
(правила сервера — `tests/test_prearrival_desk.py`).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import timedelta

import pytest
from sqlalchemy import select

from hospitality.modules.prearrival import api as prearrival_api
from hospitality.modules.prearrival.form_models import PreRegistration, PreRegistrationState
from hospitality.modules.prearrival.models import ArrivalInvite
from hospitality.platform.config import TenantConfig, load_tenant_config, store_tenant_config
from hospitality.platform.models import TenantMembership
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.staff_portal import prearrival_forms
from tests.browser.chrome import Tab
from tests.browser.live import Live
from tests.test_staff_auth import RECEPTION

pytestmark = pytest.mark.browser

SHOW = "[data-form-show]"
TRANSFER = "[data-form-transfer]"
DISCARD = "[data-form-discard]"
STATUS = "document.querySelector('[data-form-status]')"
VALUES = "[...document.querySelectorAll('[data-value]')].map((cell) => cell.textContent)"
DOCUMENT = {
    "last_name": "O'Brien",
    "first_name": "Aigerim",
    "citizenship": "KZ",
    "birth_date": "1987-03-14",
    "document_kind": "passport",
    "document_number": "N91827364",
}
STUBS = """
  window.__copied = [];
  Object.defineProperty(navigator, "clipboard", {value: {writeText: async (text) => {
    if (window.__noClipboard) throw new Error("denied");
    window.__copied.push(text);
  }}});
  window.confirm = () => true;
  const real = window.fetch;
  window.fetch = async (url, init) => {
    const step = String(url).split("/").pop();
    if (step !== "begin" && step !== "complete") return real(url, init);
    const sent = JSON.parse(sessionStorage.getItem("sent") || "[]");
    sent.push([step, JSON.parse(init.body)]);
    sessionStorage.setItem("sent", JSON.stringify(sent));
    if (step === "begin") return Response.json({challenge_id: "c-1", options: null});
    const changed = {error: {code: "ERR-PREARRIVAL-012"}};
    return sent.length < 3 ? Response.json(changed, {status: 409})
                           : Response.json({status: "transferred"});
  };
"""


@pytest.fixture(autouse=True)
def _hotel_with_form(live: Live) -> Iterator[None]:
    """`live` один на прогон: на тест анкета включена, а сотрудник сида — ресепшен; потом отель
    как до него. Своих сотрудников тест не заводит: их строки в «Сотрудниках» сдвигают карточки
    других путей под нижнюю панель разделов."""

    async def swap(config: TenantConfig | None) -> TenantConfig:
        async with platform_session_scope() as session:
            before = await load_tenant_config(session, live.tenant_id)
            data = before.model_dump(mode="json")
            data["pms_source"] = "opera_report"
            data["prearrival"] = {
                **data["prearrival"],
                "links_enabled": True,
                "messages": "auto",
                "mailbox": "reception@hotel.example",
                "form_enabled": True,
                "document_fields": True,
            }
            after = config or TenantConfig.model_validate(data)
            await store_tenant_config(session, live.tenant_id, after)
            return before

    async def serve(service_keys: list[str]) -> list[str]:
        async with platform_session_scope() as session:
            membership = await session.scalar(
                select(TenantMembership).where(
                    TenantMembership.tenant_id == live.tenant_id,
                    TenantMembership.user_id == uuid.UUID(live.staff[1]["user_id"]),
                )
            )
            assert membership is not None
            previous, membership.service_keys = list(membership.service_keys), service_keys
            return previous

    before = live.check(lambda: swap(None))
    services = live.check(lambda: serve(list(RECEPTION)))
    yield
    live.check(lambda: swap(before))
    live.check(lambda: serve(services))


def _sent_form(live: Live) -> uuid.UUID:
    """Бронь с заездом завтра, гость отправил анкету с данными документа."""

    async def prepare() -> uuid.UUID:
        async with session_scope() as session:
            invite = ArrivalInvite(
                booking_ref=f"77{uuid.uuid4().int % 10**8:08}",
                arrival_date=(utc_now() + timedelta(days=2)).date(),
            )
            session.add(invite)
        token = await prearrival_api.issue_arrival_link(
            invite.id, delivered_via=prearrival_api.LinkDelivery.EMAIL
        )
        await prearrival_api.submit_pre_registration(
            prearrival_api.PreRegistrationSubmit(
                token=token,
                consent_version="v-test",
                answers=prearrival_api.PrearrivalAnswers.model_validate(
                    {"arrival_time": "14_18", "document": DOCUMENT}
                ),
            )
        )
        return invite.id

    return live.check(prepare)


def _state(live: Live, invite_id: uuid.UUID) -> PreRegistrationState:
    async def read() -> PreRegistrationState:
        async with session_scope() as session:
            return (await session.get_one(PreRegistration, invite_id)).state

    return live.check(read)


def _open_card(tab: Tab, live: Live, invite_id: uuid.UUID) -> None:
    clerk = live.staff[1]
    tab.init_script(STUBS)
    tab.forget(live.base)
    door = f"/staff/{live.slug}/login"
    tab.goto(live.base + door)
    tab.type("#login", clerk["login"])
    tab.type("#password", clerk["password"])
    tab.tap('button[type="submit"]')
    tab.wait(f'location.pathname !== "{door}" && document.readyState === "complete"')
    # Приложение видит новую настройку отеля не сразу — кэш конфига другого процесса.
    for _ in range(8):
        tab.goto(f"{live.base}/staff/{live.slug}/checkin/forms/{invite_id}")
        if tab.eval(f"Boolean(document.querySelector('{SHOW}'))"):
            return
        tab.sleep(1)
    raise AssertionError("карточка анкеты не открылась")


def _tap(tab: Tab, selector: str) -> None:
    # Сначала — на середину экрана: у края кнопку накрывает нижняя панель разделов.
    tab.eval(f"document.querySelector('{selector}').scrollIntoView({{block: 'center'}}); 1")
    tab.tap(selector)


def test_clerk_shows_copies_and_transfers(tab: Tab, live: Live) -> None:
    invite_id = _sent_form(live)
    _open_card(tab, live, invite_id)
    assert set(tab.eval(VALUES)) == {""}
    assert tab.eval("document.querySelector('[data-form-document]').hidden")

    _tap(tab, SHOW)
    tab.wait("!document.querySelector('[data-form-document]').hidden")
    last, first, country, birth, kind, number = tab.eval(VALUES)
    assert (last, first, birth, kind) == ("O'Brien", "Aigerim", "14.03.1987", "Паспорт")
    assert country.endswith(" · KZ") and number == "N91827364"
    assert tab.eval(f"document.querySelector('{SHOW}').closest('[hidden]') !== null")

    # В буфер — код страны: в Opera вносят его.
    for name in ("citizenship", "birth_date"):
        _tap(tab, f"[data-field={name}] [data-copy]")
    tab.wait("window.__copied.length === 2")
    assert tab.eval("window.__copied") == ["KZ", "14.03.1987"]
    tab.eval("window.__noClipboard = true")
    _tap(tab, "[data-field=last_name] [data-copy]")
    tab.wait(f"!{STATUS}.hidden && {STATUS}.textContent.startsWith('Не скопировалось')")

    # Анкету сменили — окно говорит об этом; дальше сервер принял — назад к списку.
    _tap(tab, TRANSFER)
    tab.wait("!document.querySelector('[data-confirm-password-box]').hidden")
    tab.type("[data-confirm-password]", "answers-are-stubbed")
    tab.tap("[data-confirm-form] button[type=submit]")
    told = "document.querySelector('[data-confirm-status]').textContent"
    assert tab.wait(told) == prearrival_forms.MESSAGES_FOR_JS["form_changed"]
    tab.type("[data-confirm-password]", "answers-are-stubbed")
    tab.tap("[data-confirm-form] button[type=submit]")
    tab.wait("location.pathname.endsWith('/checkin') && document.readyState === 'complete'")

    sent = json.loads(tab.eval("sessionStorage.getItem('sent')"))
    assert [step for step, _ in sent] == ["begin", "complete", "complete"]
    [intent] = {json.dumps(body["intent"]) for _, body in sent}
    assert json.loads(intent)["kind"] == "transfer"
    assert len(json.loads(intent)["shown_sha256"]) == 64
    # «Назад» браузера: данных на странице нет, пока их не показали снова.
    tab.eval("history.back(); 1")
    tab.wait(f"location.pathname.endsWith('{invite_id}') && document.readyState === 'complete'")
    assert set(tab.wait(f"document.querySelector('{SHOW}') && {VALUES}")) == {""}


def test_mismatch_deletes_the_answers(tab: Tab, live: Live) -> None:
    invite_id = _sent_form(live)
    _open_card(tab, live, invite_id)
    _tap(tab, SHOW)
    tab.wait("!document.querySelector('[data-form-document]').hidden")
    _tap(tab, DISCARD)
    tab.wait("location.pathname.endsWith('/checkin') && document.readyState === 'complete'")
    assert _state(live, invite_id) is PreRegistrationState.DISCARDED
