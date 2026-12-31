# staff_portal · «Жалобы»

Часть паспорта кабинета персонала (R-4). Раздел [spec 0119](../../../../docs/specs/0119-guest-complaints.md) §3, §7
(#1938, отчёт — #1941): дела о жалобах гостей ведут служба жалоб и менеджер, записать жалобу со слов гостя может любой сотрудник. Само
дело, его правила и право чтения — в модуле [`feedback`](../../modules/feedback/README.md); здесь — экраны. Общее
устройство, вход и безопасность — [README.md](../README.md). Правка раздела обновляет этот файл.

## Состав

| Файл | Что даёт |
| --- | --- |
| `complaint_rights.py` | Кому раздел открыт и его адреса: `section_on` (назначена служба жалоб — и после выключения, ради открытых дел), `recording_on` (жалобы включены), `reader` — личность для домена, `can_read` — меню, главная, сводка. Без импорта `queue`: его зовут очередь и меню |
| `complaints.py` | Контексты страниц: список (`list_context`, 50 на странице), дело (`case_context`), форма (`new_context`); подписи состояния, тяжести, источника и ответа гостя; `require_reader`, `require_recording` — 404 |
| `complaints_pages.py` | `GET …/complaints` (`?tab=closed`, `?page=`), `…/complaints/new`, `…/complaints/report` и `…/report/export` (`?month=ГГГГ-ММ`; непонятный месяц — нынешний, у файла — 404), `…/complaints/qr`, `…/complaints/{id}`, `…/{id}/photos/{file_id}`, `…/{id}/conversation` — лента диалога из дела (при `ENABLE_STAFF_CONVERSATIONS`) |
| `complaints_api.py` | `POST …/api/complaints` — записать: ответ `{number, href}`, `href` — только читателю; `…/{id}/take`, `update` (только изменённые поля), `resolve`, `cancel`, `answer`, `requests` — заявка в службу с привязкой к делу |
| `complaint_report.py` | Вкладка «Отчёт»: месяц из адреса (`parse_month`), его границы по поясу отеля и числа домена (`load_month`), контекст страницы — цифры, повторы, разбивки по службам и причинам |
| `complaint_report_file.py` | «Скачать Excel»: лист «Отчёт» и лист «Жалобы» со списком дел; слов гостя, мер, итога и контактов нет |
| `complaint_sheets.py` | «Листы QR» формы без кода (#1940): лист A5 на каждое место `complaints.places`, два на A4; форма выключена — 404. Тексты листа — `channels/web/complaint/texts.py` |
| `complaint_cards.py` | Карточка жалобы в очереди и на «Обзоре» (`load_lines`, `with_complaint`): кнопок очереди нет, читателю — «Открыть дело», ресепшену — кого позвать и куда подойти |
| `templates/complaints.html`, `complaint.html`, `complaint_new.html`, `complaint_report.html`, `complaint_sheets.html` | Список, дело, форма, отчёт, листы QR |
| `static/complaints.js` | Форма: ключ отправки — у содержимого, повтор после обрыва связи — то же дело; ERR-COMPLAINT-006 запирает поля и оставляет кнопку. Дело: пустые меры и итог не уходят, действие рядом с несохранённой формой просит сначала сохранить |
| `static/complaints.css` | Раскладка страниц и листа QR (печать — классы `.slips` из `checkin.css`); поля, метки и кнопки — общие |

**Право** держит домен: каждое чтение и действие несёт `by`, чужому — 404 ERR-COMPLAINT-002, как у несуществующего дела.
Новый экран с делом зовёт функции `feedback` с `complaint_rights.reader(staff)`, а не читает таблицу. Слова гостя, меры и
итог — ни в лог, ни в ответ «Записать»; открытие дела и фото — строки `staff.complaint_opened` и
`staff.complaint_photo_read` с id, выгрузка отчёта — `staff.complaint_report_exported` с месяцем и числом дел.

В деле, кроме привязанных заявок, — «Другие заявки гостя»: заявки того же диалога, которые с жалобой не связаны (#1939).
Диалог, где жалуются на сотрудника или на ресепшен, закрывает ресепшену `conversations.py`
([requests.md](requests.md)).

Тесты — `tests/test_complaints.py` (права, форма), `test_complaint_case.py` (дело), `test_complaint_sheets.py` (листы QR), `test_complaint_report.py` (отчёт и
Excel), `test_complaint_cards.py` (очередь, «Обзор», сводка), `test_complaint_dialogs.py` («Диалоги» и другие заявки),
отель для них — `complaint_desk.py`; в браузере — `tests/browser/test_complaints.py` (360 px и компьютер).
