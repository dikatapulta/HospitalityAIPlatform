"""Тяжесть жалобы решает код (spec 0119 §4, §11): каждая причина и каждое слово.

«Суд» — по границам слова (`severity-words`, ревью PR #1936): «грязная посуда» не должна
будить менеджера ночью.
"""

from __future__ import annotations

import pytest

from hospitality.modules.feedback.api import ComplaintCause, ComplaintSeverity
from hospitality.modules.feedback.severity import SERIOUS_CAUSES, has_serious_words, severity_of


@pytest.mark.parametrize("cause", list(ComplaintCause))
def test_every_cause_has_a_severity(cause: ComplaintCause) -> None:
    serious = {ComplaintCause.SAFETY, ComplaintCause.HEALTH, ComplaintCause.LOSS}
    expected = ComplaintSeverity.SERIOUS if cause in serious else ComplaintSeverity.NORMAL

    assert severity_of(cause, ["не нравится"]) is expected
    assert serious == SERIOUS_CAUSES


@pytest.mark.parametrize(
    "text",
    [
        "получил травму в душе",
        "у ребёнка отравление",
        "муж отравился в ресторане",
        "ожог от чайника",
        "обжёгся о батарею",
        "это кража",
        "у меня украли кошелёк",
        "пропали деньги, тут воры",
        "вызову полицию",
        "подам на вас в суд",
        "увидимся в суде",
        "буду судиться",
        "дойду до суда",
        "жарақат алдым",
        "тамақтан уландым",
        "қолымда күйік бар",
        "телефонымды ұрлап кетті",
        "полицияға барамын",
        "сотқа беремін",
        "I got injured in the shower",
        "food poisoning after dinner",
        "I burned my hand on the kettle",
        "my wallet was stolen",
        "there is a thief here",
        "I will call the police",
        "we will sue you",
        "see you in court",
        "УКРАЛИ ТЕЛЕФОН",
        # Пропажа вещей и насилие (ревью PR #1944): форма и палец вниз модель не зовут.
        "у меня пропал кошелёк",
        "пропали из сейфа мои деньги",
        "деньги из сумки куда-то исчезли",
        "вещи пропали, пока убирали номер",
        "әмияным жоғалды",
        "бөлмеден ақшам жоғалып кетті",
        "сағатым жоғалды",
        "my wallet is missing",
        "our two bags have simply disappeared",
        "money is missing from the safe",
        "охранник ударил меня",
        "меня вчера толкнул швейцар",
        "охрана избила гостя",
        "ко мне приставал сотрудник",
        "это домогательство",
        "администратор мне угрожал",
        "күзетші мені ұрды",
        "қызметкер қызыма тиісіп жүр",
        "the guard hit me",
        "he touched my daughter",
        "a waiter harassed us",
    ],
)
def test_serious_words(text: str) -> None:
    assert has_serious_words(text)
    assert severity_of(ComplaintCause.OTHER, [None, text]) is ComplaintSeverity.SERIOUS


@pytest.mark.parametrize(
    "text",
    [
        "грязная посуда",
        "посуды не хватает, посудомойка гудит",
        "судно под окном гудит",
        "судя по всему, забыли про нас",
        "что за судьба",
        "идите суда",
        "говорили украдкой",
        "дворник шумит",
        "повар пересолил суп",
        "пять сот тенге лишних",
        "қонақүй сотрудники дөрекі",
        "the toast was burnt",
        "the tennis court is closed",
        "no courtesy at all",
        "Sue at the desk was rude",
        "всю ночь шумели соседи",
        "пропал интернет",
        "вчера пропала горячая вода",
        "телефон не работает и пропал интернет",
        "у телефона пропала связь",
        "пропало всё желание сюда ехать",
        "в нос ударил запах",
        "меня с порога ударил запах краски",
        "ценник ударил по карману",
        "на пристани шумно",
        "диван приставлен к стене",
        "интернет жоғалды",
        "телефоннан байланыс жоғалды",
        "екі сағат су жоғалды",
        "маған тиісті бөлме берілмеді",
        "two towels are missing",
        "the remote is missing",
        "my room was not cleaned and the towels are gone",
        "I hit my head on the shelf",
    ],
)
def test_ordinary_words_are_not_serious(text: str) -> None:
    assert not has_serious_words(text)
    assert severity_of(ComplaintCause.OTHER, [text]) is ComplaintSeverity.NORMAL


def test_model_can_only_raise() -> None:
    assert severity_of(ComplaintCause.NOISE, ["шумно"], raised=True) is ComplaintSeverity.SERIOUS
    # Модель молчит, а причина серьёзная — код решает сам.
    assert severity_of(ComplaintCause.LOSS, ["нет зонта"], raised=False) is (
        ComplaintSeverity.SERIOUS
    )
