"""«Ответы на отзывы» (spec 0111 §4, #1658) в браузере против настоящего приложения (`live`).

Модели нет: ответ `/reviews/draft` подставляет `fetch` страницы, остальное — настоящее. Скрипт
страницы, а не сервер, решает то, что здесь проверено: длинный отзыв не обрезан молча, шкала
оценки — по площадке, «Другой вариант» шлёт прежний черновик, правки не теряются без вопроса.
Ширина — телефон 390 px и компьютер; отзывы — 4000 знаков на трёх языках.
"""

from __future__ import annotations

import json
import uuid

import pytest

from hospitality.platform.config import mutate_tenant_config
from hospitality.platform.models import AiRecipient
from hospitality.platform.review_replies_config import ReviewRepliesConfig
from hospitality.platform.staff_team import set_member_ai_consents
from hospitality.shared.db import platform_session_scope
from hospitality.staff_portal.reviews import DRAFT_MESSAGES, SETTINGS_MESSAGES
from tests.browser.chrome import Tab
from tests.browser.live import Live
from tests.browser.test_memo_execution import _click, _open, _text

pytestmark = pytest.mark.browser

FORM = "[data-review-draft]"
STATUS = "[data-draft-status]"
FAKE_MODEL = """
  window.__sent = []; window.__replies = [];
  const real = window.fetch;
  window.fetch = (url, options) => {
    if (!String(url).endsWith("/reviews/draft")) return real(url, options);
    window.__sent.push(JSON.parse(options.body));
    const [status, body] = window.__replies.shift();
    return Promise.resolve(new Response(JSON.stringify(body), { status }));
  };
  1
"""
REVIEWS = {
    "ru": "Кондиционер гудел всю ночь, но завтрак отличный. ",
    "kk": "Түні бойы шу болды, бірақ таңғы ас өте дәмді екен. ",
    "en": "The air conditioner was loud all night, breakfast was great. ",
}
WIDTHS = ((390, 844, True), (1280, 900, False))


def _enable(live: Live) -> None:
    """Раздел у отеля и отметка согласия менеджера: без неё вместо формы — «Раздел закрыт»."""
    manager = uuid.UUID(live.staff[0]["user_id"])

    async def switch() -> None:
        async with platform_session_scope() as session:
            await mutate_tenant_config(
                session,
                live.tenant_id,
                lambda config: config.model_copy(
                    update={"review_replies": ReviewRepliesConfig(enabled=True)}
                ),
            )
        await set_member_ai_consents(
            manager, live.tenant_id, [AiRecipient.ANTHROPIC_REVIEWS], actor_user_id=manager
        )

    live.check(switch)


def _fill(tab: Tab, selector: str, text: str) -> None:
    tab.eval(f"document.querySelector({json.dumps(selector)}).value = {json.dumps(text)}; 1")


def _choose(tab: Tab, selector: str, value: str) -> None:
    tab.eval(
        f"{{ const field = document.querySelector({json.dumps(selector)});"
        f"field.value = {json.dumps(value)};"
        "field.dispatchEvent(new Event('change', {bubbles: true})); 1 }"
    )


def _reply(tab: Tab, status: int, body: dict[str, object]) -> None:
    tab.eval(f"__replies.push([{status}, {json.dumps(body)}])")


def _value(tab: Tab, selector: str) -> str:
    found: str = tab.eval(f"document.querySelector({json.dumps(selector)}).value")
    return found


def _fits(tab: Tab) -> bool:
    return bool(
        tab.eval("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
    )


def test_draft_by_the_page_script(tab: Tab, live: Live) -> None:
    _enable(live)
    _open(tab, live, "reviews", FORM)
    tab.eval(FAKE_MODEL)

    _click(tab, "[data-draft-run]")
    assert _text(tab, STATUS) == DRAFT_MESSAGES["empty"]
    _fill(tab, "#review-text", "я" * 4001)
    _click(tab, "[data-draft-run]")
    assert _text(tab, STATUS) == DRAFT_MESSAGES["review-long"]
    assert tab.eval("__sent.length") == 0

    # Шкала площадки: у Booking — из 10; перешли на Google — девятка не остаётся.
    _choose(tab, "#review-rating", "9")
    _choose(tab, "#review-platform", "google")
    assert _value(tab, "#review-rating") == ""
    assert tab.eval("document.querySelector('#review-rating [value=\"6\"]').disabled")
    _choose(tab, "#review-rating", "2")

    for width, height, mobile in WIDTHS:
        tab.send(
            "Emulation.setDeviceMetricsOverride",
            {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": mobile},
        )
        for language, line in REVIEWS.items():
            review = (line * 100)[:4000].strip()
            reply = f"{line * 12}\n\n{language}"
            _fill(tab, "#review-text", review)
            _reply(tab, 200, {"text": reply})
            _click(tab, "[data-draft-run]")
            tab.wait(f"document.querySelector('#review-draft').value === {json.dumps(reply)}")
            sent = tab.eval("__sent.at(-1)")
            assert (sent["review"], sent["platform"], sent["rating"]) == (review, "google", 2)
            assert (sent["note"], sent["previous"]) == (None, None)
            assert _fits(tab), f"{width} px, {language}: страница едет вбок"

    # «Другой вариант» — прежний черновик ИИ едет с запросом; отзыв сменили — не едет.
    first = _value(tab, "#review-draft")
    _reply(tab, 200, {"text": "Второй"})
    _click(tab, "[data-draft-another]")
    tab.wait("document.querySelector('#review-draft').value === 'Второй'")
    assert tab.eval("__sent.at(-1).previous") == first
    _fill(tab, "#review-text", "Другой отзыв")
    _reply(tab, 200, {"text": "Третий"})
    _click(tab, "[data-draft-another]")
    tab.wait("document.querySelector('#review-draft').value === 'Третий'")
    assert tab.eval("__sent.at(-1).previous") is None

    # Правленый черновик без согласия не заменяется.
    _fill(tab, "#review-draft", "Третий, с правкой")
    tab.eval("window.__asked = []; window.confirm = (text) => !__asked.push(text); 1")
    sent_before = tab.eval("__sent.length")
    _click(tab, "[data-draft-another]")
    assert tab.eval("__asked") == [DRAFT_MESSAGES["edited"]]
    assert tab.eval("__sent.length") == sent_before
    assert _value(tab, "#review-draft") == "Третий, с правкой"

    # Отказ: текст по коду, черновик на месте, кнопка снова нажимается.
    tab.eval("window.confirm = () => true; 1")
    for code, key in (("ERR-AI-002", "budget"), ("ERR-AI-003", "failed")):
        _reply(tab, 502, {"error": {"code": code}})
        _click(tab, "[data-draft-run]")
        tab.wait(
            f"document.querySelector('{STATUS}').textContent === {json.dumps(DRAFT_MESSAGES[key])}"
        )
        assert _value(tab, "#review-draft") == "Третий, с правкой"
        assert not tab.eval("document.querySelector('[data-draft-run]').disabled")


def test_settings_are_saved_and_survive_a_reload(tab: Tab, live: Live) -> None:
    _enable(live)
    status = "[data-settings-status]"
    _open(tab, live, "reviews/settings", "[data-review-settings]")

    _click(tab, "[data-sample-add]")
    _click(tab, "[data-review-settings] button[type=submit]")
    assert _text(tab, status) == SETTINGS_MESSAGES["sample-empty"]
    _fill(tab, "[name=sample-review]", "Всё понравилось")
    _fill(tab, "[name=sample-reply]", "Рады!")
    _fill(tab, "#review-forbidden", "не упоминать ремонт\n\n  не обещать трансфер ")
    _fill(tab, "#review-contact", "Напишите нам: +7 700 000 00 00")
    _fill(tab, '[name="signature-ru"]', "Ваш отель")
    assert _fits(tab)
    _click(tab, "[data-review-settings] button[type=submit]")
    tab.wait(
        f"document.querySelector('{status}').textContent === "
        f"{json.dumps(SETTINGS_MESSAGES['saved'])}"
    )

    # Конфиг сохранило само приложение — его кэш уже новый.
    tab.goto(f"{live.base}/staff/{live.slug}/reviews/settings")
    assert _value(tab, "#review-forbidden") == "не упоминать ремонт\nне обещать трансфер"
    assert _value(tab, '[name="signature-ru"]') == "Ваш отель"
    assert _value(tab, "[name=sample-reply]") == "Рады!"
    _click(tab, "[data-sample-delete]")
    assert tab.eval("document.querySelectorAll('[data-sample]').length") == 0
