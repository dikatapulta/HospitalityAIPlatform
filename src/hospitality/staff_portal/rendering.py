"""Рендеринг страниц кабинета — Jinja2 из файлов пакета (spec 0033 §4, ADR-014).

Шаблоны — `templates/` (общий каркас `layout.html`, страницы наследуют его),
статика — `static/` (мобильный CSS-канон кабинета и ванильный JS страниц).
Автоэкранирование включено — имена гостей/отелей/сотрудников попадают в HTML
безопасно.

Статика читается один раз при импорте и отдаётся из памяти (`router.py`);
версия — хэш содержимого в query-параметре ссылки из шаблона: браузер кэширует
файл надолго, а любое его изменение меняет URL. JS — отдельный файл, не
inline-`<script>`: CSP кабинета `default-src 'self'` inline-скрипты запрещает
(рекомендация ревью PR #153).

Новый файл статики — одна строка в `_STATIC_FILES`: отдачу и кэш-бастинг он
получает автоматически, отдельного маршрута заводить не нужно (PR F).
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from jinja2 import Environment, FileSystemLoader, select_autoescape

_PACKAGE_DIR: Final = Path(__file__).resolve().parent

_CSS: Final = "text/css; charset=utf-8"
_JS: Final = "text/javascript; charset=utf-8"
# Шрифт кабинета — Onest (#1682), лицензия OFL — static/onest-OFL.txt: свои файлы, а не
# Google Fonts — CSP `default-src 'self'` чужие шрифты не пускает, и Google не узнаёт
# о каждом открытии кабинета.
_FONT: Final = "font/woff2"
# Иконки и манифест веб-приложения на экране «Домой» (spec 0050 §3).
_PNG: Final = "image/png"
_SVG: Final = "image/svg+xml"
# Стоковые фото демо «Забытые вещи» (#794).
_WEBP: Final = "image/webp"
_MANIFEST: Final = "application/manifest+json"
# Шаблон списка гостей группы «Скачать шаблон» (spec 0098 §6).
_XLSX: Final = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_BINARY_TYPES: Final = frozenset({_FONT, _PNG, _WEBP, _XLSX})

# Единственный список статики кабинета: файл, MIME-тип, имя переменной шаблона
# с версией для кэш-бастинга (`href=…?v={{ styles_version }}`).
_STATIC_FILES: Final[tuple[tuple[str, str, str], ...]] = (
    # Тема кабинета (#635): шрифт, палитра светлой и тёмной темы, шкала — первым.
    ("theme.css", _CSS, "theme_css_version"),
    ("styles.css", _CSS, "styles_version"),
    ("queue.js", _JS, "queue_js_version"),
    # Просмотр фото и документа поверх страницы (#1782): записки, требования, заявки.
    ("file_viewer.css", _CSS, "file_viewer_css_version"),
    ("file_viewer.js", _JS, "file_viewer_js_version"),
    # Действия пути номера (spec 0046 §5): общие для «Выездов и уборки» и «Номеров».
    ("turnover_actions.js", _JS, "turnover_actions_js_version"),
    ("turnovers.js", _JS, "turnovers_js_version"),
    # Доска «Номера» (spec 0061 §4): клетки, фильтры, панель номера, поллинг.
    ("room_board.css", _CSS, "room_board_css_version"),
    ("room_board.js", _JS, "room_board_js_version"),
    ("floors.js", _JS, "floors_js_version"),
    # «Выезды и уборка» и «Этажи» (кабинет v3, #639): раскладка двух страниц.
    ("housekeeping.css", _CSS, "housekeeping_css_version"),
    ("act_requests.js", _JS, "act_requests_js_version"),
    ("act_requests.css", _CSS, "act_requests_css_version"),
    # Черновик АВР на той же странице (spec 0086 §4): форма, строки, «Итого».
    ("work_completion_acts.js", _JS, "work_completion_acts_js_version"),
    # Панель «Товары и меню» (spec 0038 §6 PR 4): своя раскладка и скрипт.
    ("catalog.css", _CSS, "catalog_css_version"),
    ("catalog.js", _JS, "catalog_js_version"),
    # Поле «Фото» формы товара (PR 7): выбор, предпросмотр, загрузка.
    ("catalog_photo.js", _JS, "catalog_photo_js_version"),
    # «Наставник» (spec 0048 §10 PR 4): чат с потоком, кодекс и статистика.
    ("mentor.css", _CSS, "mentor_css_version"),
    ("mentor_chat.js", _JS, "mentor_chat_js_version"),
    ("mentor_exam.js", _JS, "mentor_exam_js_version"),
    ("mentor_results.js", _JS, "mentor_results_js_version"),
    # «Урок дня» (spec 0114 §6): правило над вопросом, «Начать» и «Дальше».
    ("mentor_lesson.js", _JS, "mentor_lesson_js_version"),
    ("mentor_codex.js", _JS, "mentor_codex_js_version"),
    # Вид «Перевод» (spec 0116 §4): «Перевод проверен» и «Снять отметку» по подписанному листу.
    ("mentor_translation.js", _JS, "mentor_translation_js_version"),
    ("mentor_translation.css", _CSS, "mentor_translation_css_version"),
    # «Неточность в статье» (spec 0072 §6): кнопка у статьи «Кодекса» и под проверкой ответа.
    ("mentor_flags.js", _JS, "mentor_flags_js_version"),
    # «Русский · Қазақша» (spec 0116 §5): язык занятия на «Тренировке», «Уроке дня», «Кодексе».
    ("mentor_language.js", _JS, "mentor_language_js_version"),
    # Голос «Тренировки» и «Кодекса» (spec 0110 §5): «Ответить голосом», «Прослушать».
    ("mentor_voice.js", _JS, "mentor_voice_js_version"),
    # Welcome-тренинг (spec 0118 §11): экраны новичка, ход шага и «Проверь себя».
    ("welcome.css", _CSS, "welcome_css_version"),
    ("welcome.js", _JS, "welcome_js_version"),
    ("welcome_test.js", _JS, "welcome_test_js_version"),
    # Экраны менеджера и старшего (spec 0118 §13): новички, дела, курс, люди, перевод.
    ("welcome_manage.css", _CSS, "welcome_manage_css_version"),
    ("welcome_manage.js", _JS, "welcome_manage_js_version"),
    ("ideas.js", _JS, "ideas_js_version"),
    # «Служебные записки» (spec 0077 §4): ключ устройства, «Моя подпись», плашка о привязке.
    ("passkey.js", _JS, "passkey_js_version"),
    # Снимок подписи (spec 0077 §4.1): поиск и очистка чернил, экран рамки — до memo_signature.js.
    ("memo_signature_ink.js", _JS, "memo_signature_ink_js_version"),
    ("memo_signature_photo.js", _JS, "memo_signature_photo_js_version"),
    ("memo_signature.js", _JS, "memo_signature_js_version"),
    ("memo_confirm.js", _JS, "memo_confirm_js_version"),
    # Поиск получателя по должности или имени и плашки выбранных (#1368) — до memos.js.
    ("memo_people_search.js", _JS, "memo_people_search_js_version"),
    # Окна «Кто подписывает» и «На ознакомление» черновика (#1786) — до memos.js.
    ("memo_picker.js", _JS, "memo_picker_js_version"),
    ("memos.js", _JS, "memos_js_version"),
    # Вложения черновика записки (spec 0077 §5.2): «Прикрепить файл», «Убрать» — после memos.js.
    ("memo_attachments.js", _JS, "memo_attachments_js_version"),
    ("memo_format.js", _JS, "memo_format_js_version"),
    ("memo_templates.js", _JS, "memo_templates_js_version"),
    # «Возврат депозита» (spec 0095 §8): настройка шаблона менеджером, поля черновика и «Решить».
    ("memo_deposit_settings.js", _JS, "memo_deposit_settings_js_version"),
    ("memo_deposit.js", _JS, "memo_deposit_js_version"),
    # Денежная записка с порядком (spec 0117): «Как платить» и «Исполнено», «Порядки подписи».
    ("memo_execution.js", _JS, "memo_execution_js_version"),
    ("memo_payout.js", _JS, "memo_payout_js_version"),
    ("memo_route_settings.js", _JS, "memo_route_settings_js_version"),
    # Банкет (spec 0117 §6): «Новый банкет» с расчётом, «Стандарты банкетов».
    ("memo_banquet.js", _JS, "memo_banquet_js_version"),
    # Доработка записки (spec 0095 §5, §5.2): файлы правки, правка и поручение, кто утверждает.
    ("memo_revision_files.js", _JS, "memo_revision_files_js_version"),
    ("memo_revision.js", _JS, "memo_revision_js_version"),
    ("memo_approvers.js", _JS, "memo_approvers_js_version"),
    ("memo_archive.js", _JS, "memo_archive_js_version"),
    ("passkey_notice.js", _JS, "passkey_notice_js_version"),
    ("guest_undelivered.js", _JS, "guest_undelivered_js_version"),
    # Печать в приложении iPhone со значка «Домой» (#1927): подсказка вместо кнопок печати.
    ("print_hint.js", _JS, "print_hint_js_version"),
    ("memos.css", _CSS, "memos_css_version"),
    ("memo_desk.css", _CSS, "memo_desk_css_version"),
    # Печатный лист записки и логотип на нём (spec 0077 §5.1).
    ("memo_print.css", _CSS, "memo_print_css_version"),
    # Листы приложений за запиской (§5.2, #1879) — отдельно: memo_print.css едет и в архив месяца.
    ("memo_print_files.css", _CSS, "memo_print_files_css_version"),
    # Сами листы — одни у печати и окна просмотра карточки (#1907): до memo_print_files.js
    # и file_viewer.js.
    ("memo_file_sheets.js", _JS, "memo_file_sheets_js_version"),
    # Word и Excel в окне просмотра (#1911) — после листов.
    ("memo_file_office.js", _JS, "memo_file_office_js_version"),
    ("memo_file_office.css", _CSS, "memo_file_office_css_version"),
    ("memo_print_files.js", _JS, "memo_print_files_js_version"),
    ("memo_logo.js", _JS, "memo_logo_js_version"),
    # Знак отеля в кабинете и иконка приложения (spec 0115 §5): карточка экрана «Шаблоны».
    ("cabinet_mark.js", _JS, "cabinet_mark_js_version"),
    ("checkin.js", _JS, "checkin_js_version"),
    # Страница заселения (кабинет v3, #641): форма, панели и карточка комнаты.
    ("checkin.css", _CSS, "checkin_css_version"),
    # Листки по броням (spec 0101 §5): страница сама открывает печать.
    ("arrival_slips.js", _JS, "arrival_slips_js_version"),
    # Карточка «Анкета до заезда» (spec 0104 §5): показ данных документа и действия.
    ("prearrival_form.js", _JS, "prearrival_form_js_version"),
    # Панель оператора, шаг «Менеджер» (spec 0097 §4 п. 5): «Поделиться» и «Скопировать».
    ("operator_invite.js", _JS, "operator_invite_js_version"),
    # «Сотрудники»: общее приглашения по одному и списком (spec 0072 §4) — первым.
    ("team_common.js", _JS, "team_common_js_version"),
    ("team_unsaved.js", _JS, "team_unsaved_js_version"),
    ("team_list.js", _JS, "team_list_js_version"),
    ("team.js", _JS, "team_js_version"),
    ("team_batch.js", _JS, "team_batch_js_version"),
    ("team.css", _CSS, "team_css_version"),
    ("new_request.js", _JS, "new_request_js_version"),
    # Очередь заявок и страница «Новая заявка» (кабинет v3, #638): строки, вкладки, поиск.
    ("queue.css", _CSS, "queue_css_version"),
    # «Жалобы» (spec 0119 §7, #1938): список, дело и «Записать жалобу».
    ("complaints.css", _CSS, "complaints_css_version"),
    ("complaints.js", _JS, "complaints_js_version"),
    ("knowledge.js", _JS, "knowledge_js_version"),
    # «Табель» (spec 0096 §6): работники, номера терминала, графики.
    ("timesheet.css", _CSS, "timesheet_css_version"),
    ("timesheet.js", _JS, "timesheet_js_version"),
    # Месяц табеля (#1477): карточка дня, «Исправить день», закрытие и открытие месяца.
    ("timesheet_month.js", _JS, "timesheet_month_js_version"),
    # «Бюджеты» (spec 0093 §8): сводка, подразделение, справочники, лимит и перенос.
    ("budgets.css", _CSS, "budgets_css_version"),
    ("budgets.js", _JS, "budgets_js_version"),
    # Форма закупки и полоса бюджета в карточке записки (spec 0093 §8).
    ("budget_purchase.css", _CSS, "budget_purchase_css_version"),
    ("budget_purchase.js", _JS, "budget_purchase_js_version"),
    # «Продажи» (spec 0098 §4, #1513): запросы, карточки, клиенты.
    ("sales.css", _CSS, "sales_css_version"),
    ("sales.js", _JS, "sales_js_version"),
    # «Предложить ответ» в карточке запроса (spec 0098 §7, #1517) — после sales.js.
    ("sales_draft.js", _JS, "sales_draft_js_version"),
    # «Ответы на отзывы» (spec 0111 §4, #1658): черновик и вкладка «Настройки».
    ("reviews.css", _CSS, "reviews_css_version"),
    ("reviews.js", _JS, "reviews_js_version"),
    ("review_settings.js", _JS, "review_settings_js_version"),
    # Шапка шаблона — `sales_api.TEMPLATE_HEADERS`; сверяет тест `test_sales_group_pages.py`.
    ("sales-rooming-template.xlsx", _XLSX, "sales_rooming_template_version"),
    # «Вид гостевого чата» (spec 0066 §6): варианты, предпросмотр, загрузка знака.
    ("chat_look.css", _CSS, "chat_look_css_version"),
    ("chat_look.js", _JS, "chat_look_js_version"),
    # «Разделы отеля» (spec 0087 §6): галочки набора, только суперадмин.
    ("hotel_sections.css", _CSS, "hotel_sections_css_version"),
    ("hotel_sections.js", _JS, "hotel_sections_js_version"),
    ("demo_handover.css", _CSS, "demo_handover_css_version"),
    ("demo_handover.js", _JS, "demo_handover_js_version"),
    ("demo_handover_board.css", _CSS, "demo_handover_board_css_version"),
    ("demo_handover_board.js", _JS, "demo_handover_board_js_version"),
    # Касса модуля передачи смены (spec 0103 §4, #1561): свои поля и ячейки поверх листа.
    ("handover.css", _CSS, "handover_css_version"),
    ("handover.js", _JS, "handover_js_version"),
    # Подписи смены в своей сессии (spec 0103 §6, #1564): вкладка «Подписи».
    ("handover_signatures.js", _JS, "handover_signatures_js_version"),
    # Подтверждение коллеги паролем на общем экране (spec 0103 §6, #1565): «Касса» и «Хвосты».
    ("colleague_confirm.js", _JS, "colleague_confirm_js_version"),
    # Хвосты передачи смены (spec 0103 §5, #1562): запись, правка, закрытие с исходом.
    ("handover_tails.css", _CSS, "handover_tails_css_version"),
    ("handover_tails.js", _JS, "handover_tails_js_version"),
    # Листы печати передачи смены (spec 0103 §8, #1563): своя именованная страница.
    ("handover_print.css", _CSS, "handover_print_css_version"),
    ("handover_print.js", _JS, "handover_print_js_version"),
    # Демо «Забытые вещи» (#604): поиск, форма и выдача — только в браузере.
    ("demo_lost_found.css", _CSS, "demo_lost_found_css_version"),
    ("demo_lost_found.js", _JS, "demo_lost_found_js_version"),
    # Фото выдуманных находок (#794): стоковые, источники — demo_lost_found_SOURCES.md;
    # адрес с версией собирает demo_lost_found._photo_url.
    ("demo_lost_found_charger.webp", _WEBP, "demo_lost_found_charger_version"),
    ("demo_lost_found_headphones.webp", _WEBP, "demo_lost_found_headphones_version"),
    ("demo_lost_found_glasses.webp", _WEBP, "demo_lost_found_glasses_version"),
    ("demo_lost_found_toy.webp", _WEBP, "demo_lost_found_toy_version"),
    ("demo_lost_found_watch.webp", _WEBP, "demo_lost_found_watch_version"),
    ("demo_lost_found_scarf.webp", _WEBP, "demo_lost_found_scarf_version"),
    ("demo_lost_found_umbrella.webp", _WEBP, "demo_lost_found_umbrella_version"),
    ("demo_lost_found_book.webp", _WEBP, "demo_lost_found_book_version"),
    ("demo_lost_found_cosmetics.webp", _WEBP, "demo_lost_found_cosmetics_version"),
    ("demo_lost_found_thermos.webp", _WEBP, "demo_lost_found_thermos_version"),
    # Образец «Продажи» (#1259): раскладка блоков страницы на выдуманных данных.
    # «Тестовые данные» (#740): кнопка демо-картины на staging демо-отеля.
    ("demo_data.js", _JS, "demo_data_js_version"),
    # «3D-витрина» (spec 0069 §2.2): загрузка сцены и страница посетителя — менеджеру;
    # просмотрщик и панель — статика канала `/showroom/static`.
    ("showroom_admin.js", _JS, "showroom_admin_js_version"),
    # «Диалоги» (spec 0067, #767): список веб-диалогов и лента гостя с ботом.
    ("conversations.css", _CSS, "conversations_css_version"),
    # «Отчёт» (spec 0083 §2.4): лист для печати и кнопка печати браузера.
    ("report.css", _CSS, "report_css_version"),
    ("report.js", _JS, "report_js_version"),
    # «Журнал изменений» (#1684): полоса дней и плотная таблица — запись в строку.
    ("changes.css", _CSS, "changes_css_version"),
    ("signal.js", _JS, "signal_js_version"),
    # Веб-пуш (spec 0050): кнопка и подписка телефона; service worker отдаёт
    # свой маршрут `/staff/sw.js` — его область обязана покрывать весь `/staff/`.
    ("push.js", _JS, "push_js_version"),
    ("sw.js", _JS, "sw_js_version"),
    # Общие манифест и иконки (рисунок — icon-source.svg): отель со своим знаком получает
    # свои (`cabinet_mark.py`, spec 0115). Ссылкам манифеста на иконки версию ставит
    # `_with_versions`: новая картинка — в тот же файл.
    ("manifest.webmanifest", _MANIFEST, "manifest_version"),
    ("icon-192.png", _PNG, "icon_192_version"),
    ("icon-512.png", _PNG, "icon_512_version"),
    ("apple-touch-icon.png", _PNG, "apple_touch_icon_version"),
    ("badge-96.png", _PNG, "badge_96_version"),
    ("home.css", _CSS, "home_css_version"),
    # Главная v3 (#635, PR 2): вкладки «Требует внимания» и «Взять себе».
    ("home.js", _JS, "home_js_version"),
    ("shell.css", _CSS, "shell_css_version"),
    # Каркас v3 (#635): тема до первой отрисовки, меню профиля, «Ещё» телефона.
    ("shell.js", _JS, "shell_js_version"),
    # Окна каркаса (#636): «Новая заявка» и карточка заявки поверх страницы, всплывашка.
    ("app_windows.js", _JS, "app_windows_js_version"),
    # «Помощник» (spec 0094 §4, §6): панель вопроса и подсветка `#hint=` на любой странице.
    ("staff_help.js", _JS, "staff_help_js_version"),
    # «Провести по шагам» (spec 0094 §12, #1780): рамка у кнопки шага и плашка с подписью.
    ("staff_help_tour.js", _JS, "staff_help_tour_js_version"),
    ("staff_help.css", _CSS, "staff_help_css_version"),
    # Страницы до входа (#637): раскладка и кнопка «Показать пароль».
    ("auth.css", _CSS, "auth_css_version"),
    ("auth.js", _JS, "auth_js_version"),
    # Стрелка выпадающего списка (styles.css): файлом, а не data: — CSP
    # `default-src 'self'` картинки data: не пускает.
    ("select-chevron.svg", _SVG, "select_chevron_version"),
    # Фон «Узор» (#1682) и шрифты подключает theme.css; версию ссылкам в нём ставит
    # `_with_versions`, поэтому новый рисунок или шрифт кладут в тот же файл.
    ("pattern-day.svg", _SVG, "pattern_day_version"),
    ("pattern-night.svg", _SVG, "pattern_night_version"),
    # Фон «Алматы» на телефоне (spec 0115 §8): линии рисунка гостевого чата, WebP с прозрачностью.
    ("almaty-day.webp", _WEBP, "almaty_day_version"),
    ("almaty-night.webp", _WEBP, "almaty_night_version"),
    ("onest-latin.woff2", _FONT, "onest_latin_version"),
    ("onest-latin-ext.woff2", _FONT, "onest_latin_ext_version"),
    ("onest-cyrillic.woff2", _FONT, "onest_cyrillic_version"),
    ("onest-cyrillic-ext.woff2", _FONT, "onest_cyrillic_ext_version"),
)


# Куда сотруднику писать о сбое кабинета (#1055): подвал каждой страницы (`layout.html`)
# и листок приглашения (`team.html`), глобал шаблонов `support_email`. Почта оператора,
# а не отеля, — одна на весь контур. Только почта: ящик Zoho уже назван в уведомлении
# персоналу и в DPA N.3; другой канал (WhatsApp) — сначала строкой туда же.
SUPPORT_EMAIL: Final = "support@necturn.com"


@dataclass(frozen=True)
class StaticAsset:
    """Файл статики в памяти: содержимое, MIME-тип и версия (хэш содержимого).

    Текст (CSS, JS, манифест) — строкой, шрифт и картинки — байтами."""

    content: str | bytes
    media_type: str
    version: str


def _load(filename: str, media_type: str) -> StaticAsset:
    raw = (_PACKAGE_DIR / "static" / filename).read_bytes()
    content: str | bytes = raw if media_type in _BINARY_TYPES else raw.decode("utf-8")
    return StaticAsset(
        content=content,
        media_type=media_type,
        version=hashlib.sha256(raw).hexdigest()[:8],
    )


# Ссылка одного файла статики на другой без версии — шрифт и узор в `theme.css`, стрелка
# в `styles.css`, иконки в манифесте и `sw.js`. Без `?v=` маршрут не обещает кэш навсегда
# (`shared/static_cache.py`, #1709), поэтому версию ссылке ставит загрузка: файл в папке
# остаётся читаемым, а браузер получает адрес с версией.
_REFERENCE: Final = re.compile(r"/staff/static/([A-Za-z0-9_.-]+)(?=[\"')])")


def _with_versions(raw: dict[str, StaticAsset]) -> dict[str, StaticAsset]:
    """Версии в ссылках текстовой статики; версия файла — хэш уже с ними.

    Ссылаться можно только на файл без своих ссылок: иначе версия в ссылке на него
    устарела бы раньше, чем её прочтут, — такой список не загрузится."""
    referenced: set[str] = set()

    def versioned(match: re.Match[str]) -> str:
        referenced.add(match.group(1))
        return f"{match.group(0)}?v={raw[match.group(1)].version}"

    assets = dict(raw)
    for filename, asset in raw.items():
        if isinstance(asset.content, str) and _REFERENCE.search(asset.content):
            content = _REFERENCE.sub(versioned, asset.content)
            version = hashlib.sha256(content.encode()).hexdigest()[:8]
            assets[filename] = StaticAsset(content, asset.media_type, version)
    chained = sorted(name for name in referenced if assets[name] is not raw[name])
    if chained:
        raise RuntimeError(f"static file with references is referenced itself: {chained}")
    return assets


STATIC_ASSETS: Final[dict[str, StaticAsset]] = _with_versions(
    {filename: _load(filename, media_type) for filename, media_type, _ in _STATIC_FILES}
)

_environment: Final = Environment(
    loader=FileSystemLoader(_PACKAGE_DIR / "templates"),
    autoescape=select_autoescape(("html",)),
)
for _filename, _, _version_variable in _STATIC_FILES:
    _environment.globals[_version_variable] = STATIC_ASSETS[_filename].version
_environment.globals["support_email"] = SUPPORT_EMAIL

# Страницы кабинета — имена шаблонов без `.html` (частичные `_*.html` — не страницы): «экран»
# формы «Сообщить о проблеме» принимается только из этого списка (spec 0097 §2).
PAGE_TEMPLATES: Final = frozenset(
    name.removesuffix(".html")
    for name in _environment.list_templates(extensions=["html"])
    if not name.startswith("_")
)


def render_page(template_name: str, **context: Any) -> str:
    """HTML страницы кабинета по шаблону из `templates/`."""
    return _environment.get_template(template_name).render(**context)
