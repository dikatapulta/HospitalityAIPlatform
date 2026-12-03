# channels/showroom — страница 3D-витрины для посетителей без проживания

## Назначение

Анонимная поверхность ([ADR-025](../../../../docs/adr/ADR-025-public-showroom-without-login.md),
[spec 0069](../../../../docs/specs/0069-sales-showroom-3d.md) §2.2): посетитель на домене платформы
смотрит здание, этажи, стороны и номера и подбирает их условиями. Контекст тенанта канал ставит
сам по slug (как веб-чат, ADR-008 §6); гостевых сессий и данных гостей здесь нет.

## Маршруты (`/showroom/…`)

| Маршрут | Что |
| --- | --- |
| `GET /showroom/static/{имя}` | Статика: `viewer*.js` (просмотрщик и его модули), `showroom.js` и его модули `showroom_*.js`, `assistant.js`, `request_form.js`, `showroom.css`, `request_form.css`, `access.js`, three.js; верная `?v=` — кэш навсегда, модули без `?v=` — `no-cache` |
| `GET /showroom/{slug}` | Страница; без доступа — экран «Введите код доступа»; язык — `?lang=`, Accept-Language, иначе en |
| `POST /showroom/{slug}/access` `{code}` | Код → cookie `showroom_access` (204); неверный — 403 `005`; лимит — 429 `003` |
| `GET /showroom/{slug}/scene` | Сцена для просмотрщика |
| `GET /showroom/{slug}/rooms?floor_from&floor_to&side&view_key&type_key&count` | Подбор `find_rooms` |
| `POST /showroom/{slug}/navigate` `{text ≤ 300, language, audience}` | Помощник (§2.3): `{commands, reply, source}` — `rules`, `model` или `fallback`; лимит — 429 `003` |
| `POST /showroom/{slug}/requests` | Запрос группы или гостя (PR (в)): после 404 и 403 — ловушка `website` (200 без записи), тело вне правил (422 `004`, пути полей без значений), лимиты `showroom_request_ip` 5 в час на адрес и `showroom_request_tenant` 50 в сутки отеля (429 `003`, fail-open), `showroom_api.create_request` — 201 новый, 200 повтор ключа; посетителю — только `{"status": "sent"}` |

Порядок отказов: неизвестный slug, витрина выключена, сцены нет, режим только кабинетный — 404
`ERR-SHOWROOM-001` раньше всего; затем доступ — публичный режим пускает всех, по коду — только с
cookie, подписанной текущим кодом (403 `005`, без причины).

Cookie — `HttpOnly; Secure; SameSite=Strict; Path=/showroom/{slug}`, 7 дней; значение — подпись
модуля (`showroom.api.access_token`). Ввод кода — две ступени лимита канона spec 0027 §3.3:
`showroom_code_verify_ip` 20 за 10 минут на адрес (`shared/clientip.py`), затем
`showroom_code_verify_tenant` 200 за 10 минут на отель; Redis недоступен — fail-open (канон 0023).
Фразы помощнику — `showroom_navigate_ip` 30 за 10 минут на адрес и `showroom_navigate_tenant`
600 в сутки на отель, у посетителя и в кабинете вместе (тот же fail-open).

## Файлы

| Файл | Что |
| --- | --- |
| `router.py` | Маршруты выше; PR (б) и (в) добавляют по строке `include_router` (`navigate.py`, `request_form.py`) |
| `navigate.py` | Помощник: маршрут посетителя и `answer` — лимиты, сцена, «сегодня» в поясе отеля, ход `ai/showroom` (его же зовёт кабинет, `staff_portal/showroom_api.py`); провайдер хода — зависимость `get_showroom_llm_provider` (None — модель `LLM_MODEL_SHOWROOM`), её подменяют тесты и сыгранный гость (spec 0090 §8 п. 4) |
| `access.py` | Витрина по slug (`open_showroom`), доступ, проверка кода с лимитами, cookie |
| `page.py` | HTML страницы и экрана кода: шапка прототипа (название, цифры сцены в `[data-sr-stats]`, языки), заголовки (CSP `default-src 'self'`, `noindex`), `viewer_config` — общий с кабинетом (с пределом группы `maxGroupRooms`) |
| `texts.py` | Надписи en/ru/kk (ru — spec §5, en и kk — перевод PR а, founder-review); `assistant_*` — поле помощника (PR б); вливает `texts_ui.py` |
| `texts_ui.py` | Надписи вида прототипа (#819): шапка, навигация, вкладки, карточка, помощник; склонения — `один|несколько|много` |
| `assets.py` | Реестр статики с версией содержимого |
| `assets/showroom.js` | Вход страницы и кабинета: сцена, состояние, просмотрщик; `window.Showroom` (`rooms`, `setRooms`, `toggleRoom`, `applyRooms`, `openRequest`, `closeRequest`, `currentFloor`, `nav`) и события `showroom:ready`, `showroom:audience`, `showroom:select`, `showroom:rooms`; слоты `[data-sr-slot=assistant|request]` |
| `assets/showroom_core.js` | Общее: разметка без innerHTML, значки, склонения, модель сцены (ведущая сторона — с первым видом сцены), подбор группы прототипа; `foldToggle` — кнопка «Свернуть / Развернуть» окна сцены, выбор посетителя — `sessionStorage` в `try` (нет хранилища — память страницы) |
| `assets/showroom_stage.js` | Поверх модели: «Назад», «где я», поиск (F), «?» с жестами, линейка этажей, ракурсы, карточка номера, полосы «Вид из окна» и «Схема номера», клавиши 1–4, F, Esc; метода просмотрщика нет — нет кнопки. Карточка и полосы сворачиваются в плашку с заголовком (#828); «Вид из окна» по умолчанию свёрнут — строка «этаж · сторона» и ползунок, смена этажа его не раскрывает |
| `assets/showroom_panel.js` | Вкладки «Для групп · Для гостей · Этажи»: подбор группы и список по этажам, форма запроса в слоте, план этажа SVG |
| `assets/viewer.js` | Просмотрщик (код прототипа #816): здание и окрестности из чисел сцены на three.js; API `focusFloor` (раскрыть этаж с планом или `null` — собрать), `focusRoom`, `setView` (`mountains`, `city`, `top`, `street`, `home`), `highlight`, `select`, `reset`, `setTapMode`, `state`, `openWindow`, `setWindowFloor`, `openRoom`, `backToBuilding`, `mode`; события `select`, `floor`, `hover`, `mode` (договор — комментарий PR #818) |
| `assets/viewer_tower.js` | Башня: скруглённые торцы, фасад «гармошкой» (окно — зуб), окна номеров по раскладке сцены, подъём этажей над раскрытым, план этажа с номерами |
| `assets/viewer_podium.js` | Корона, подиум и площадь перед отелем |
| `assets/viewer_world.js` | Окрестности: небо, кварталы с улицами и деревьями, хребет, холм с башней, соседи и подписи — формы и названия только из сцены (`views.*.landmark`, `building.neighbours`) |
| `assets/viewer_orbit.js` | Камера: поворот, сдвиг, приближение к точке под курсором, щипок, инерция, вращение в покое |
| `assets/viewer_camera.js` | Ракурсы прототипа (повёрнуты на азимут хребта сцены), границы камеры, позы у фасада и над этажом, вид из окна — куда смотрит окно номера |
| `assets/viewer_immersive.js` | Режимы «вид из окна» (рама, осмотр перетаскиванием, этаж — `setWindowFloor`) и «номер изнутри»; перелёты и затемнение между ними |
| `assets/viewer_room.js` | Схема номера изнутри по типу (стандарт или люкс с `windows: 2`), панорама из окна номера, своя орбита |
| `assets/viewer_kit.js` | Общее модулей: единица 1,84 м и этаж 1,8 единицы (как у прототипа), материалы, формы, подписи |
| `request_form.py` | Маршрут запросов (выше) и `page_block` — блок форм для страницы: «сегодня» по поясу отеля, пределы, надписи трёх языков JSON'ом, файлы статики |
| `request_texts.py` | Надписи форм en/ru/kk (ru — дословно spec §5, en и kk — перевод окна (в), founder-review) |
| `consent.py` | Строка согласия под формами со ссылкой на `/legal/showroom-privacy` и `SHOWROOM_CONSENT_VERSION`; дословность с `docs/legal/showroom-privacy.md` сверяет `tests/test_legal.py` |
| `assets/request_form.js` | Формы «Для групп» и «Для гостей», карточка «Проверьте запрос» и карточка отправленного: в слот `request` её переносит панель, вкладка — `showroom:audience`, номера — `Showroom.rooms` и `showroom:rooms` (убрать — `toggleRoom`), виды и типы — `window.Showroom.scene`, черновик помощника — `showroom:draft` из `assistant.js`. Отправляет только кнопка посетителя (P-9) |
| `assets/request_form.css` | Форма и карточка отправленного; кнопки и поля — классы страницы (`.sr-btn`, `.sr-inp`) |
| `assets/assistant.js` | Кнопка и окно чата помощника в слоте `assistant`, подсказки-кнопки из сцены: фраза → `cfg.navigateUrl`; команды — `Showroom.nav` и `Showroom.applyRooms` (у группы — сама группа), «выше / ниже» — от этажа на экране, `draft_request` — событием `showroom:draft`; реплика — только `textContent`, в памяти страницы пять последних; нет ответа — «Помощник отдыхает…»; свёрнутый посетителем помощник страница помнит (#828) |
| `assets/three-0.170.0.module.min.js` | three.js r170, официальная сборка из npm без правок (MIT, `three-LICENSE.txt`; sha256 — в `assets.py`) |

## Ключевые решения

- Скрипты и стили — свои файлы, а не встроенные в HTML (spec §2.2 говорит «инлайн»): CSP
  `default-src 'self'` встроенных не пускает, ослаблять её ради страницы без входа — хуже.
  Атрибут `style` из скрипта она тоже режет (свойства `element.style.…` — нет): раскладка — классом
  в CSS, тест `test_no_inline_style_attribute_in_scripts_or_page` (#824).
- Своя орбита камеры вместо `OrbitControls`: тот импортирует `three` голым именем, а карта импорта —
  встроенный скрипт. Модули просмотрщика и страницы импортируют друг друга относительным адресом без
  версии (кэш `no-cache`); каждый — строка `_FILES` в `assets.py` (тесты страницы это сверяют).
- Просмотрщик — перенос кода прототипа #816 (числа окрестностей и ракурсов — его, в единицах 1,84 м),
  а не своя модель: основатель видел прототип и просил «точь-в-точь». Занятость «свободен / занят»
  не перенесена — наличие только из PMS (spec 0069 §2.2); окна номеров светлые на продаваемых
  этажах, серо-голубые на остальных.
- Разметку рисуют `showroom*.js` только через `textContent`: названия в сцене пишет отель.
- Подбор группы по числу человек — в браузере, правилом прототипа (#816): это раскладка по сцене,
  которая уже на странице, а не поиск по условиям. Условия («высокий этаж, вид на горы») понимает
  помощник, и его подбор идёт на сервер (`find_rooms`, P-5); найденное им у группы становится группой.
- Стороны, типы и номер-образец в надписях — только из сцены (NG-7); у сцены без стороны с первым
  видом фраз о стороне нет.

## Наблюдаемость

Логи: `showroom_access_granted`, `showroom_access_rejected`, `showroom_rate_limited`,
`showroom_navigate_rate_limited` (без адреса и без кода); ход помощника — `showroom_navigated`,
`showroom_command_dropped`, `showroom_model_unavailable` (`ai/showroom`, без фразы посетителя).
Запросы (PR (в)): `showroom_request_trap`, `showroom_request_invalid` (имена полей),
`showroom_request_rate_limited` (`scope`, `count`, `limit`; адреса нет) — ничего из полей формы.
Метрики: `showroom_navigations_total{source}`, запросов — `showroom_requests_total{kind}` (модуль).
