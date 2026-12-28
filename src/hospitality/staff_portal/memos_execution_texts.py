"""Тексты экранов денежной записки с порядком (spec 0117, #1883, PR 2б): «Как платить», исполнение
на карточке, «Порядки подписи», уведомления.

Вариант окна по спеке — запись `docs/founder-review/2026-12-28-pr1882-memo-routes-texts.md`; новые
сверх неё — запись PR 2б `…-memo-execution-screens.md`. Слова листа печати и архива — константы
`memos_archive_verify.py`; общие тексты записок — `memos_texts.py`.
"""

from __future__ import annotations

from typing import Final

from hospitality.modules.memos import api as memos_api

Kind = memos_api.ExecutionKind

# Черновик (§4).
PAY_TITLE: Final = "Как платить"
PAY_METHODS: Final = {"cash": "Наличные", "invoice": "Счёт на оплату"}
PAY_HINT: Final = "Счёт или другой документ приложите к записке."
PAY_ROUTE: Final = "Порядок: подписи по этапам → {steps}"
PAY_ARROW: Final = " → "

# Статус (§5): в списке — «ждём», на карточке — ещё и с какого дня.
STATUS_WAITING: Final = "{status} · {step}: ждём"
STATUS_WAITING_SINCE: Final = "{status} · {step}: ждём с {day}"
STATUS_DONE: Final = "Исполнено"
STATUS_CANCELLED: Final = "Снята с исполнения"

# Карточка: ход исполнения.
TITLE: Final = "Исполнение"
STEP_DONE: Final = "Исполнено"
STEP_DONE_BY: Final = "Исполнено, {document} № {number}"
STEP_WAITING: Final = "Ждём исполнения"
STEP_WAITING_YOU: Final = "Ждём вашей отметки"
STEP_NOT_YET: Final = "Ещё не дошла"
STEP_NOT_DONE: Final = "Не исполнено"
CORRECTED: Final = "Было № {number}, исправил(а) {who} {day}: {reason}"
CANCELLED_LINE: Final = "Снята с исполнения: {reason}"
HISTORY_TITLE: Final = "История отметок"
HISTORY_LINE: Final = "{when} — {step}: {what} — {who}"
HISTORY_WHAT: Final = {
    Kind.DONE: "исполнено",
    Kind.CORRECTED: "номер исправлен",
    Kind.REOPENED: "отметка снята",
    Kind.CANCELLED: "снята с исполнения",
}
HISTORY_NUMBER: Final = "{what}, № {number}"
HISTORY_REASON: Final = "{what} ({reason})"
HISTORY_CHANGED: Final = "История исполнения изменена в базе."

# Карточка: кнопки бухгалтерии. Ключ — документ шага; None — шаг без документа.
ASK: Final = {
    "cash_order": (
        "Записка согласована. Выдайте деньги, оформите ордер в учётной системе и отметьте здесь."
    ),
    "payment_order": (
        "Записка согласована. Оплатите счёт, проведите платёжное поручение в учётной системе и "
        "отметьте здесь."
    ),
    None: "Записка на шаге «{step}». Сделайте его и отметьте здесь.",
}
NUMBER_LABELS: Final = {
    "cash_order": "Номер расходного кассового ордера",
    "payment_order": "Номер платёжного поручения",
}
DONE_BUTTON: Final = "Исполнено"
CORRECT_BUTTON: Final = "Исправить номер"
REOPEN_BUTTON: Final = "Снять отметку"
CANCEL_BUTTON: Final = "Снять с исполнения"
CLOSE_BUTTON: Final = "Отмена"
REASON_LABEL: Final = "Почему"
CORRECT_HINT: Final = "Прежний номер останется в истории."
REOPEN_HINT: Final = (
    "Отметка поставлена по ошибке? Напишите почему — записка снова встанет на шаг «{step}»."
)
CANCEL_HINT: Final = "Деньги по записке не выдадут. Вернуть её на исполнение будет нельзя."
# Опоздал второй кассир: записка у него уже ушла, поэтому отказ называет, кто и когда отметил.
ALREADY_MARKED: Final = "Уже отметил(а) {who}, {time}. Обновите страницу."
REMIND_EXECUTORS: Final = "Ждёт исполнения: {who} · {age}"

# Уведомления: номер без темы и суммы — их видно на заблокированном экране (spec 0077 §9).
PUSH_EXECUTE: Final = "Записка {number} согласована и ждёт исполнения"
PUSH_AUTHOR: Final = {
    Kind.DONE: "Записка {number}: {step} — исполнено",
    Kind.CORRECTED: "Записка {number}: {step} — номер документа исправлен",
    Kind.REOPENED: "Записка {number}: {step} — отметка снята",
    Kind.CANCELLED: "Записка {number} снята с исполнения",
}
# Отметку сняли: деньги по ней могли и не выдать — «согласована и ждёт» было бы неточно.
PUSH_REOPENED: Final = "Записка {number} снова ждёт исполнения: {step}"

# «Порядки подписи» — карточка менеджера на «Шаблонах записок» (§3).
SETTINGS_TITLE: Final = "Порядки подписи"
SETTINGS_KIND: Final = "Денежная записка"
SETTINGS_INTRO: Final = (
    "Записка идёт по шагам сверху вниз. На шаге подписывают все, кто в нём указан. Этапы, "
    "которые выбирает автор, — раньше этих шагов."
)
SETTINGS_SIGNING: Final = "Подписывают после этапов"
SETTINGS_AFTER: Final = "После согласования: «{method}»"
SETTINGS_AFTER_HINT: Final = (
    "Отметить «Исполнено» может любой из указанных. Номер документа — ровно у одного шага: на "
    "нём выданы деньги."
)
SETTINGS_SELF: Final = "Себя поставить нельзя: это делает другой менеджер."
SETTINGS_STEP: Final = "Название шага"
SETTINGS_PEOPLE: Final = "Кто на шаге"
SETTINGS_DOCUMENT: Final = "Номер документа"
SETTINGS_DOCUMENTS: Final = {
    "": "не нужен",
    "cash_order": "расходный кассовый ордер",
    "payment_order": "платёжное поручение",
}
SETTINGS_ADD: Final = "Добавить шаг"
SETTINGS_UP: Final = "Выше"
SETTINGS_DELETE: Final = "Убрать"
SETTINGS_NOT_READY: Final = (
    "Порядок ещё не задан — денежные записки идут по этапам, без отметки «Исполнено»."
)
SETTINGS_NO_FILES: Final = (
    "Порядок не действует: у отеля выключены вложения, а без них у записки нет отметки "
    "«Денежная записка»."
)
SETTINGS_CONFIRM_LABEL: Final = "Ваш пароль"
SETTINGS_CONFIRM_HINT: Final = (
    "Порядок решает, кто подписывает денежные записки и кто отмечает выдачу денег. Подтвердите "
    "своим паролем, что это делаете вы."
)
SETTINGS_SAVE: Final = "Сохранить порядок"
SETTINGS_PICKER: Final = {
    "pick": "Выберите сотрудников",
    "all": "Все действующие сотрудники отеля",
}
# С чего начать, пока порядка нет: люди пустые, названия и документы менеджер правит.
DEFAULT_SIGNING: Final = ("Главный бухгалтер",)
DEFAULT_CHAINS: Final = {
    "cash": (("Касса", "cash_order"), ("Авансовый отчёт", "")),
    "invoice": (("Безналичные платежи", "payment_order"),),
}
# {step} и {count} подставляет static/memo_route_settings.js.
SETTINGS_MESSAGES: Final = {
    "saved": "Порядок сохранён.",
    "password": "Введите свой пароль.",
    "refused": "Пароль не подошёл.",
    "budget": "Слишком много попыток. Подождите и попробуйте снова.",
    "fill": "У каждого шага нужны название и хотя бы один человек.",
    "twice": "Один человек подписывает один раз — оставьте его на одном шаге подписи.",
    "many": "На шагах подписи — не больше {count} человек.",
    "document": "Номер документа вписывают ровно на одном шаге каждого способа.",
    "not-self": SETTINGS_SELF,
    "own-step": (
        "На шаге, где стоите вы, способ и документ меняет и коллег снимает другой менеджер."
    ),
    "member": "Кто-то из выбранных больше не работает в отеле — обновите страницу.",
    "in-use": "На шаге «{step}» ждут записки: {count}. Сначала их надо исполнить.",
    "invalid": "Проверьте шаги: названия, людей и номер документа.",
    "failed": "Не сохранилось — проверьте связь и попробуйте ещё раз.",
}
