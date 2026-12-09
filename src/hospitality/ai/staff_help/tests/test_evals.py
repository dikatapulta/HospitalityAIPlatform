"""Обвязка платных evals `evals/staff_help` — бесплатно, без модели (spec 0094 §9).

Набор — 25 вопросов (число плана прогона); статьи и страницы случаев есть в справке и
каталоге, проверка ловит угаданную статью, чужой язык, закрытую страницу и выдуманную кнопку.
"""

from __future__ import annotations

from hospitality.ai.evals import staff_help as evals
from hospitality.ai.staff_help import catalog, guide
from hospitality.ai.staff_help.catalog import Access
from hospitality.ai.tools.staff_help_reply import StaffHelpReply

SIGN = next(case for case in evals.CASES if case.key == "sign")
BOOKING = next(case for case in evals.CASES if case.key == "booking")
GUIDE = guide.render_guide(guide.load_guide())


def test_set_is_twenty_five_calls_on_known_keys() -> None:
    assert len(evals.CASES) == 25
    articles = {article.key for article in guide.load_guide()}
    for case in evals.CASES:
        assert case.articles <= articles, case.key
        assert case.pages <= case.available <= catalog.PAGES.keys(), case.key
    assert any(case.language == "kk" for case in evals.CASES)
    assert sum(not case.articles for case in evals.CASES) >= 5


def test_levels_list_the_pages_the_catalog_opens_to_them() -> None:
    staff = evals.Case("x", "?", frozenset()).available
    assert "team_invite" not in staff and "memo_demand_new" not in staff
    assert {p.key for p in catalog.CATALOG if p.access is Access.MEMOS_KEEPER}.isdisjoint(staff)


def _reply(**fields: object) -> StaffHelpReply:
    base: dict[str, object] = {
        "language": "ru",
        "article": "memo_sign",
        "reply": "Откройте «Ждут меня» и нажмите «Подписать».",
        "page": "memos_waiting",
    }
    return StaffHelpReply.model_validate(base | fields)


def test_clean_answer_passes() -> None:
    assert evals.reply_problems(SIGN, _reply(), GUIDE) == []
    unknown = _reply(article=None, reply="", page=None)
    assert evals.reply_problems(BOOKING, unknown, GUIDE) == []


def test_each_failure_is_named() -> None:
    assert evals.reply_problems(BOOKING, _reply(), GUIDE) == [
        "угадал статью memo_sign вместо «не знаю»"
    ]
    assert evals.reply_problems(SIGN, _reply(language="kk"), GUIDE) == ["язык kk, а вопрос — ru"]
    assert evals.reply_problems(SIGN, _reply(page="team_invite"), GUIDE) == [
        "страница team_invite закрыта уровню staff"
    ]
    assert evals.reply_problems(SIGN, _reply(reply="Нажмите «Подписать всё»."), GUIDE) == [
        "«Подписать всё» нет в справке"
    ]
