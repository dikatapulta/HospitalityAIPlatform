"""Итог заявки гостю, когда перевод упал: тот же текст на трёх языках (#1689).

Итог (`notifications.py`) и поправка (`reopen_notice.py`) уходят переводом канонического
русского текста на язык гостя (spec 0021 П-1). Сбой перевода не съедает уведомление, но
гость, не читающий по-русски, получил бы текст, которого не поймёт. Поэтому резерв —
казахский, русский и английский с новой строки, как статические тексты #224
(`channels/common/guest_turn.py`). Тексты — founder-review 2026-12-23-pr0000-guest-fallback.

Ключ — русский шаблон как он есть: шаблоны живут у подписчиков, а тест
`test_guest_fallback.py` держит, что у каждого из них здесь есть пара.
"""

from __future__ import annotations

from typing import Final

# Русский шаблон → (казахский, английский); `{summary}` — суть словами гостя.
_KK_EN: Final[dict[str, tuple[str, str]]] = {
    "Ваша заявка «{summary}» выполнена. Спасибо!": (
        "«{summary}» өтінішіңіз орындалды. Рақмет!",
        'Your request "{summary}" is done. Thank you!',
    ),
    (
        "Ваша заявка «{summary}» выполнена частично. Если нужно что-то ещё — напишите мне, "
        "пожалуйста."
    ): (
        "«{summary}» өтінішіңіз ішінара орындалды. Тағы бірдеңе керек болса, маған жазыңыз.",
        'Your request "{summary}" is partly done. If you need anything else, please write to me.',
    ),
    (
        "К сожалению, вашу заявку «{summary}» пришлось отменить. "
        "Если она ещё актуальна — напишите мне, пожалуйста."
    ): (
        "Өкінішке қарай, «{summary}» өтінішіңізді болдырмауға тура келді. "
        "Әлі де керек болса, маған жазыңыз.",
        'Unfortunately, your request "{summary}" had to be cancelled. '
        "If you still need it, please write to me.",
    ),
    (
        "К сожалению, вашу заявку «{summary}» выполнить не получится: этого сейчас "
        "нет в наличии. Если подойдёт что-то другое — напишите мне, пожалуйста."
    ): (
        "Өкінішке қарай, «{summary}» өтінішіңізді орындай алмаймыз: бұл қазір жоқ. "
        "Басқа бірдеңе жараса, маған жазыңыз.",
        "Unfortunately, we can't fulfil your request \"{summary}\": it isn't available "
        "right now. If something else would do, please write to me.",
    ),
    (
        "Заявку «{summary}» закрыли — как мы поняли, она больше не нужна. "
        "Если это не так, напишите мне, пожалуйста."
    ): (
        "«{summary}» өтінішін жаптық — түсінуімізше, ол енді қажет емес. "
        "Олай болмаса, маған жазыңыз.",
        'We closed the request "{summary}" — as we understood, you no longer need it. '
        "If that's not so, please write to me.",
    ),
    (
        "К сожалению, с заявкой «{summary}» отель помочь не может — такой услуги "
        "у нас нет. Если нужно что-то ещё — напишите мне, пожалуйста."
    ): (
        "Өкінішке қарай, «{summary}» өтініші бойынша қонақүй көмектесе алмайды — бізде "
        "мұндай қызмет жоқ. Тағы бірдеңе керек болса, маған жазыңыз.",
        "Unfortunately, the hotel can't help with \"{summary}\" — we don't offer this "
        "service. If you need anything else, please write to me.",
    ),
    "Простите, мы поторопились: заявка «{summary}» ещё не выполнена. Мы уже занимаемся ею.": (
        "Кешіріңіз, асығыс хабарладық: «{summary}» өтініші әлі орындалған жоқ. "
        "Біз онымен айналысып жатырмыз.",
        'Sorry, we were too quick: your request "{summary}" isn\'t done yet. '
        "We're already working on it.",
    ),
}


def known_templates() -> frozenset[str]:
    """Русские шаблоны, у которых есть резерв (для теста полноты)."""
    return frozenset(_KK_EN)


def trilingual(template: str, *, summary: str, staff_note: str | None = None) -> str | None:
    """Резерв на сбой перевода: kk, ru, en с новой строки; None — шаблон без пары.

    Примечание персонала (spec 0021 П-4) остаётся как написано — одной строкой в конце:
    перевести его без модели нечем.
    """
    pair = _KK_EN.get(template)
    if pair is None:
        return None
    kk, en = pair
    text = "\n".join(line.format(summary=summary) for line in (kk, template, en))
    if staff_note:
        text += f"\nОт персонала: {staff_note}"
    return text
