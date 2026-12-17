"""Тексты экранов шаблона «Возврат депозита за банкет» (spec 0095 §8; PR 4а серии #1397).

Вариант окна по спеке — запись `docs/founder-review/2026-12-10-pr1403-deposit-refund-template.md`;
новые сверх спеки — `docs/founder-review/2026-12-11-pr1413-deposit-screens.md`. Общие тексты
записок — `memos_texts.py`.
"""

from __future__ import annotations

from typing import Final

from hospitality.modules.memos import api as memos_api

Decision = memos_api.DepositDecision

# Шаги в коде модуля (spec 0095 §2): номер строки листа → название.
STEP_NAMES: Final = {1: "Проверка", 2: "Решение", 3: "На исполнение"}
STEP_TITLE: Final = "Шаг {stage}. {name}"
STATUS_AT_STEP: Final = "На шаге «{name}»"
STATUS_APPROVED: Final = "Принята к исполнению"
DECIDED: Final = "Решил(а)"
EXECUTED: Final = "Принял(а) к исполнению"

# Черновик (§8).
EVENT_DATE: Final = "Дата мероприятия"
CANCEL_DATE: Final = "Дата отмены"
PREPAYMENT: Final = "Сумма предоплаты, ₸"
PREPAYMENT_SHORT: Final = "Сумма предоплаты"
NO_CARD: Final = "Номер и данные карты заказчика сюда не пишите."
ROUTE: Final = "Порядок подписи задан шаблоном: {steps}"
ROUTE_STEP: Final = "{stage}. {name} — {people}"
FILL_FIELDS: Final = "Укажите дату мероприятия, дату отмены и сумму предоплаты."
CALC_RULE: Final = (
    "По инструкции отеля: отмена за {days} дн. до мероприятия — удержать {percent} % "
    "({retained}), вернуть {refund}"
)
CALC_NONE: Final = (
    "По инструкции отеля: отмена за {days} дн. до мероприятия — без удержания, вернуть {refund}"
)

# Карточка: ГМ и исполнитель (§8).
DECIDE_REQUEST: Final = "{author} просит решения по возврату депозита."
DECISION_LABELS: Final = {
    Decision.BY_RULES: "По инструкции: удержать {percent} % — {retained}, вернуть {refund}",
    Decision.NO_RETENTION: "Без удержания — вернуть всё",
    Decision.OTHER: "Другое",
}
DECIDE: Final = "Решить"
DECIDE_HINT: Final = (
    "Решение войдёт в записку: его увидят бухгалтерия, лист подписей и печать. Деньги "
    "программа не двигает."
)
REJECT_HINT: Final = "Отказ — записка закрыта и на исполнение не идёт."
OTHER_HINT: Final = "Для «Другое» напишите, сколько удержать и сколько вернуть."
PICK_DECISION: Final = "Выберите вариант решения."
EXECUTE: Final = "Принять к исполнению"
DECISION_LINE: Final = "Решение: {decision} — {who}, {when}"

# Печать и блок решения (§6, §8).
DECISION_TITLE: Final = "РЕШЕНИЕ"
DECISION_KIND: Final = "Решение"
DECISION_SHORT: Final = {
    Decision.BY_RULES: "По инструкции",
    Decision.NO_RETENTION: "Без удержания",
    Decision.OTHER: "Другое",
}
RETAIN: Final = "Удержать"
REFUND: Final = "Вернуть"
IN_COMMENT: Final = "в комментарии"
COMMENT: Final = "Комментарий"
DECIDED_BY: Final = "Решил(а)"
CALC_TITLE: Final = "Расчёт по инструкции отеля"
DAYS: Final = "Дней от отмены до мероприятия"
RULE: Final = "Правило"
RULE_TEXT: Final = "отмена за {within} дн. и меньше — удержать {percent} %"
RULE_NONE: Final = "раньше всех сроков — без удержания"
PAPER_SIGNS: Final = (
    "Подписи на бумаге — основание выплаты (п. 4.2 Положения о служебных записках):"
)
PAPER_LINE: Final = "________"

# Пуш шага «Решение» (§8): номер, без заголовка — spec 0077 §9.
PUSH_DECIDE: Final = "Служебная записка ждёт вашего решения"

# «Шаблоны записок», менеджер (§8).
SETTINGS_TITLE: Final = "Возврат депозита за банкет"
SETTINGS_INTRO: Final = (
    "Записка идёт по шагам: проверка, решение, на исполнение — а не по этапам подписи. "
    "Удержание программа считает по правилам ниже как вариант для руководителя; деньги она "
    "не двигает."
)
SETTINGS_NAME: Final = "Название"
SETTINGS_BODY: Final = "Заготовка текста"
TIER_LINE: Final = "Отмена за {days} дн. и меньше до мероприятия — удержать {percent} %"
TIER_DAYS: Final = "Дней до мероприятия"
TIER_PERCENT: Final = "Удержать, %"
TIER_ADD: Final = "Добавить правило"
TIER_DELETE: Final = "Убрать"
TIERS_TAIL: Final = "Отмена раньше всех сроков — без удержания."
STEP_CHECK: Final = "Проверка"
STEP_DECIDE: Final = "Решение — один человек"
STEP_EXECUTE: Final = "На исполнение"
STEPS_HINT: Final = "Один человек может стоять на двух шагах."
PICKER: Final = {"pick": "Выберите сотрудников", "all": "Все действующие сотрудники отеля"}
NOT_READY: Final = "Без правила и людей на всех шагах шаблона нет в черновике."
SETTINGS_SAVE: Final = "Сохранить шаблон"
# Пароль того, кто сохраняет (sec#44; тексты — запись founder-review PR #1625, по образцу #1444).
SETTINGS_CONFIRM_LABEL: Final = "Ваш пароль"
SETTINGS_CONFIRM_HINT: Final = (
    "Шаблон решает, кто проверяет, решает и исполняет возврат депозита. Подтвердите своим "
    "паролем, что это делаете вы."
)
SETTINGS_MESSAGES: Final = {
    "saved": "Шаблон сохранён.",
    # Тексты пароля — те же, что у «Сотрудников» (`static/team_common.js`).
    "password": "Введите свой пароль.",
    "refused": "Пароль не подошёл.",
    "budget": "Слишком много попыток. Подождите и попробуйте снова.",
    "fill": "Заполните название и заготовку текста.",
    "people": "Укажите людей на всех шагах: проверка, решение (один человек), на исполнение.",
    "tiers": ("Сроки в правилах не должны повторяться, а ближе к мероприятию процент — не меньше."),
    "failed": "Не сохранилось — проверьте связь и попробуйте ещё раз.",
}
