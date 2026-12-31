"""Тексты доработки и редакций записки (spec 0095 §5, §6, §8; PR 4б серии #1397, #1957).
Список §8 — вариант окна по спеке; новые сверх него показаны основателю через
диспетчера — запись `docs/founder-review/2026-12-11-pr1414-revision-screens.md`.
"""

from __future__ import annotations

from typing import Final

from hospitality.staff_portal import memos_texts as texts

# Правка самим и поручение (§5, §8).
EDIT: Final = "Изменить"
ASSIGN: Final = "Поручить доработку"
EDIT_TITLE: Final = "Новая редакция"
BODY: Final = "Текст"
EDIT_HINT: Final = (
    "Правка станет редакцией {number}. Подписи под прежней редакцией останутся и будут "
    "относиться к ней. Заголовок, порядок шагов, «На ознакомление» и вложения не меняются."
)
SAVE: Final = "Сохранить редакцию"
CANCEL: Final = "Отмена"
TO_WHOM: Final = "Кому — по порядку, можно нескольких"
OWN_SERVICES: Final = "Ваши службы"
OTHER_PEOPLE: Final = "Остальные сотрудники"
STEP_NOTE: Final = "Что исправить — {name}"
ORDER_HINT: Final = (
    "Правят по очереди, в порядке выбора: первый передаёт следующему, последний сдаёт вам."
)
WAIT_HINT: Final = (
    "Записка подождёт, пока доработку не сдадут. Подписи под прежней редакцией останутся "
    "и будут относиться к ней."
)

# Открытая доработка (§5, §8).
STATUS: Final = "На доработке — {name}"
TASK_TITLE: Final = "Доработка"
ASSIGNED: Final = "{name} поручил(а) доработку {when}"
ASSIGNED_TO_ME: Final = "{name} поручил(а) вам доработку: {note}"
TURN: Final = "Сейчас у {name}"
STEP_LINE: Final = "{position}. {name}"
STEP_EDITING: Final = "правит сейчас, с {when}"
STEP_WAITING: Final = "ждёт своей очереди"
STEP_HANDED: Final = "передал(а) дальше — ред. {number}"
STEP_SKIPPED: Final = "пропущен(а)"
HAND_ON: Final = "Готово — передать дальше"
SUBMIT: Final = "Сдать доработку"
NEXT_HINT: Final = "Дальше — {name}."
LAST_HINT: Final = "После сдачи записка вернётся к {name}."
NOT_YOUR_TURN: Final = "Текст правит тот, чья очередь. Вы можете написать примечание."
SKIP: Final = "Пропустить"
SKIP_CONFIRM: Final = "Пропустить {name}? Очередь перейдёт к следующему."
# Пропуск последнего — как «Сдать доработку» без правок (§5; запись founder-review PR #1423).
SKIP_LAST_CONFIRM: Final = (
    "Пропустить {name}? Доработка закончится, записка вернётся к вам на подпись."
)
RECALL: Final = "Забрать доработку"
RECALL_CONFIRM: Final = (
    "Забрать доработку? Записка вернётся к вам на подпись, сданные правки останутся."
)
GONE: Final = "{name} больше не работает в отеле — нажмите «Пропустить»."
NOTES: Final = "Примечания"
NOTE_ADD: Final = "Добавить примечание"
# Кто видит — как отдаёт `modules/memos/reading.py` (spec 0095 §5; #1700): все участники хода и
# исполнители, а не только поручивший.
NOTES_HINT: Final = (
    "Примечания видят участники записки — автор, получатели, до которых она дошла, и исполнители "
    "доработки; ознакомляемые — нет. В записку и на печать они не идут."
)
NOTE_LINE: Final = "{name}, {when}"

# Ошибки форм — data-msg-* (static/memo_revision.js).
MESSAGES: Final = {
    "pick": "Выберите, кому поручить.",
    "notes": "Напишите каждому, что исправить.",
    "unchanged": texts.MESSAGES["unchanged"],
    "fill": "Заполните текст, обе даты и сумму предоплаты.",
    "note_empty": "Напишите примечание.",
    "members": "Кто-то из выбранных больше не работает в отеле — проверьте список.",
}

# Редакции на карточке и печати (§6, §8).
REVISION_LINE: Final = "Редакция {number} от {when} — правил(а) {name}"
BY_ASSIGNMENT: Final = " по поручению {name}"
FIRST_LINE: Final = "Редакция 1 от {when} — отправил(а) {name}"
DIFF_HINT: Final = (
    "Подчёркнуто — добавлено, зачёркнуто — удалено по сравнению с редакцией {number}."
)
PREVIOUS: Final = "Прежние редакции"
PREVIOUS_PAPER: Final = "ПРЕЖНИЕ РЕДАКЦИИ"
TASK_NOTE: Final = "Что исправить: {note}"
ROW_TAG: Final = "ред. {number}"
PAPER_TAIL: Final = (
    "Подпись относится к редакции, указанной рядом с ней; с более поздними редакциями "
    "подписавший её не согласовывал."
)

# Прежняя редакция приложением (§5.2, #1957): строка «Приложений» и её собственный лист.
FIRST_EDITION: Final = "Первая редакция от {day}, с подписями"
NEXT_EDITION: Final = "Редакция {number} от {day}, с подписями"
EDITION_HEADING: Final = "{heading}. РЕДАКЦИЯ {number}"
EDITION_RUNNING: Final = "{running}, редакция {number}"
EDITION_STATUS: Final = "Статус: заменена редакцией {number}"
# Утверждающий о правке после своей подписи — рядом с «ред. k» его строки (§5.2).
APPROVED_TAG: Final = "ред. {number} подтверждена: {method}"
AWAITING_TAG: Final = "ред. {number} не подтверждена"

# Пуши (§8): номер, без заголовка — spec 0077 §9.
PUSH_ASSIGNED: Final = "Вам поручена доработка записки {number}"
PUSH_SUBMITTED: Final = "Доработка записки {number} сдана"
PUSH_RECALLED: Final = "Доработку записки {number} забрали"
PUSH_CHANGED: Final = "В записку {number} после вашей подписи внесены изменения"
# Утверждающему, подписавшему до правки (§5.2; слова основателя 31.12, #1957).
PUSH_APPROVE: Final = "Записку {number} изменили после вашей подписи. Посмотрите и подтвердите"
PUSH_NOTE: Final = "Новое примечание к доработке записки {number}"
