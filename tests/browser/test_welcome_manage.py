"""Экраны менеджера Welcome-тренинга (spec 0118 §13, #1886) в браузере против `live`.

Менеджер загружает архив с ошибкой и без, меняет и убирает человека, назначает курс сотруднику и
подтверждает его дело; обрыв связи — страница на месте и говорит об этом. Права, чужой отель и
разметку проверяет `staff_portal/tests/test_welcome_manage.py`.
"""

from __future__ import annotations

import json
import uuid
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from hospitality.modules.mentor import api as mentor_api
from hospitality.platform.config import mutate_tenant_config
from hospitality.platform.staff_team import list_tenant_members
from hospitality.shared.db import platform_session_scope
from hospitality.staff_portal import welcome_manage, welcome_manage_course
from tests.browser.chrome import Tab
from tests.browser.live import Live
from tests.browser.test_staff_paths import staff_login

pytestmark = pytest.mark.browser

COURSE = """Название: Курс менеджера
Дорожка: Зал
## Шаг. Кто есть кто
Ключ: people
### Люди. К кому идти
- Старший смены | Анна Примерова | Замены |
### Тест. К кому идти с заменой?
+ К старшему смены
- Ни к кому
Почему: он ставит замены.
## Первая неделя
### Дело. Получил форму
Ключ: uniform
"""
RESULT = "document.querySelector('[data-manage-result]')"
STATUS = "document.querySelector('[data-manage-status]')"


@pytest.fixture
def section(live: Live) -> Iterator[Live]:
    """Раздел включён; на выходе выключен — отель у путей общий."""

    async def switch(on: bool) -> None:
        async with platform_session_scope() as session:
            await mutate_tenant_config(
                session,
                live.tenant_id,
                lambda config: config.model_copy(update={"mentor_welcome_enabled": on}),
            )

    live.check(lambda: switch(True))
    yield live
    live.check(lambda: switch(False))


def _archive(path: Path, text: str) -> str:
    with zipfile.ZipFile(path, "w") as target:
        target.writestr("course.md", text)
    return str(path)


def _open(tab: Tab, live: Live, tail: str) -> None:
    url = f"/staff/{live.slug}/welcome/manage{tail}"
    # Приложение видит новую настройку отеля не сразу — кэш конфига другого процесса.
    for _ in range(8):
        tab.goto(f"{live.base}{url}")
        if tab.eval("Boolean(document.getElementById('welcome-manage-state'))"):
            return
        tab.sleep(1)
    raise AssertionError(f"{url} is closed")


def _reloaded(tab: Tab, expression: str) -> None:
    tab.wait(f"document.readyState === 'complete' && ({expression})")


def test_manager_runs_the_training(tab: Tab, section: Live, tmp_path: Path) -> None:
    live = section
    manager = uuid.UUID(live.staff[0]["user_id"])
    staff_login(tab, live)
    _open(tab, live, "/course")

    # Без файла и с ошибкой в разметке — сказано, что не так; прежнего курса это не трогает.
    submit = "[data-manage-course] [type=submit]"
    tab.tap(submit)
    tab.wait(
        f"{RESULT}.textContent === {json.dumps(welcome_manage_course.UPLOAD_TEXTS['no_file'])}"
    )
    tab.upload(
        "#manage-archive", _archive(tmp_path / "bad.zip", COURSE.replace("Ключ: people\n", ""))
    )
    tab.tap(submit)
    tab.wait(f"{RESULT}.textContent.includes('Файл course.md, строка 3')")
    tab.upload("#manage-archive", _archive(tmp_path / "good.zip", COURSE))
    tab.tap(submit)
    tab.wait(f"{RESULT}.textContent.includes('Шагов: 1, вопросов: 1, дел: 1')")
    tab.tap("[data-manage-result] button")
    _reloaded(tab, "document.querySelector('.manage-steps')")

    # Имя на карточке сменили, потом убрали: должность осталась.
    _open(tab, live, "/people")
    tab.tap(".manage-person summary")
    tab.eval("document.querySelector('[name=full_name]').value = ''; 1")
    tab.type("[name=full_name]", "Вера Новая")
    tab.tap("[data-manage-person] [type=submit]")
    _reloaded(tab, "document.body.textContent.includes('Вера Новая · правили в кабинете')")
    tab.eval("window.confirm = () => true; 1")
    tab.tap(".manage-person summary")
    tab.tap("[data-manage-clear]")
    _reloaded(tab, "document.body.textContent.includes('Без имени')")

    # Назначить: без отметки — отказ словами, без связи — страница на месте.
    async def colleague() -> uuid.UUID:
        members = await list_tenant_members(live.tenant_id)
        return next(m.user_id for m in members if m.user_id != manager and not m.is_platform_admin)

    learner_id = live.check(colleague)
    _open(tab, live, "")
    assign = "[data-manage-assign] [type=submit]"
    tab.tap(assign)
    tab.wait(f"{STATUS}.textContent === {json.dumps(welcome_manage.TEXTS['nobody'])}")
    tab.tap(f'label:has(input[value="{learner_id}"])')
    tab.eval(
        "window.__fetch = window.fetch; window.fetch = () => Promise.reject(new TypeError()); 1"
    )
    tab.tap(assign)
    tab.wait(f"{STATUS}.textContent === {json.dumps(welcome_manage.TEXTS['failed'])}")
    tab.eval("window.fetch = window.__fetch; 1")
    tab.tap(assign)
    row = f'[data-manage-learner="{learner_id}"]'
    _reloaded(tab, f"document.querySelector({json.dumps(row)})")

    # Дело отметил новичок — менеджер подтвердил.
    async def mark() -> None:
        [member] = [m for m in await list_tenant_members(live.tenant_id) if m.user_id == learner_id]
        await mentor_api.mark_welcome_task(welcome_manage.learner_of(member), "uniform", done=True)

    live.check(mark)
    _open(tab, live, "/week")
    tab.tap(f"{row} [data-manage-confirm]")
    _reloaded(tab, "document.querySelector('.manage-finished')")
    [read] = live.check(lambda: _summary(live, learner_id))
    assert read.tasks[0].confirmed_by_user_id == manager


async def _summary(live: Live, user_id: uuid.UUID) -> list[mentor_api.WelcomeLearnerSummary]:
    members = [m for m in await list_tenant_members(live.tenant_id) if m.user_id == user_id]
    return await mentor_api.welcome_overview([welcome_manage.learner_of(m) for m in members])
