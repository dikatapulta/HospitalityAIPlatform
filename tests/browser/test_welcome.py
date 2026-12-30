"""Welcome-тренинг (spec 0118 §11, #1886) в браузере против настоящего приложения (`live`).

Телефон новичка от входа до сданной проверки: выбор дорожки, место на карточке, обрыв связи на
«дальше» и на ответе, «Можно или нельзя». Начало курса по-русски и по-казахски на телефоне и
компьютере и новая редакция посреди шага (#1928). Курс — без фото: их выдачу и правила сервера
проверяет `staff_portal/tests/test_welcome.py`.
"""

from __future__ import annotations

import io
import json
import uuid
import zipfile
from collections.abc import Iterator
from datetime import date

import pytest

from hospitality.modules.mentor import api as mentor_api
from hospitality.platform.config import mutate_tenant_config
from hospitality.shared.db import platform_session_scope
from hospitality.staff_portal import welcome_words
from tests.browser.chrome import Tab
from tests.browser.live import Live
from tests.browser.test_staff_paths import staff_login

pytestmark = pytest.mark.browser

WORDS = welcome_words.WORDS[welcome_words.RU]
KK_WORDS = welcome_words.WORDS[welcome_words.KK]
FILLER = "\n".join(f"- пункт {number} о том, как устроена смена" for number in range(14))
COURSE = f"""Название: Курс для браузера
Дорожка: Зал
Дорожка: Кухня
Место: Веранда
## Шаг. Куда вы пришли
Ключ: hotel
### Карточка. Первая
{FILLER}
### Карточка. Вторая
{FILLER}
### Можно или нельзя. Вид
- Яркий лак | Скалывается.
### Тест. Гость спросил не о том. Что делать?
- Уйти
+ Помочь
Почему: гость не обязан знать, кто за что отвечает.
## Шаг. Зал
Ключ: hall
Для: Зал
### Карточка. Стол
Поздоровайтесь.
"""

# «Нет связи»: пока `__offline`, запросы действий не доходят; в `__sent` — те, на которые сервер
# уже ответил: страница, открытая сразу после записи, читает записанное (#1928).
FETCH = """
  window.__sent = [];
  const realFetch = window.fetch;
  window.fetch = (url, options) => {
    if (!String(url).includes("/api/welcome/")) return realFetch(url, options);
    if (window.__offline) return Promise.reject(new TypeError("offline"));
    return realFetch(url, options).then((response) => {
      window.__sent.push(String(url).split("/api/welcome/")[1]);
      return response;
    });
  };
"""


@pytest.fixture
def newcomer(live: Live) -> Iterator[Live]:
    """Курс загружен и назначен менеджеру сида; на выходе раздел выключен — отель у путей общий."""
    manager = uuid.UUID(live.staff[0]["user_id"])

    async def switch(on: bool) -> None:
        async with platform_session_scope() as session:
            await mutate_tenant_config(
                session,
                live.tenant_id,
                lambda config: config.model_copy(update={"mentor_welcome_enabled": on}),
            )

    async def prepare() -> None:
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as target:
            target.writestr("course.md", COURSE)
        await mentor_api.replace_welcome_course(
            archive.getvalue(), service_names={}, uploaded_by_user_id=None
        )
        # Менеджер у путей общий: прогресс и казахский могли остаться от соседнего теста.
        await mentor_api.delete_erased_staff_learning([manager])
        await mentor_api.assign_welcome([manager], assigned=True, actor_user_id=manager)
        await mentor_api.set_learner_language(manager, mentor_api.LearnerLanguage.RU)
        await switch(True)

    live.check(prepare)
    yield live
    live.check(lambda: switch(False))


def _text(selector: str) -> str:
    return f"document.querySelector({json.dumps(selector)}).textContent"


def _path(tail: str) -> str:
    return f'location.pathname.endsWith("{tail}") && document.readyState === "complete"'


def test_newcomer_goes_from_login_to_the_passed_check(tab: Tab, newcomer: Live) -> None:
    live = newcomer
    tab.init_script(FETCH)
    # Приложение видит новую настройку отеля не сразу — кэш конфига другого процесса.
    for _ in range(8):
        staff_login(tab, live)
        if tab.eval('location.pathname.includes("/welcome")'):
            break
        tab.sleep(1)
    tab.wait(_path("/welcome/start"))

    # Без ответа кнопка не нажимается и говорит, чего не хватает; «Другая работа» прячет место.
    submit = "document.querySelector('.welcome-dock [type=\"submit\"]').disabled"
    assert tab.eval(submit) and tab.eval(_text("[data-welcome-status]")) == WORDS["job_missing"]
    tab.tap('[data-group="job"] .welcome-option:nth-child(1)')
    tab.wait(f"{_text('[data-welcome-status]')} === {json.dumps(WORDS['place_missing'])}")
    tab.tap('[data-group="job"] .welcome-option-other')
    tab.wait("document.querySelector('[data-group=\"place\"]').hidden")
    assert tab.eval(submit) is False
    tab.tap('[data-group="job"] .welcome-option:nth-child(1)')
    tab.tap('[data-group="place"] .welcome-option:nth-child(1)')
    tab.tap('.welcome-dock [type="submit"]')
    tab.wait(_path("/welcome/steps/hotel"))

    # Дочитал до второй карточки, ушёл — вернулся на неё.
    tab.eval('document.getElementById("card-2").scrollIntoView(); 1')
    tab.wait('window.__sent.includes("steps/hotel/card")')
    tab.goto(f"{live.base}/staff/{live.slug}/welcome/now")
    tab.wait('location.hash === "#card-2" && window.scrollY > 200')

    # «Можно или нельзя»: ответ и объяснение сразу, без сервера.
    tab.tap('[data-welcome-choice] [data-answer="yes"]')
    assert tab.eval(_text("[data-verdict]")) == WORDS["wrong"]
    assert "Скалывается." in tab.eval(_text("[data-why]"))

    # Нет связи — шаг не пройден молча: страница на месте и говорит об этом; ещё раз — дальше.
    tab.eval("window.__offline = true")
    tab.tap("[data-welcome-next]")
    tab.wait(f"{_text('[data-welcome-status]')} === {json.dumps(WORDS['failed'])}")
    tab.eval("window.__offline = false; 1")
    tab.tap("[data-welcome-next]")
    tab.wait(_path("/welcome/steps/hall"))
    tab.tap("[data-welcome-next]")
    tab.wait(_path("/welcome/test"))

    # Ошибка: верный вариант и «почему» сразу, итог ведёт к шагу; пересдача — тут же.
    tab.tap("#welcome-quiz-go")
    tab.tap(".welcome-quiz-option:nth-child(1)")
    tab.eval("window.__offline = true")
    tab.tap("#welcome-quiz-go")
    tab.wait(f"{_text('#welcome-quiz-status')} === {json.dumps(WORDS['failed'])}")
    tab.eval("window.__offline = false; 1")
    tab.tap("#welcome-quiz-go")
    tab.wait("!document.querySelector('#welcome-quiz-why').hidden")
    assert "Правильный ответ: Помочь. Гость не обязан" in tab.eval(_text("#welcome-quiz-why"))
    tab.tap("#welcome-quiz-go")
    tab.wait("document.querySelector('#welcome-quiz-steps a')")
    link = "document.querySelector('#welcome-quiz-steps a').getAttribute('href')"
    assert tab.eval(link) == f"/staff/{live.slug}/welcome/steps/hotel"
    tab.tap("#welcome-quiz-go")
    tab.tap(".welcome-quiz-option:nth-child(2)")
    tab.tap("#welcome-quiz-go")
    tab.wait("!document.querySelector('#welcome-quiz-why').hidden")
    tab.tap("#welcome-quiz-go")
    tab.wait("document.querySelector('#welcome-quiz-done').offsetParent")

    # Прошёл — режим новичка выключился сам: вход снова на «Обзор».
    staff_login(tab, live)
    assert tab.eval("location.pathname") == f"/staff/{live.slug}"
    assert tab.eval("document.querySelector('[data-welcome-card]')") is None


KAZAKH_HEAD = """Название: Курс для браузера
Қазақша: Браузерге арналған курс
Дорожка: Зал
Қазақша: Зал kk
Дорожка: Кухня
Қазақша: Ас үй
Место: Веранда
Қазақша: Веранда kk
"""
KAZAKH_COURSE = COURSE.replace(
    "Название: Курс для браузера\nДорожка: Зал\nДорожка: Кухня\nМесто: Веранда\n", KAZAKH_HEAD
)


@pytest.mark.parametrize(("language", "width"), [("ru", 1440), ("kk", 390), ("kk", 1440)])
def test_start_in_both_languages_and_a_new_edition_mid_step(
    tab: Tab, newcomer: Live, language: str, width: int
) -> None:
    """Начало курса — на языке сотрудника, когда лист «Начало курса» проверен; экран не шире
    окна. Новая редакция убрала шаг, пока он открыт, — страница говорит об этом и открывает
    список заново, а не молча (#1928)."""
    live = newcomer
    manager = uuid.UUID(live.staff[0]["user_id"])
    words = KK_WORDS if language == "kk" else WORDS
    assert KAZAKH_COURSE != COURSE

    async def kazakh() -> None:
        await _upload(KAZAKH_COURSE)
        start = (await mentor_api.welcome_translations())[0]
        assert start.unit == mentor_api.START_UNIT and start.digest is not None
        await mentor_api.mark_welcome_translation(
            start.unit,
            digest=start.digest,
            checked_on=date(2026, 12, 30),
            checker_title="Переводчик",
            marked_by_user_id=manager,
        )
        await mentor_api.set_learner_language(manager, mentor_api.LearnerLanguage(language))

    live.check(kazakh)
    size = {"width": width, "height": 900, "deviceScaleFactor": 1, "mobile": width < 800}
    tab.send("Emulation.setDeviceMetricsOverride", size)
    for _ in range(8):
        staff_login(tab, live)
        if tab.eval('location.pathname.includes("/welcome")'):
            break
        tab.sleep(1)
    tab.wait(_path("/welcome/start"))

    title, job = (
        ("Браузерге арналған курс", "Зал kk") if language == "kk" else ("Курс для браузера", "Зал")
    )
    assert tab.eval(_text(".welcome-body h1")) == title
    assert tab.eval(_text('[data-group="job"] .welcome-option:nth-child(1) span')) == job
    assert tab.eval(_text('[data-group="job"] legend')) == words["job_question"]
    assert tab.eval("document.documentElement.scrollWidth <= innerWidth")
    tab.tap('[data-group="job"] .welcome-option:nth-child(1)')
    tab.tap('[data-group="place"] .welcome-option:nth-child(1)')
    tab.tap('.welcome-dock [type="submit"]')
    tab.wait(_path("/welcome/steps/hotel"))
    assert tab.eval("document.documentElement.scrollWidth <= innerWidth")

    live.check(lambda: _upload(KAZAKH_COURSE.replace("Ключ: hotel", "Ключ: hotel-new")))
    tab.tap("[data-welcome-next]")
    tab.wait(f"{_text('[data-welcome-status]')} === {json.dumps(words['changed'])}")
    tab.wait(_path("/welcome"))


async def _upload(text: str) -> None:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as target:
        target.writestr("course.md", text)
    await mentor_api.replace_welcome_course(
        archive.getvalue(), service_names={}, uploaded_by_user_id=None
    )
