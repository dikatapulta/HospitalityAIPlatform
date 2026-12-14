"""Тексты «На ознакомление» (spec 0077 §13, #1371): черновик, карточка, пуш, печать и реестр
архива. Основатель видел их на макете — тело #1371; остальные — запись founder-review PR #1375.

Отдельно от `memos_texts.py` только по размеру файла (R-3): правило «надписи записок — из
одного места» то же, экраны и пуши берут эти тексты отсюда.
"""

from __future__ import annotations

from typing import Final

from hospitality.modules.memos import api as memos_api

# Черновик (§13.1): два блока. «На подпись» при включённом ознакомлении заменяет «Получатели».
SIGN_BLOCK: Final = "На подпись"
ACK_BLOCK: Final = "На ознакомление"
# Бейдж блока — сколько человек получат запись; {count} подставляет static/memos.js.
ACK_COUNT: Final = "без подписи · {count}"
ACK_HINT: Final = (
    "Любые сотрудники. Получат запись, когда все подпишут, и нажмут «Ознакомлен(а)». "
    "Без подписантов — сразу."
)
WHOLE_SERVICE: Final = "Вся служба:"
# Выбор людей — тот же поиск, что у получателей (#1368, static/memo_people_search.js).
ACK_PICKER: Final = {
    "pick": "Выберите сотрудников",
    "picked": "Выбрано: {count}",
    "remove": "Убрать",
    "search": "Должность или имя — все сотрудники",
    "all": "Все сотрудники отеля",
    "found": "Нашли: {count} — отметьте нужных",
    "none": "Никого не нашли",
    "none_hint": "Попробуйте часть слова: «горнич», «прием», «повар».",
}
SEND_TO_ACK: Final = "Отправить на ознакомление"
TOO_MANY: Final = f"На ознакомление — не больше {memos_api.MAX_ACKNOWLEDGERS} человек."

# Карточка (§13.4–13.5).
SHEET_TITLE: Final = "Лист ознакомления · {done} из {total}"
BEFORE_ISSUE: Final = "На ознакомление после подписи · {total}"
ACKED: Final = "✓ {when}"
OPENED: Final = "открыл, не отметил"
NOT_OPENED: Final = "не открывал"
REMIND: Final = "Напомнить {count}"
REMINDED: Final = "Напомнили в {time} — снова можно через час"
READER_HINT: Final = (
    "Подписывать не нужно — только отметить, что вы прочитали. Отметка подтверждается так же, "
    "как подпись: лицом, отпечатком или паролем."
)
ACK_BUTTON: Final = "Ознакомлен(а)"
READER_DONE: Final = "Вы ознакомились {when}"

# Пуш (§13.3): номер, не заголовок — пуш видно на заблокированном экране (§9).
PUSH_ACK: Final = "Вам на ознакомление: {number}"

# Печатный лист и архив (§13.6); заголовок колонки реестра — `memos_texts.ARCHIVE_COLUMNS`.
PRINT_TITLE: Final = "ЛИСТ ОЗНАКОМЛЕНИЯ"
PRINT_ACKED: Final = "Ознакомлен(а) {when}"
PRINT_NOT_ACKED: Final = "не отметил(а)"
ARCHIVE_CELL: Final = "{done} из {total}"
