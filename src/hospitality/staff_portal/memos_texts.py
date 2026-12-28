"""Тексты сотруднику на экранах записок (spec 0077 §9; новые — записи founder-review PR #1004,
#1020, #1090 — объяснительные, #1097 — «Оформить» и «Шаблоны записок», #1238 — «Архив», —
#1244 — доказательства в архиве — и #1280 — подпись по этапам). «На ознакомление» (§13) —
`memos_ack_texts.py`.

Один файл на все надписи записок: страница, окно подтверждения (через `data-msg-*`)
и пуши берут их отсюда, а не сочиняют сами.
"""

from __future__ import annotations

from datetime import date
from typing import Final

from hospitality.modules.memos import api as memos_api
from hospitality.platform.staff_confirm import ProofStatus
from hospitality.staff_portal.ai_consent import AiSection, closed_context

STATUS: Final = {
    memos_api.MemoStatus.DRAFT: "Черновик",
    memos_api.MemoStatus.SIGNING: "На подписи",
    memos_api.MemoStatus.QUESTION: "Вопрос автору",
    # У записки `submitted` не бывает (§3); у объяснительной — «Подана» (`EXPLANATION_STATUS`).
    memos_api.MemoStatus.SUBMITTED: "Подана",
    memos_api.MemoStatus.APPROVED: "Согласовано",
    memos_api.MemoStatus.REJECTED: "Отказ",
    memos_api.MemoStatus.RETURNED: "На переделку",
    memos_api.MemoStatus.WITHDRAWN: "Отозвана",
    # Без подписантов — сразу на ознакомление (§13.3): не решение, «Согласовано» было бы неправдой.
    memos_api.MemoStatus.ISSUED: "Направлена на ознакомление",
    # Записке о возврате депозита поручена доработка (spec 0095 §5, §8); экраны — PR 4 серии.
    memos_api.MemoStatus.REVISING: "На доработке",
}
SIGNING_AT: Final = "На подписи — этап {stage}"
STAGE: Final = "Этап {stage}"
ROLE: Final = {
    memos_api.SignatureRole.AUTHOR: "Автор",
    memos_api.SignatureRole.SIGNER: "Получатель",
}
EMPTY: Final = {
    memos_api.MemoBox.WAITING: "Сейчас ничего не ждёт вашей подписи или ответа.",
    memos_api.MemoBox.MINE: "Вы ещё не писали записок.",
    memos_api.MemoBox.ALL: "Записок с вашим участием пока нет.",
}

# Ход записки (§9, #1278): ответ строки получателя.
SENT: Final = "Отправил(а)"
SIGNED: Final = "Подписал(а)"
RETURNED: Final = "Вернул(а) на переделку"
REJECTED: Final = "Отказал(а)"
WAITING: Final = "Ждём подписи"
NOT_YET: Final = "Ещё не дошла"
CLOSED_BEFORE: Final = "Не подписывал(а) — записка закрыта раньше"
# Путь подписей шагами над текстом (#1683, `memos_path`): своя очередь — своими словами.
PATH_TITLE: Final = "Путь подписей"
WAITING_YOU: Final = "Ждём вашей подписи"
WAITING_YOUR_DECISION: Final = "Ждём вашего решения"
# Правая половина реестра, пока записка не выбрана (#1683).
PICK_TITLE: Final = "Выберите записку слева"
PICK_HINT: Final = "Здесь откроются её текст, путь подписей и кнопки."
# Скрепка в строке реестра (#1879): на экране — значок и число, чтецу экрана — словами.
LIST_FILES: Final = "Вложений: {count}"
# Вопросы к записке — окошко-чат рядом с ней; в саму записку, печать и архив не входят
# (слово основателя 03.12, PR #1280).
CHAT_TITLE: Final = "Вопросы к записке"
CHAT_HINT: Final = "Переписка рядом с запиской: в саму записку и на печать она не попадает."
QUESTION_LINE: Final = "Вопрос — {name}, {when}"
ANSWER_LINE: Final = "Ответ — {name}, {when}"
# Лист подписей (§9, §4): способ подтверждения; дату и время по поясу отеля добавляет
# `memos.confirmation_line`, на печати они стоят отдельно.
BY_DEVICE: Final = "подтверждено с личного устройства"
BY_PASSWORD: Final = "подтверждено паролем кабинета"  # noqa: S105 — текст экрана, не пароль
BY_DISOWNED: Final = "подтверждено с устройства, которое владелец потом назвал чужим"
BY_RESET_REVOKED: Final = "подтверждено с устройства, которое потом отвязал сброс пароля {day}"
BY_MISMATCH: Final = "подтверждение не сходится с нынешним текстом записки"
PASSWORD_WAS_RESET: Final = "пароль перед этим сбрасывали {day}"  # noqa: S105 — текст экрана, не пароль
KEY_AFTER_RESET: Final = "устройство привязано после сброса пароля {day}"
CONTENT_CHANGED: Final = (
    "Текст записки изменён после отправки — подтверждения ниже относятся к прежнему тексту."
)
# У записки с вложениями хэш содержимого покрывает и файлы (spec 0077 §5.2; запись
# founder-review PR #1377 «тексты вложений»).
CONTENT_CHANGED_WITH_FILES: Final = (
    "Текст или вложения записки изменены после отправки — подтверждения ниже относятся "
    "к прежнему содержимому."
)

# Действия на карточке (§9, #1278).
SIGN_REQUEST: Final = "{author} просит подписать записку."
COMMENT_LABEL: Final = "Комментарий — обязателен для «Вопрос», «На переделку» и «Отказ»"
# На телефоне подпись поля спрятана — остаётся слово внутри поля (#1683).
COMMENT_PLACEHOLDER: Final = "Комментарий"
DECISION_HINT_TITLE: Final = "Что делают кнопки"
DECISION_HINT: Final = (
    "„Подписать“ — записка уйдёт на следующий этап, на последнем — согласована. „Вопрос“ — "
    "подождёт ответа автора. „На переделку“ — вернётся автору. „Отказ“ — записка закрыта. "
    "Подпись — согласие с запиской, а не приказ: приказ, распоряжение и график оформляются "
    "как обычно."
)
ACTION_SIGN: Final = "Подписать"
ACTION_QUESTION: Final = "Вопрос"
ACTION_RETURN: Final = "На переделку"
ACTION_REJECT: Final = "Отказ"
QUESTION_ASKED: Final = "{name} задал(а) вопрос:"
ANSWER_LABEL: Final = "Ваш ответ"
ANSWER_BUTTON: Final = "Ответить"
ANSWER_HINT: Final = "Записка ждёт вашего ответа — после него {name} решит снова."
WAITING_ANSWER: Final = "Ждём ответа автора на вопрос."
# Черновик: получатели по этапам (§3.1, #1278), поиск по должности или имени и плашки
# выбранных (#1368). `found` — с {count}, подставляет static/memo_people_search.js.
RECIPIENT_TEXTS: Final = {
    "label": "Кто подписывает",
    "add": "Кто подписывает",
    "title": "Кто подписывает",
    "hint": "Записка пойдёт по этапам: этап 1, затем следующий — когда подпишут все на этапе.",
    "required": "обязательный",
    "required_chip": "обязательно",
    "remove": "Убрать",
    "search": "Должность или имя",
    "found": "Нашли: {count} — отметьте нужных",
    "none": "Никого не нашли",
    "none_hint": "Попробуйте часть слова: «фин», «бух», «зам», «прием».",
}
# Кнопки и окна выбора людей (#1786, templates/_memo_picker.html): склонение и счёт — в
# static/memo_picker.js, {count} — сколько человек, {people} — «11 человек».
PICKER_WORDS: Final = {
    "one": "{count} человек",
    "few": "{count} человека",
    "many": "{count} человек",
    "change": "Изменить",
    "done": "Готово",
    "done_count": "Готово · {people}",
}
NO_STAGES: Final = (
    "Этапы подписи ещё не настроены — попросите менеджера проставить их в «Сотрудниках»."
)
WITHDRAW: Final = "Отозвать"
WITHDRAW_CONFIRM: Final = "Отозвать записку? Номер останется занятым, подписи больше не собираются."
# У черновика нет ни номера, ни подписей (запись founder-review PR #1423).
WITHDRAW_DRAFT_CONFIRM: Final = "Отозвать черновик? Записка не уйдёт получателям."
SENT_WORD: Final = "отправлена"
SEND_TO_SIGNERS: Final = "Отправить на подпись"
TEMPLATE_CONFIRM: Final = "Заменить текст шаблоном?"
FREE_FORM: Final = "Свободная форма"

# «Оформить» в черновике (§7, §9; запись founder-review PR #1097).
FORMAT_BUTTON: Final = "Оформить"
FORMAT_BUSY: Final = "Оформляю…"
FORMAT_HINT: Final = "Оформить — ИИ поправит стиль и ошибки и ничего не добавит от себя."
FORMAT_RESULT: Final = "Так оформил ИИ — проверьте"
FORMAT_ACCEPT: Final = "Принять"
FORMAT_UNDO: Final = "Вернуть мой текст"
# Отказы «Оформить» для JS (`data-msg-*`): по коду ошибки шлюза, пустое поле — до запроса.
FORMAT_MESSAGES: Final = {
    "empty": "Сначала напишите текст — ИИ его оформит.",
    "budget": "На сегодня оформлений больше нет. Оформите текст сами или попробуйте завтра.",
    "incomplete": "ИИ не смог оформить текст целиком. Сократите его или оформите сами.",
    "unavailable": "ИИ сейчас не отвечает. Попробуйте через минуту или оформите текст сами.",
    # Отказ кабинета, а не ИИ (#1700): сессия истекла — словами остальных разделов; отметку
    # согласия сняли, пока страница открыта, — текстом закрытого раздела (spec 0082 §3).
    "session": "Сессия истекла — войдите заново.",
    "consent": closed_context(AiSection.MEMO_FORMAT)["closed_text"],
}

# «Шаблоны записок» — экран менеджера (§7; запись founder-review PR #1097).
TEMPLATES_TAB: Final = "Шаблоны"
TEMPLATES_TITLE: Final = "Шаблоны записок"
TEMPLATES_INTRO: Final = (
    "Шаблон подставляет текст в новую записку — сотрудник дописывает своё. «Свободная форма» "
    "есть всегда. До {count} шаблонов."
)
TEMPLATES_HINT: Final = (
    "Удалённый шаблон пропадёт из выбора в новых записках. Уже написанные записки не изменятся."
)
TEMPLATE_NAME: Final = "Название"
TEMPLATE_BODY: Final = "Текст"
TEMPLATE_ADD: Final = "Добавить шаблон"
TEMPLATE_DELETE: Final = "Удалить"
TEMPLATES_SAVE: Final = "Сохранить"
TEMPLATES_MESSAGES: Final = {
    "saved": "Сохранено.",
    "incomplete": "У каждого шаблона нужны название и текст.",
    "limit": "Не больше {count} шаблонов.",
    "failed": "Не получилось сохранить — обновите страницу и попробуйте ещё раз.",
}

# «Логотип для печати» — карточка менеджера на экране «Шаблоны» (§5.1; запись PR #1232).
LOGO_TITLE: Final = "Логотип для печати"
LOGO_HINT: Final = (
    "Стоит слева вверху печатной записки. Гости его не видят. Без него печатаются знак "
    "из «Вида гостевого чата» и название отеля."
)
LOGO_UPLOAD: Final = "Загрузить"
LOGO_REPLACE: Final = "Заменить"
LOGO_REMOVE: Final = "Убрать"
LOGO_FAILED: Final = "Не получилось сохранить логотип. Попробуйте ещё раз."

# Ответы действий — показывает JS по коду и причине отказа (`data-msg-*`).
MESSAGES: Final = {
    "confirm_title": "Подтвердите, что это вы",
    "confirm_device": "Подтвердить на устройстве",
    "confirm_password": "Ввести пароль кабинета",
    "confirm_failed": "Не получилось подтвердить. Попробуйте ещё раз или введите пароль.",
    "expired": "Окно подтверждения устарело — нажмите кнопку ещё раз.",
    "password": "Пароль не подошёл.",
    "too_many_attempts": "Слишком много попыток. Подождите и попробуйте снова.",
    "no_sample": "Сначала настройте подпись в разделе «Моя подпись».",
    "changed": "Запись уже изменилась — обновите страницу.",
    # Записка о возврате: на экране не последняя редакция (spec 0095 §5, `outdated`).
    "revision_changed": (
        "Пока страница была открыта, записку изменили — появилась новая редакция. "
        "Обновите страницу и прочитайте её перед подтверждением."
    ),
    "comment_required": (
        "Напишите комментарий — без него «Вопрос», «На переделку» и «Отказ» не отправить."
    ),
    "answer_required": "Напишите ответ.",
    "draft_saved": "Черновик сохранён.",
    "fill_title_body": "Заполните заголовок и текст.",
    # Нужен только форме объяснительной без требования (§6).
    "pick_addressee": "Выберите, кому подать объяснительную.",
    "pick_recipients": "Выберите, кому отправить записку.",
    "members_changed": (
        "Кто-то из выбранных больше не работает в отеле или у него сняли этап подписи — "
        "проверьте получателей."
    ),
    "failed": "Не получилось. Попробуйте ещё раз.",
    # Менеджер удалил шаблон, пока черновик был открыт (`unknown_template`, #1700).
    "template_gone": (
        "Этот шаблон удалили, пока черновик был открыт. Выберите другой шаблон или "
        "«Свободную форму»."
    ),
    "archive_busy": "Собираем архив — не закрывайте страницу.",
    "unreadable": "Одна из записок не читается, архив не собран. Напишите в поддержку кабинета.",
    # Новая редакция без изменений (spec 0095 §5, `unchanged`).
    "unchanged": "Вы ничего не изменили в тексте и полях.",
    # Денежная записка или возврат без вложения-основания (§5.2, #1593, `basis_required`).
    "basis_required": (
        "Прикрепите основание — хотя бы один файл: акт сверки, письмо заказчика или акт "
        "о проведённом банкете."
    ),
}

# Пуши (§9): без заголовка записки и без решения — их видно на заблокированном экране.
# Исключение — подписавшим о возврате и отказе (#1871): решение названо, иначе повторная
# просьба подписать непонятна; кто вернул и почему — только в карточке.
PUSH_TITLE: Final = "Служебные записки"
PUSH_SIGN: Final = "Служебная записка ждёт вашей подписи"
PUSH_QUESTION: Final = "По вашей записке задан вопрос"
PUSH_ANSWERED: Final = "Автор ответил на ваш вопрос"
PUSH_DECIDED: Final = "По вашей записке принято решение"
PUSH_SIGNED_CLOSED: Final = {
    memos_api.MemoStatus.RETURNED: "Записку {number}, которую вы подписали, вернули на переделку",
    memos_api.MemoStatus.REJECTED: "Записку {number}, которую вы подписали, отклонили",
}
PUSH_DEMAND: Final = "Вам вручено требование о письменном объяснении — откройте кабинет"
PUSH_DEMAND_CANCELLED: Final = "Требование о письменном объяснении отозвано"
PUSH_EXPLANATION: Final = "Подана объяснительная"
PUSH_KEEPER: Final = "Сменился хранитель архива служебных записок"
PUSH_SUPERADMIN_ARCHIVE: Final = "Суперадмин скачал архив записок за {month}"

# Вид записи (§2, §6): фильтр реестра и шапка печати.
KIND: Final = {
    memos_api.MemoKind.MEMO: "Служебная записка",
    memos_api.MemoKind.EXPLANATION: "Объяснительная",
}

# Поиск и фильтры реестра (§5; новые — запись founder-review PR #1020).
SEARCH_TITLE: Final = "Поиск и фильтры"
SEARCH_HINT: Final = "Ищем только среди записок с вашим участием. По тексту записки поиска нет."
SEARCH_ANY: Final = "Любой"
SEARCH_FOUND: Final = "Найдено: {count}"
SEARCH_EMPTY: Final = "Ничего не нашлось. Измените условия или нажмите «Сбросить»."

# «Ждут меня» по возрасту (§14.2, #1381; запись founder-review PR #1384).
WAITING_ORDER: Final = "Сверху — то, что ждёт вас дольше всех."
WAITING_LABEL: Final = "ждёт {age}"
WAITING_LESS_HOUR: Final = "меньше часа"
WAITING_HOURS: Final = "{hours} ч"
WAITING_DAYS: Final = "{days} {word}"

# Печать (§5, §9; новые — запись founder-review PR #1020).
PRINT_BUTTON: Final = "Печать / сохранить в PDF"
PRINT_HINT: Final = (
    "Чтобы получить PDF, в окне печати выберите «Сохранить как PDF» вместо принтера."
)
# Печатный лист (§5.1; слово основателя 01.12 в #1225 и запись founder-review PR #1232).
PRINT_HEADING: Final = "{kind} № {number}"
PRINT_TO: Final = "Кому"
PRINT_FROM: Final = "От"
PRINT_DATE: Final = "Дата"
PRINT_SUBJECT: Final = "Тема"
PRINT_AUTHOR: Final = {
    memos_api.MemoKind.MEMO: "ИНИЦИАТОР",
    memos_api.MemoKind.EXPLANATION: "АВТОР",
}
PRINT_SIGNERS: Final = "Согласующие"
PRINT_STATUS: Final = "Статус: {status}"
PRINT_FOOTER: Final = (
    "{kind} {number} создана и подписана в электронном виде. Каждая подпись — образец подписи "
    "сотрудника, поставленный после подтверждения личности (личным устройством или паролем "
    "кабинета). Подтверждения — по Положению о служебных записках Отеля; запись не является "
    "электронным документом с ЭЦП. {tail}"
)
PRINT_TAIL: Final = "Распечатано {day}."
# «Приложения» на листе (§5.2): номер, имя, размер и полная сумма — по ней сверяют файл в руках.
PRINT_ATTACHMENTS: Final = "Приложения:"

# «Архив» — вкладка хранителя, файл месяца и строка участнику (spec 0088; запись
# founder-review PR #1238).
ARCHIVE_TAB: Final = "Архив"
ARCHIVE_INTRO: Final = (
    "Отель поручил вам хранить архив служебных записок. Раз в месяц скачайте файл и положите "
    "туда, где сказано в приказе: на сервере он не остаётся."
)
ARCHIVE_CONTENTS: Final = (
    "В файле — все записки отеля, завершённые за месяц, с листами подписей, вложениями и "
    "доказательствами подтверждений, реестр и номера незавершённых. Объяснительных в нём нет. "
    "Распакуйте и откройте «реестр.html» — хватит любого браузера. Как проверить подписи "
    "без кабинета — «как-проверить.html»."
)
# Суперадмину отель архив не поручал: он хранитель по умолчанию (#1358).
ARCHIVE_INTRO_SUPERADMIN: Final = (
    "Архив открыт вам как суперадмину, без назначения отелем. Каждое ваше скачивание "
    "менеджеры отеля видят в «Журнале изменений», а у кого включены уведомления на телефон, — "
    "получают и уведомление."
)
ARCHIVE_SEEN: Final = "Участники записок видят, кто и когда скачал архив."
ARCHIVE_EMPTY: Final = "Закончившихся месяцев с записками пока нет."
ARCHIVE_BUTTON: Final = "Скачать архив"
ARCHIVE_COUNT: Final = "записок: {count}"
ARCHIVE_NOT_YET: Final = "Ещё не скачан."
ARCHIVE_EXPORT: Final = "Скачал(а) {name} — {method}. Записок: {count}."
ARCHIVE_SUM: Final = "Сумма файла (SHA-256): {sha256}"
ARCHIVE_DONE: Final = "Архив скачан. Впишите сумму файла (SHA-256) в отметку о передаче:"
ARCHIVE_MISMATCH: Final = "подтверждение не сходится с этой выгрузкой"
ARCHIVE_LINE: Final = "В архиве отеля за {month}, скачал(а) {name} — {method}"
ARCHIVE_TAIL: Final = "Из архива отеля за {month}."
ARCHIVE_REGISTER: Final = "Архив служебных записок за {month}"
ARCHIVE_BUILT: Final = "Собран {when}, скачал(а) {name}. Записок: {count}. Формат архива: {format}."
ARCHIVE_REGISTER_NOTE: Final = (
    "Записки — внутреннее согласование по Положению о служебных записках Отеля, не электронные "
    "документы с ЭЦП."
)
ARCHIVE_VERIFY_NOTE: Final = (
    "Подпись с устройства привязана к тексту записки, подпись паролем — нет: это запись «пароль "
    "введён тогда-то»."
)
ARCHIVE_VERIFY_LINK: Final = "Как проверить подписи без кабинета"
ARCHIVE_COLUMNS: Final = (
    "Номер",
    "Отправлена",
    "Завершена",
    "Вид",
    "Тема",
    "Автор",
    "Кому",
    "Согласующие",
    "Итог",
    "Ознакомлены",  # «n из m» у выданной записки (spec 0077 §13.6)
    "Исполнение",  # шаги бухгалтерии на день скачивания (spec 0117 §8)
    "Вложения",
    "Текст изменён после отправки",
    "Подтверждения",
)
# Колонка «Подтверждения» (§4.1): чем подтверждено и привязано ли это к тексту.
ARCHIVE_PROOFS: Final = {
    ProofStatus.VERIFIED: "с устройства, сходится",
    ProofStatus.PASSWORD_ONLY: "паролем, к тексту не привязано",
    ProofStatus.DISOWNED: "с устройства, которое владелец потом назвал чужим",
    ProofStatus.MISMATCH: "не сходится",
}
ARCHIVE_CHANGED: Final = "да"
ARCHIVE_TEMPLATE_GONE: Final = "Шаблон удалён"
ARCHIVE_UNFINISHED: Final = "Не завершены на день скачивания"
ARCHIVE_UNFINISHED_EMPTY: Final = "Незавершённых нет."
ARCHIVE_UNFINISHED_COLUMNS: Final = ("Номер", "Отправлена", "Статус")
_MONTHS: Final = (
    "январь",
    "февраль",
    "март",
    "апрель",
    "май",
    "июнь",
    "июль",
    "август",
    "сентябрь",
    "октябрь",
    "ноябрь",
    "декабрь",
)

# Объяснительные (§6, §9; новые — запись founder-review PR #1090).
# Отозвать объяснительную можно только черновиком (§6) — значит, она не подана.
EXPLANATION_STATUS: Final = {
    **STATUS,
    memos_api.MemoStatus.SUBMITTED: "Подана",
    memos_api.MemoStatus.WITHDRAWN: "Не подана",
}
EXPLANATION_SENT: Final = "Подал(а)"
# Слова записки на экранах объяснительной — словами §6 (#1418; founder-review PR #1423).
EXPLANATION_SENT_WORD: Final = "подана"
EXPLANATION_WITHDRAW: Final = "Не подавать"
EXPLANATION_WITHDRAW_CONFIRM: Final = (
    "Не подавать эту объяснительную? Черновик закроется — подать его будет нельзя."
)
NO_ADDRESSEE: Final = "Подать некому: в кабинете нет других старших и менеджеров."
CONTINUE_DRAFT: Final = "Продолжить черновик"
SEND_EXPLANATION: Final = "Подать"
BASED_ON: Final = {
    memos_api.MemoKind.MEMO: "Взамен",
    memos_api.MemoKind.EXPLANATION: "Дополнение к",
}
BY_DEMAND: Final = "По требованию от {day}"
LATE: Final = "Подана после срока — срок был до конца дня {day}."
NO_DEMAND_NOTE: Final = (
    "Для дисциплинарного взыскания нужно письменное требование — эта запись его не заменяет."
)
EXPLANATION_NEW: Final = "Новая объяснительная"
EXPLANATION_DRAFT: Final = "Черновик объяснительной"
SUPPLEMENT_TITLE: Final = "Дополнение к {number}"
# Имя из базы — в именительном падеже, поэтому после двоеточия (ответ диспетчера 12.11).
EXPLANATION_TO: Final = "Объяснительная уйдёт тому, кто затребовал объяснение: {name}."
EXPLANATION_ADDRESSEE: Final = "Кому: {name}"
EXPLANATION_FINAL: Final = "Поданную объяснительную изменить нельзя — можно дополнить."
SUPPLEMENT: Final = "Дополнить"

# Требование объяснения (§6, §9).
DEMAND_TITLE: Final = "Требование объяснения"
DEMAND_NEW: Final = "Затребовать объяснение"
DEMAND_INTRO: Final = (
    "Сначала вручите сотруднику бумажное требование с вашей подписью. Здесь приложите его "
    "фото: сотрудник увидит требование в кабинете, а вы — когда он подтвердил получение."
)
DEMAND_PHOTO_HINT: Final = "Снимите лист целиком, чтобы читались текст и подпись."
DEMAND_SENIOR_HINT: Final = (
    "Старший требует объяснение только у сотрудников своих служб, а у руководства — только "
    "руководство с этапом подписи выше."
)
DEMAND_SEND: Final = "Отправить требование"
DEMAND_STATE: Final = {
    memos_api.DemandState.AWAITING_RECEIPT: "Не получено",
    memos_api.DemandState.OPEN: "Получено, срок до {day}",
    memos_api.DemandState.EXPIRED: "Срок истёк {day}",
    memos_api.DemandState.EXPLAINED: "Объяснение подано",
}
# Сотруднику, у которого требуют (§9; «Откройте требование и» снято — он уже на странице).
DEMAND_TO_RECEIVE: Final = (
    "{boss} требует письменное объяснение. Нажмите „Получил(а)“ — с этого момента у вас "
    "два рабочих дня."
)
DEMAND_OPEN: Final = "Срок — до конца дня {day}. Писать объяснение или нет — ваше право."
DEMAND_EXPIRED_EMPLOYEE: Final = (
    "Срок истёк {day}. Объяснение можно подать и сейчас — с отметкой „после срока“. "
    "Писать или нет — ваше право."
)
# Затребовавшему (§6).
DEMAND_NOT_RECEIVED: Final = "Получение не подтверждено — вручите требование лично."
DEMAND_RECEIVED: Final = "Сотрудник подтвердил получение. Срок — до конца дня {day}."
DEMAND_EXPIRED_BOSS: Final = (
    "Срок истёк {day}. Акт о непредставлении объяснения составляется на бумаге, вне системы."
)
DEMAND_EXPLAINED: Final = "Объяснение подано."
RECEIVED_LINE: Final = "Получение: {method}"
RECEIPT_MISMATCH: Final = "подтверждение не сходится с нынешним требованием"
RECEIVE_BUTTON: Final = "Получил(а)"
# Отзыв до «Получил(а)» (#1201; тексты — основателю через диспетчера 28.11).
CANCEL_DEMAND_BUTTON: Final = "Отозвать требование"
CANCEL_DEMAND_CONFIRM: Final = (
    "Отозвать требование? Оно удалится вместе с фото, у сотрудника пропадёт из «Ждут меня». "
    "Нужно другое — затребуйте заново."
)
WRITE_EXPLANATION: Final = "Написать объяснительную"
EXPLANATION_SUBMITTED: Final = "подана {when}"
EXPLANATION_LATE: Final = "после срока"
DEMAND_MESSAGES: Final = {
    "pick_employee": "Выберите сотрудника.",
    "pick_photo": "Приложите фото требования.",
    "too_large": "Фото больше 5 МБ — сожмите его на телефоне и загрузите снова.",
    "wrong_file": "Такой файл не подходит. Нужна фотография: JPG, PNG или WebP.",
    "storage": "Фото сейчас не сохранить — попробуйте позже.",
    "not_your_service": ("Этот сотрудник не из ваших служб — требование может отправить менеджер."),
    # Отметка «Руководство» (#1394; тексты — показ основателю через диспетчера 10.12).
    "leadership": (
        "Объяснение у этого сотрудника может затребовать только менеджер или руководство "
        "с этапом подписи выше."
    ),
}


def month_text(month: date) -> str:
    """«ноябрь 2026» — месяц архива."""
    return f"{_MONTHS[month.month - 1]} {month.year}"


def status_text(
    kind: memos_api.MemoKind, status: memos_api.MemoStatus, stage: int | None = None
) -> str:
    """Статус по виду; записка на подписи — с этапом (§9, #1278)."""
    if kind is memos_api.MemoKind.EXPLANATION:
        return EXPLANATION_STATUS[status]
    if status is memos_api.MemoStatus.SIGNING and stage is not None:
        return SIGNING_AT.format(stage=stage)
    return STATUS[status]
