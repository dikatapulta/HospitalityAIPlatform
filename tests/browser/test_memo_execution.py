"""Денежная записка с порядком (spec 0117 §3–§5, #1883) против `live`: «Порядки подписи», «Как
платить» и отметка «Исполнено».

Строки шагов из образца, «Выше», ключи после сохранения, показ порядка по способу и намерение
окна подтверждения делает только скрипт страницы — тест сервера их не видит. Подтверждению нужен
Redis, а у `live` его нет: записку до кассы доводят функции модуля, ответы окна подменены.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator

import pytest

from hospitality.integrations.file_storage import LocalDiskFileStorageAdapter
from hospitality.modules.memos import api as memos_api
from hospitality.platform.config import TenantConfig, load_tenant_config, mutate_tenant_config
from hospitality.platform.config_cache import (
    TENANT_CONFIG_CACHE_TTL_SECONDS,
    clear_tenant_config_cache,
)
from hospitality.platform.memo_routes_config import (
    ExecutionChains,
    ExecutionDocument,
    ExecutionStep,
    MemoRoute,
    MemoRouteKind,
    MemoRouteStep,
    PaymentMethod,
)
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_memo_stages import set_member_memo_stage
from hospitality.shared.db import platform_session_scope
from hospitality.shared.ports.file_storage import FileStoragePort, set_file_storage
from hospitality.staff_portal import memos_texts as texts
from tests.browser.chrome import Tab
from tests.browser.live import Live
from tests.browser.test_staff_paths import staff_login
from tests.conftest import FakeRateLimitRedis
from tests.test_file_pages import make_pdf
from tests.test_staff_auth import PASSWORD, create_staff_user, unique_login

pytestmark = pytest.mark.browser

# Вид назван: карточки выплат и банкетов стоят на той же странице, а отель у прогона общий.
SETTINGS = '[data-route-settings][data-kind="payment"]'
STATUS = f"{SETTINGS} [data-route-status]"
PAYMENT = "[data-memo-payment]"
DOCK = '.memo-dock [data-execution-form][data-kind="done"]'
# Окно подтверждения паролем: что ушло на сервер, переживает перезагрузку карточки.
CONFIRMED = """
const real = window.fetch;
const answer = (body) => Promise.resolve(new Response(JSON.stringify(body),
    {status: 200, headers: {"Content-Type": "application/json"}}));
window.fetch = (url, options) => {
    if (/\\/execution\\/begin$/.test(url)) return answer({challenge_id: "c", options: null});
    if (/\\/execution\\/complete$/.test(url)) {
        sessionStorage.setItem("sent", options.body);
        return answer({status: "done", state: "open"});
    }
    return real(url, options);
};
window.__stubbed = true;
1
"""


# Отказ в начале подтверждения: конверт сервера — из параметра.
REFUSED = """
window.fetch = () => Promise.resolve(new Response(JSON.stringify({error: %s}),
    {status: 409, headers: {"Content-Type": "application/json"}}));
window.NecturnMemoConfirm.run("x/execution", {kind: "done"});
1
"""


@pytest.fixture
def desk(
    live: Live, fake_file_storage: FileStoragePort, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Live]:
    """`live`, в чьё хранилище файлы кладёт и процесс теста; подтверждению — поддельный Redis."""
    redis = FakeRateLimitRedis()
    monkeypatch.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: redis)
    set_file_storage(LocalDiskFileStorageAdapter(live.files))
    yield live
    set_file_storage(fake_file_storage)


async def _staff(live: Live, name: str) -> StaffContext:
    login = unique_login()
    user_id = await create_staff_user(
        login, tenant_id=live.tenant_id, role=StaffRole.STAFF, display_name=name
    )
    return StaffContext(
        tenant_id=live.tenant_id,
        role_key=StaffRole.STAFF,
        session_id=uuid.uuid4(),
        user_id=user_id,
        display_name=name,
        is_platform_admin=False,
        tenant_slug=live.slug,
        tenant_name=live.slug,
        login=login,
    )


async def _switch(live: Live, **fields: object) -> None:
    fields = {
        "memos_enabled": True,
        "memo_attachments_enabled": True,
        "memo_routes_enabled": True,
        **fields,
    }
    async with platform_session_scope() as session:
        await mutate_tenant_config(
            session, live.tenant_id, lambda config: config.model_copy(update=fields)
        )


def _chains(cashier: uuid.UUID) -> ExecutionChains:
    order, payment = ExecutionDocument.CASH_ORDER, ExecutionDocument.PAYMENT_ORDER
    return ExecutionChains(
        cash=(
            ExecutionStep(key="kassa", title="Касса", people_ids=(cashier,), document=order),
            ExecutionStep(key="report", title="Авансовый отчёт", people_ids=(cashier,)),
        ),
        invoice=(ExecutionStep(key="bank", title="Банк", people_ids=(cashier,), document=payment),),
    )


def _route(chief: uuid.UUID) -> tuple[MemoRoute, ...]:
    step = MemoRouteStep(title="Главный бухгалтер", people_ids=(chief,))
    return (MemoRoute(key="payment", kind=MemoRouteKind.PAYMENT, steps=(step,)),)


def _open(tab: Tab, live: Live, path: str, ready: str) -> None:
    """Приложение видит новую настройку отеля не сразу — кэш конфига другого процесса."""
    staff_login(tab, live)
    for _ in range(8):
        tab.goto(f"{live.base}/staff/{live.slug}/{path}")
        if tab.eval(f"Boolean(document.querySelector('{ready}'))"):
            return
        tab.sleep(1)
    raise AssertionError(f"{path}: нет {ready}")


def _text(tab: Tab, selector: str) -> str:
    found: str = tab.eval(
        f"document.querySelector({json.dumps(selector)}).textContent.replace(/\\s+/g, ' ').trim()"
    )
    return found


def _click(tab: Tab, selector: str) -> None:
    """Нажать скриптом: форма длинная, и у края экрана касание накрывает нижняя панель."""
    tab.eval(f"document.querySelector({json.dumps(selector)}).click(); 1")


def _row(name: str, place: int) -> str:
    return f'{SETTINGS} [data-list="{name}"] [data-route-row]:nth-child({place})'


def _pick(tab: Tab, row: str, user_id: uuid.UUID) -> None:
    _click(tab, f'{row} [data-step-person][value="{user_id}"]')


def _save(tab: Tab, live: Live, expected: str) -> None:
    tab.eval(f"document.querySelector('{SETTINGS} [name=password]').value = ''; 1")
    tab.type(f"{SETTINGS} [name=password]", live.staff[0]["password"])
    _click(tab, f"{SETTINGS} button[type=submit]")
    tab.wait(f"!document.querySelector('{STATUS}').hidden")
    assert _text(tab, STATUS) == expected


def _titles(tab: Tab, name: str) -> list[str]:
    found: list[str] = tab.eval(
        f"[...document.querySelectorAll('{SETTINGS} [data-list=\"{name}\"] [name=title]')]"
        ".map((field) => field.value)"
    )
    return found


def test_manager_builds_the_route(tab: Tab, live: Live) -> None:
    """Заготовка → люди поиском → свой шаг из образца, «Выше», документ дважды → сохранено; второе
    сохранение прежние шаги не заводит заново."""

    async def prepare() -> tuple[StaffContext, StaffContext]:
        await _switch(live, memo_routes=(), memo_execution_chains=ExecutionChains())
        return await _staff(live, "Жанна Главбух"), await _staff(live, "Кайрат Кассир")

    chief, cashier = live.check(prepare)
    # Приложение — другой процесс: правку теста его кэш конфига видит через срок жизни. Страница,
    # открытая раньше, показала бы прежние шаги, и сохранение честно ответило бы `stale` (#1927).
    tab.sleep(TENANT_CONFIG_CACHE_TTL_SECONDS + 0.5)
    _open(tab, live, "memos/templates", SETTINGS)
    assert _titles(tab, "steps") == ["Главный бухгалтер"]
    assert _titles(tab, "cash") == ["Касса", "Авансовый отчёт"]
    _click(tab, f"{SETTINGS} button[type=submit]")
    assert "хотя бы один человек" in _text(tab, STATUS)

    _pick(tab, _row("steps", 1), chief.user_id)
    assert "Жанна Главбух" in _text(tab, f"{_row('steps', 1)} [data-people-chips]")
    for name, place in (("cash", 1), ("cash", 2), ("invoice", 1)):
        _pick(tab, _row(name, place), cashier.user_id)

    # Новый шаг — из образца: поиск и плашки в нём работают, «Выше» ставит его раньше отчёта.
    _click(tab, '[data-route-add][data-list="cash"]')
    added = _row("cash", 3)
    tab.eval(f"document.querySelector('{added} details').open = true; 1")
    tab.type(f"{added} [name=title]", "Сверка")
    tab.type(f"{added} [data-people-search-input]", "кайрат")
    shown = tab.eval(f"document.querySelectorAll('{added} [data-person]:not([hidden])').length")
    assert shown == 1
    _pick(tab, added, cashier.user_id)
    assert "Кайрат Кассир" in _text(tab, f"{added} [data-people-chips]")
    _click(tab, f"{added} [data-route-up]")
    assert _titles(tab, "cash") == ["Касса", "Сверка", "Авансовый отчёт"]
    assert tab.eval(f"document.querySelector('{_row('cash', 1)} [data-route-up]').disabled")

    document_field = f"document.querySelector('{_row('cash', 2)} [name=document]')"
    tab.eval(f"{document_field}.value = 'cash_order'; 1")
    _click(tab, f"{SETTINGS} button[type=submit]")
    assert _text(tab, STATUS) == "Номер документа вписывают ровно на одном шаге каждого способа."
    tab.eval(f"{document_field}.value = ''; 1")
    _click(tab, f"{SETTINGS} button[type=submit]")
    assert _text(tab, STATUS) == "Введите свой пароль."
    _save(tab, live, "Порядок сохранён.")

    async def config() -> TenantConfig:
        clear_tenant_config_cache()  # сохраняет другой процесс — приложение
        async with platform_session_scope() as session:
            return await load_tenant_config(session, live.tenant_id)

    first = live.check(config).memo_execution_chains
    assert [step.title for step in first.cash] == ["Касса", "Сверка", "Авансовый отчёт"]
    assert tab.eval("document.querySelector('[data-route-warning]').hidden")

    _click(tab, f"{_row('cash', 2)} [data-route-delete]")
    _save(tab, live, "Порядок сохранён.")
    second = live.check(config).memo_execution_chains
    assert [step.key for step in second.cash] == [first.cash[0].key, first.cash[2].key]
    assert second.invoice == first.invoice


def test_author_sees_the_route_of_the_chosen_method(tab: Tab, live: Live) -> None:
    """Отметка «Денежная записка» открывает «Как платить»; порядок — выбранного способа; без способа
    «Отправить…» не уходит, а черновик способ помнит."""
    chief, cashier = (uuid.UUID(person["user_id"]) for person in live.staff[:2])

    async def prepare() -> None:
        await _switch(live, memo_routes=_route(chief), memo_execution_chains=_chains(cashier))
        await set_member_memo_stage(cashier, live.tenant_id, 1, required=False, actor_user_id=chief)

    live.check(prepare)
    _open(tab, live, "memos/new", PAYMENT)
    hidden = f"document.querySelector('{PAYMENT}').hidden"
    assert tab.eval(hidden)
    _click(tab, "[data-memo-monetary]")
    assert not tab.eval(hidden)
    route = f'{PAYMENT} [data-payment-route="cash"]'
    assert tab.eval(f"document.querySelector('{route}').hidden")

    tab.type("#memo-title", "Оплата ремонта")
    tab.type("#memo-body", "Счёт приложен.")
    tab.eval(f"document.querySelector('[data-recipient][value=\"{cashier}\"]').click(); 1")
    _click(tab, "[data-draft-send]")
    assert _text(tab, "[data-draft-status]") == "Выберите, как платить: наличные или счёт."

    _click(tab, f'{PAYMENT} [value="cash"]')
    assert not tab.eval(f"document.querySelector('{route}').hidden")
    assert tab.eval(f"document.querySelector('{PAYMENT} [data-payment-route=\"invoice\"]').hidden")
    tab.eval("window.NecturnMemoDraft.save().then(() => { window.__saved = 1; }); 1")
    tab.wait("window.__saved === 1")
    tab.goto(tab.eval("location.href"))
    assert tab.eval(f"document.querySelector('{PAYMENT} :checked').value") == "cash"
    # Отметку сняли — способ с черновиком не уходит, и сохранение не отказывает.
    _click(tab, "[data-memo-monetary]")
    assert tab.eval(hidden)
    tab.eval(
        "window.NecturnMemoDraft.save().then((saved) => { window.__saved = saved ? 2 : 3; }); 1"
    )
    tab.wait("window.__saved")
    assert tab.eval("window.__saved") == 2


async def _memo_at_the_cashier(live: Live) -> uuid.UUID:
    """Денежная записка подписана главным бухгалтером и ждёт кассу — менеджера сида."""
    author, chief = await _staff(live, "Айгуль Автор"), await _staff(live, "Жанна Главбух")
    cashier = uuid.UUID(live.staff[0]["user_id"])
    await _switch(live, memo_routes=_route(chief.user_id), memo_execution_chains=_chains(cashier))
    strokes = memos_api.SignatureStrokes(strokes=(((10, 20), (300, 200), (600, 120)),))
    for staff in (author, chief):
        await memos_api.set_signature_sample(staff, strokes)
    memo_id = await memos_api.create_draft(
        author,
        memos_api.MemoDraftInput(
            title="Оплата ремонта кофемашины",
            body="Прошу выдать наличные мастеру. Счёт приложен.",
            monetary=True,
            payment_method=PaymentMethod.CASH,
        ),
    )
    await memos_api.attach_file(author, memo_id, make_pdf(1), "Счёт.pdf")
    for staff, intent in ((author, memos_api.SendIntent()), (chief, memos_api.SignIntent())):
        request = await memos_api.begin_action(staff, memo_id, intent)
        answer = memos_api.PasswordAnswer(
            challenge_id=request.challenge_id, password=PASSWORD, client_ip="test"
        )
        await memos_api.complete_action(staff, memo_id, intent, answer)
    return memo_id


def test_cashier_marks_and_takes_the_memo_off(tab: Tab, desk: Live) -> None:
    """Без номера окно подтверждения не открывается; с номером уходит шаг и номер. «Снять с
    исполнения» открывает форму с причиной, «Отмена» прячет."""
    memo_id = desk.check(lambda: _memo_at_the_cashier(desk))
    _open(tab, desk, f"memos/{memo_id}", DOCK)
    tab.eval(CONFIRMED)
    dialog = "document.querySelector('[data-memo-confirm]').open"

    def confirm() -> dict[str, object]:
        """Ввести пароль в окне и вернуть намерение, которое ушло на сервер."""
        tab.wait(dialog)
        tab.wait("!document.querySelector('[data-confirm-password-box]').hidden")
        tab.type("[data-confirm-password]", "любой")
        _click(tab, "[data-confirm-password-box] button[type=submit]")
        intent: dict[str, object] = json.loads(tab.wait('sessionStorage.getItem("sent")'))["intent"]
        return intent

    _click(tab, f"{DOCK} button[type=submit]")
    assert _text(tab, "[data-memo-status]") == "Впишите номер документа." and not tab.eval(dialog)
    tab.type(f"{DOCK} [name=number]", " 118 ")
    _click(tab, f"{DOCK} button[type=submit]")
    assert confirm() == {"kind": "done", "step_key": "kassa", "number": "118"}

    # Ответ подменён, поэтому после перезагрузки записка та же: ещё ждёт кассу.
    tab.wait(f"!window.__stubbed && document.querySelector('{DOCK}')")
    tab.eval('sessionStorage.removeItem("sent"); 1')
    tab.eval(CONFIRMED)
    form = "#execution-cancelled-kassa"
    opener = f'[data-target="{form[1:]}"]'
    assert tab.eval(f"document.querySelector('{form}').hidden")
    _click(tab, opener)
    assert not tab.eval(f"document.querySelector('{form}').hidden")
    _click(tab, f"{form} [data-execution-close]")
    assert tab.eval(f"document.querySelector('{form}').hidden")
    _click(tab, opener)
    _click(tab, f"{form} button[type=submit]")
    assert _text(tab, f"{form} [data-execution-status]").startswith("Напишите почему")
    tab.type(f"{form} [name=reason]", "Купили дешевле")
    _click(tab, f"{form} button[type=submit]")
    assert confirm() == {"kind": "cancelled", "step_key": "kassa", "reason": "Купили дешевле"}

    # Отказы окна — своими словами: коллега опередил (кто и когда), человек порядка ушёл.
    late = "Уже отметил(а) Кассир 28.12 в 11:40. Обновите страницу."
    marked = {"who": "Кассир", "when": "28.12 в 11:40"}
    for code, field, reason, shown in (
        ("ERR-MEMO-002", "step_key", "already_marked", late),
        ("ERR-PLATFORM-002", "route", "not_a_member", texts.MESSAGES["route_member"]),
        ("ERR-PLATFORM-002", "route", "author_only", texts.MESSAGES["author_only"]),
        ("ERR-PLATFORM-002", "number", "same_number", texts.MESSAGES["same_number"]),
        (
            "ERR-PLATFORM-002",
            "payment_method",
            "method_required",
            texts.MESSAGES["method_required"],
        ),
        ("ERR-MEMO-002", "", "", texts.MESSAGES["changed"]),
    ):
        details = [{"field": field, "reason": reason, **marked}] if reason else None
        tab.wait("document.readyState === 'complete' && window.NecturnMemoConfirm")
        tab.goto(tab.eval("location.href"))
        tab.eval(REFUSED % json.dumps({"code": code, "message": "x", "details": details}))
        tab.wait("!document.querySelector('[data-confirm-status]').hidden")
        assert _text(tab, "[data-confirm-status]") == shown, reason
