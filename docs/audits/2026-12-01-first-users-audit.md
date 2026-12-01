# Проход глазами первых пользователей — 01.12.2026

> **Запрос:** #1206, слово основателя 29.11 «до метки» и 01.12 «приемку не сужай» — пройти экраны запуска
> глазами пяти новичков до метки `pilot-rc1`. Только таблица, без правок.
>
> **База:** `main` @ `da8f0ba4`. Запись состояния на дату ([README](README.md)): найденное разнесено в issue
> и [later/](../later/README.md) этим же PR (#1218).

## Метод

- Приложение и воркер — локально, своя база и Redis, модель — подставная из шлюза (`MockLlmProvider`).
  Платных вызовов — ноль; staging и копия не трогались.
- Два отеля. **«Проба»** — как копия: заявки гостя выключены, Telegram нет, служба эскалаций задана,
  «Наставник», записки и идеи включены. **Demo Hotel** — все разделы, демо-картина.
- Нажатия — настоящими касаниями по координатам (видно перекрытие), телефон 375 × 812, Chrome по CDP с UA
  Android; двойное нажатие — с зазором 60–500 мс. Смотрел эффект: что пришло в базу, в очередь и на чужой экран.
- **Что проход не видит.** Язык и смысл ответов живой модели (лист приёмки, часть 1). Настоящий телефон:
  клавиатура, iPhone, пуш, отпечаток. 3D-витрина — только открылась. Кабинет суперадмина и Telegram —
  не проходились.

## Вердикт

Путь гостя держится: двойное «Отправить», «Продолжить», «Оформить заказ», «Отправить запрос» дают ровно одно
действие; ЧП по-русски, по-казахски и по-английски, в том числе сверх лимита сообщений, доходит до очереди
срочной карточкой, а гость сразу получает телефон ресепшена.

До метки — **три issue и одна поправка к задаче в работе:** приглашение сотрудника (#1222), «Обзор» при ЧП
(#1223), плитка «Нужны полотенца» (#1224, на границе блокера) и защита набора разделов (#1215, комментарии
01.12 — иначе «уже зову сотрудника» и ЧП уйдут в скрытый раздел). Остальное — «потом».

## Таблица находок

Снимки — ветка [`screenshots/pr-1218`](https://github.com/dikatapulta/HospitalityAIPlatform/tree/screenshots/pr-1218),
номер файла = номер строки. «Блокер» — по списку правила 9 [плана](../../PROJECT_EXECUTION_PLAN.md).

| № | Персона и шаг | Ожидала | Увидела | Тяжесть | Снимок |
|---|---|---|---|---|---|
| 1 | Сотрудник: приглашение или новый пароль, двойное нажатие на кнопку | Вход в кабинет | «Ссылка больше не действует… по ней мог войти другой человек», хотя учётка создана им же; новое приглашение тем же логином менеджеру не выдать | **Блокер**, п. 1 → #1222 | [01](https://raw.githubusercontent.com/dikatapulta/HospitalityAIPlatform/screenshots/pr-1218/01-invite-double-tap.webp) |
| 2 | Дежурный: «Обзор» после входа, невзятые ЧП | ЧП первой строкой | «Просроченных заявок нет. Хорошая смена.»; при одной просроченной заявке и восьми старых пожара на странице нет | **Блокер**, п. 1 → #1223 | [02](https://raw.githubusercontent.com/dikatapulta/HospitalityAIPlatform/screenshots/pr-1218/02-home-hides-emergency.webp) |
| 3 | Гость: модель не ответила; копия с набором разделов без очереди | Обещанный сотрудник | «Уже зову сотрудника» держится на карточке «Очереди заявок» и без заявок гостя; условия защиты в #1215 этого не называли | **Блокер**, п. 1, ещё не в `main` → комментарии в #1215 | [03](https://raw.githubusercontent.com/dikatapulta/HospitalityAIPlatform/screenshots/pr-1218/03-queue-is-guest-address.webp) |
| 4 | Гость 55+: первая плитка приветствия | Полотенца | Отказ «оформить не могу, на ресепшен»: плитка стоит и при выключенных заявках | **Блокер** на границе, п. 1 → #1224 | [04](https://raw.githubusercontent.com/dikatapulta/HospitalityAIPlatform/screenshots/pr-1218/04-towels-tile.webp) |
| 5 | Гость: вход кодом, «Перейти» на клавиатуре | Вход | Ничего; кнопка «Продолжить» ниже экрана (847 из 812 px). По QR листка кнопка видна | Потом — [code-enter](../later/2026-12-01-pr1218-code-enter.md) | [05](https://raw.githubusercontent.com/dikatapulta/HospitalityAIPlatform/screenshots/pr-1218/05-code-enter.webp) |
| 6 | Нетерпеливый: обновил страницу, пока ждёт ответ | Видно, что отвечают | Своё сообщение и тишина; отправил ещё раз — два хода модели, два одинаковых ответа | Потом — [reload-no-typing](../later/2026-12-01-pr1218-reload-no-typing.md) | [06](https://raw.githubusercontent.com/dikatapulta/HospitalityAIPlatform/screenshots/pr-1218/06-reload-no-typing.webp) |
| 7 | Гость 55+: длинное сообщение | Перечитать перед отправкой | Поле в одну строку, виден только хвост | Потом — [one-line-input](../later/2026-12-01-pr1218-one-line-input.md) | [07](https://raw.githubusercontent.com/dikatapulta/HospitalityAIPlatform/screenshots/pr-1218/07-one-line-input.webp) |
| 8 | Гость: ответ на ЧП | Нажать на телефон ресепшена | Номер — просто текст, не ссылка | Потом — [phone-not-link](../later/2026-12-01-pr1218-phone-not-link.md) | [08](https://raw.githubusercontent.com/dikatapulta/HospitalityAIPlatform/screenshots/pr-1218/08-phone-not-link.webp) |
| 9 | Казахоязычный с русским телефоном: выбрал ҚАЗ, пришёл снова | ҚАЗ | РУС: выбор живёт до закрытия вкладки | Потом — [language-per-tab](../later/2026-12-01-pr1218-language-per-tab.md) | [09](https://raw.githubusercontent.com/dikatapulta/HospitalityAIPlatform/screenshots/pr-1218/09-language-per-tab.webp) |
| 10 | Гость: двадцать сообщений подряд | Через «пару минут» ответят | Окно лимита — 10 минут, через две минуты снова тишина | Потом — [limit-couple-minutes](../later/2026-12-01-pr1218-limit-couple-minutes.md) | [10](https://raw.githubusercontent.com/dikatapulta/HospitalityAIPlatform/screenshots/pr-1218/10-limit-couple-minutes.webp) |
| 11 | Гость: вставил текст длиннее 4000 знаков | Понять, что длинно | «Не доставлено, попробуйте ещё раз» — сколько ни повторяй | Потом — [too-long](../later/2026-12-01-pr1218-too-long.md) | [11](https://raw.githubusercontent.com/dikatapulta/HospitalityAIPlatform/screenshots/pr-1218/11-too-long-not-delivered.webp) |
| 12 | Горничная: не сдала назначенный экзамен, «Пройти ещё раз» | Тот же экзамен | Другой: «для себя», по всему кодексу; у менеджера она по-прежнему «не сдала» | Потом, до включения «Наставника» — [exam-again](../later/2026-12-01-pr1218-exam-again.md) | [12](https://raw.githubusercontent.com/dikatapulta/HospitalityAIPlatform/screenshots/pr-1218/12-exam-again.webp) |
| 13 | Горничная: назначен экзамен | Узнать на «Обзоре» | Ни строки: назначение видно только внутри «Наставника», а он на телефоне под «Ещё» | Потом — [assigned-exam-home](../later/2026-12-01-pr1218-assigned-exam-home.md) | [13](https://raw.githubusercontent.com/dikatapulta/HospitalityAIPlatform/screenshots/pr-1218/13-home-no-assigned-exam.webp) |
| 14 | Сотрудник: «Служебные записки», «+» внизу | Новая записка | «Новая заявка». Заголовка раздела на странице нет | Потом — [plus-on-memos](../later/2026-12-01-pr1218-plus-on-memos.md), [memos-no-title](../later/2026-12-01-pr1218-memos-no-title.md) | [14](https://raw.githubusercontent.com/dikatapulta/HospitalityAIPlatform/screenshots/pr-1218/14-plus-on-memos.webp) |
| 15 | Ресепшен: очередь на телефоне | Заявки | Первая заявка — на 709-м px из 812: плашки, вкладки, фильтры | Потом — [queue-first-screen](../later/2026-12-01-pr1218-queue-first-screen.md) | [15](https://raw.githubusercontent.com/dikatapulta/HospitalityAIPlatform/screenshots/pr-1218/15-queue-first-screen.webp) |
| 16 | Новый сотрудник, первая минута | — | «Открытых заявок нет — отличная работа!» | Потом — [praise-empty-queue](../later/2026-12-01-pr1218-praise-empty-queue.md) | [16](https://raw.githubusercontent.com/dikatapulta/HospitalityAIPlatform/screenshots/pr-1218/16-praise-empty-queue.webp) |
| 17 | Менеджер: «Сотрудники», отметка согласия | Какая бумага нужна | «подписанное по пункту 2 или 3» — чего, не сказано; «реактивации нет» | Потом — [team-consent-hint](../later/2026-12-01-pr1218-team-consent-hint.md) | [17](https://raw.githubusercontent.com/dikatapulta/HospitalityAIPlatform/screenshots/pr-1218/17-team-point-2-or-3.webp) |
| 18 | Горничная: «Предложить идею» | Понять, кто прочитает | «удобнее с Necturn», «команда Necturn» — слова этого в кабинете нигде нет | Потом — [necturn-unknown](../later/2026-12-01-pr1218-necturn-unknown.md) | [18](https://raw.githubusercontent.com/dikatapulta/HospitalityAIPlatform/screenshots/pr-1218/18-necturn-unknown.webp) |
| 19 | Сотрудник: адрес с опечаткой | Понятная страница | JSON `ERR-PLATFORM-003` мелким шрифтом | Потом — [cabinet-404](../later/2026-12-01-pr1218-cabinet-404.md) | [19](https://raw.githubusercontent.com/dikatapulta/HospitalityAIPlatform/screenshots/pr-1218/19-cabinet-404-json.webp) |
| 20 | Гость: «мест нет, откройте „🍽 Забронировать столик“ вверху чата» | Кнопка вверху | Кнопка внизу, над строкой ввода, без значка | Потом, до включения брони — [table-button-place](../later/2026-12-01-pr1218-table-button-place.md) | [20](https://raw.githubusercontent.com/dikatapulta/HospitalityAIPlatform/screenshots/pr-1218/20-table-button-place.webp) |
| 21 | Горничная: взяла заявку, открыла карточку | Все кнопки | Всплывашка «Заявка #1 теперь ваша · Отменить» лежит на «Передать» и «Отменить» | Потом — [toast-over-buttons](../later/2026-12-01-pr1218-toast-over-buttons.md) | [21](https://raw.githubusercontent.com/dikatapulta/HospitalityAIPlatform/screenshots/pr-1218/21-toast-over-buttons.webp) |
| 22 | Иностранец: подсказка скрепки | Понять, что это | «closing documents» — калька с «закрывающих документов»; по-русски термин тоже бухгалтерский | Потом — [closing-documents-en](../later/2026-12-01-pr1218-closing-documents-en.md) | [22](https://raw.githubusercontent.com/dikatapulta/HospitalityAIPlatform/screenshots/pr-1218/22-closing-documents-en.webp) |
| 23 | Казахоязычный: форма реквизитов | «1507-бөлме», как в чате | «1507 нөмір» | Потом — [kk-room-word](../later/2026-12-01-pr1218-kk-room-word.md) | [23](https://raw.githubusercontent.com/dikatapulta/HospitalityAIPlatform/screenshots/pr-1218/23-kk-room-word.webp) |
| 24 | Ресепшен: «Передача смены» на телефоне | Вписать суммы | Бланк А4, ужатый до экрана: надписи 9–10 px, клетки — с ноготь | Потом — [handover-phone](../later/2026-12-01-pr1218-handover-phone.md) | [24](https://raw.githubusercontent.com/dikatapulta/HospitalityAIPlatform/screenshots/pr-1218/24-handover-phone.webp) |
| 25 | Гость 55+: чтение ответов | Крупный текст | Сообщения 15 px, время и подсказки 12,5 px; растянуть щипком можно | Потом — [chat-font](../later/2026-12-01-pr1218-chat-font.md) | [08](https://raw.githubusercontent.com/dikatapulta/HospitalityAIPlatform/screenshots/pr-1218/08-phone-not-link.webp) |
| 26 | Сотрудник: поиск в очереди, поле идеи | Прочитать подсказку | Обрезаны: «Комната или #номер заявк», «Опишите идею или проблему сво» | Потом — [cut-placeholders](../later/2026-12-01-pr1218-cut-placeholders.md) | [15](https://raw.githubusercontent.com/dikatapulta/HospitalityAIPlatform/screenshots/pr-1218/15-queue-first-screen.webp) |

## Новичка смутило, но это решение или уже записано

- **Решения основателя — не пересматриваются:** плитка вставляет текст, а не отправляет; два приветствия
  в пустом чате (#746, [запись](../founder-review/2026-11-03-pr764-chat-texts.md)); листок гостя целиком
  по-английски (spec 0033).
- **Уже в `later/`:** «Today» в казахском чате (Chrome, [kk-text-gaps](../later/2026-11-04-pr844-kk-text-gaps.md));
  три языка согласия одинаковой строкой
  ([consent-phone-lang](../later/2026-11-03-pr764-consent-phone-lang.md)); английский JSON по битому QR отеля
  ([web-tech-errors](../later/2026-10-29-pr553-web-tech-errors.md)); согласие сотрудника ведёт на политику гостя;
  плашка паузы висит дольше окна; описания блюд демо-отеля без казахского.

## Тексты: признаки шаблона ИИ

Прочитаны все экраны гостя на трёх языках и все разделы кабинета менеджера, ресепшена и горничной. Пустых
восклицаний — два («Хорошая смена.», «отличная работа!»: строки 2 и 16), обещание без действия — одно
(строка 4), канцелярит — «реактивации нет» (строка 17), жаргон — «Загрузить сцену (JSON)» у менеджера
в «3D-витрине», «закрывающие документы» (строка 22). Декоративных элементов без смысла не нашёл.

## Проверено и крепко

- **Гость:** код с пробелом; неверный код — понятный текст на трёх языках; повторный QR с того же
  телефона — тот же диалог; второй человек по тому же QR; чужая комната с cookie — своя страница; обрыв сети —
  «не доставлено» с телефоном ресепшена и повтор без второго хода; модель лежит — карточка ресепшена
  в очереди; выезд посреди разговора; битый QR листка — «обратитесь на ресепшен».
- **Сотрудник:** слабый пароль — понятный отказ; «Наставник» закрыт без отметки и открыт с ней; экзамен
  переживает обновление страницы и двойное нажатие; чужой раздел — «Нет доступа» с выходом; двойное «Создать
  заявку», «Взять себе», «Заселить», «Отправить руководителю», идея — одно действие.
- **Раскладка:** у 24 страниц кабинета менеджера и у всех страниц гостя нет горизонтальной прокрутки на 375 px.
