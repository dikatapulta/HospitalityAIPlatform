# shift_handover — передача смены ресепшена

## Назначение

Смена ресепшена передаётся каждые 12 часов, касса сверяется по бумажному бланку отеля. Модуль
хранит этот бланк на сервере: черновик сохраняется по полю, ячейки и обе проверки считает
сервер в `Decimal`, «Зафиксировать» замораживает редакцию с хэшем содержимого, исправление —
новая редакция, прежняя остаётся
([spec 0103](../../../../docs/specs/0103-shift-handover.md) §2–§4,
[ADR-034](../../../../docs/adr/ADR-034-shift-handover.md), #1561).

Хвосты (spec 0103 §5, #1562) — открытые позиции номера: оплата потом, депозит, ценности на
хранении и другие виды. Хвост живёт от записи до закрытия с исходом, история только дописывается,
«Зафиксировать» снимает хвосты в редакцию кассы без текста; у отеля с чтением Opera выезд гостя
ставит хвосту отметку.

Серия (spec 0103 §11): касса — модуль, миграция 0134, расчёт, редакции и экран «Касса» (#1561) —
**хвосты, миграция 0146, вкладка «Хвосты»** (#1562) — **печать: что уходит на лист** (#1563) — **подписи в своей сессии —
миграция 0147, состав смены и закрытие подписями** (#1564) — **подтверждение коллеги
паролем на общем экране** (#1565) — **оплаты Opera: «Подтянуть из Opera», миграция 0142** (#1566). Маршрутов и экранов в модуле нет —
экран в кабинете (`staff_portal/readme/handover.md`); событий модуль не публикует, подписан на
`stay.checked_out`. Флаг раздела `TenantConfig.shift_handover.enabled` проверяет сам модуль:
выключен — ERR-HANDOVER-001, и кабинет показывает прежний ручной бланк. Подписи смены
в программе — второй флаг `shift_handover.signatures_enabled`: выключен — смену закрывает
«Подписано на бумаге», как было. Подтверждение коллеги на общем экране — третий флаг,
`shift_handover.colleague_confirm_enabled`: выключен — каждый подтверждает только в своей сессии.

## Состав

| Файл | Что даёт |
| --- | --- |
| `api.py` | Публичный интерфейс: единственная точка импорта извне (R-5) |
| `models.py` | Три тенантные таблицы (канон RLS); `HandoverStatus`, `SheetKind`, `LineSource`, `LineOrigin`, `MONEY` (NUMERIC 14,2) |
| `schemas.py` | Ввод поля (`FieldChange`), ответы подтверждения (`PasskeyAnswer`, `PasswordAnswer`), чтение (`HandoverRead`, `RevisionRead`, `SheetNumbers`, `HandoverSummary`) |
| `errors.py` | Коды ERR-HANDOVER-001…006 |
| `access.py` | Раздел и права (`Desk`): ресепшен любого уровня и менеджер, «старший» — `senior` и менеджер; текущая и прошлая смена по поясу отеля |
| `blank.py` | Имена полей бланка и куда ложится сумма; разбор «484 667,19» и «100+37»; поля только бланка «Не сходится» |
| `calc.py` | Все ячейки обоих видов бланка и две проверки — чистая функция |
| `reading.py` | Тексты редакции шифртекстом, строки, сборка `HandoverRead`, хэш содержимого |
| `store.py` | Замок передачи, открытие смены с черновиком (ON CONFLICT), новая редакция копией прежней |
| `service.py` | Открыть смену, правка поля, «Зафиксировать» |
| `closing.py` | «Исправить», «Подписано на бумаге», «Передана на бумаге» |
| `correction.py` | Исправление закрытой передачи с подтверждением `platform/staff_confirm` |
| `history.py` | Список прошлых смен: красные, «исправлено после закрытия» с итогом до исправления, закрытые подписями |
| `pms_pull.py` | «Подтянуть из Opera»: отчёт оплат порта PMS → строки `pms` черновика по `pms_payment_codes` |
| `pms_kind.py` | Вид бланка подтянутой редакции при фиксации — по двум проверкам бланка «Не сходится» |
| `printing.py` | Лист для печати (§8): последняя обычная редакция и исправления после закрытия — с редакцией, которую исправляют |
| `tail_models.py` | Три тенантные таблицы хвостов; `TailKind`, `TailOutcome`, `TailEventKind` |
| `tail_schemas.py` | Ввод (`TailInput`, `TailChange`, `TailNote`), чтение (`TailRead`, `TailEventRead`, `TailBoard`) |
| `tail_store.py` | Разбор номера, суммы, валюты и сути (маска карт), шифртекст, замок хвоста, история |
| `tails.py` | Записать, изменить, примечание, «Открыть заново», лист; связь с проживанием |
| `tail_close.py` | Закрытие с исходом, подтверждение `platform/staff_confirm`, «Стереть текст» |
| `tail_departure.py` | Подписчик `stay.checked_out`: `guest_left_at` хвостам проживания |
| `tail_snapshot.py` | Хвосты в редакции кассы при «Зафиксировать» |
| `tail_retention.py` | Стирание текста хвостов по сроку текстов гостя и по обращению |
| `signature_models.py` | Таблица подписей `handover_signatures` (только вставка); `SignatureSide`, `SignatureMethod` |
| `signature_schemas.py` | `Roster`, `SignatureRead`, `SignerOption`, `AwaitingSignature` |
| `signature_reading.py` | Редакция под подпись, состав смены и подписи редакции |
| `roster.py` | Состав смены: список ресепшена и менеджеров, строка состава черновика, «Сдают» по умолчанию, проверка при фиксации |
| `signing.py` | «Ждут моей подписи», подпись в своей сессии с подтверждением, закрытие при одной и одной; `shown_target` и `write_signature` — общие с `colleague.py` |
| `colleague.py` | Подтверждение коллеги на общем экране (`platform/staff_confirm_colleague`): подпись смены и «Возвращено гостю» паролем подписанта в чужой сессии |

## Публичный API

- `open_current(staff)`, `open_handover(staff, shift_date, shift_key)` — передача смены
  с черновиком; будущая смена или смена не из конфига — ERR-HANDOVER-004 (`shift`).
- `get_handover(staff, handover_id)` → `HandoverRead`: бланк последней редакции, вписанные
  значения по именам полей и посчитанные ячейки `SheetNumbers`.
- `save_field(staff, handover_id, FieldChange)` — одно поле черновика: `kind`, `note`,
  `out.1…3`, `in.1…3`, `pms.<банк>`, `terminal.<банк>`, `refund_card`, `other`, `x_cash`,
  `refund_cash`, `count.<номинал>`, `coins` (`blank.py`); пустое значение очищает поле.
- `freeze(staff, handover_id)` — «Зафиксировать»; `reopen(staff, handover_id, reason)` —
  «Исправить» до закрытия; `sign_on_paper(staff, handover_id)` — «Подписано на бумаге».
- `pass_on_paper(staff, shift_date, shift_key)` — «Передана на бумаге», старший.
- `begin_correction` / `complete_correction(staff, handover_id, reason, answer)` — исправление
  закрытой, старший, с подтверждением; `ACTION_CORRECT` — действие предмета подтверждения.
  Черновик этого исправления правит (`save_field`) и фиксирует (`freeze`) тоже только старший —
  ERR-HANDOVER-005.
- `previous_shift(config, shift_date, shift_key, now)` — смена перед идущей; у бланка не идущей
  смены — None.
- `pull_from_pms(staff, handover_id)` — «Подтянуть из Opera» (§7): сумма банка — сумма его
  кодов из отчёта оплат (`PmsPort.fetch_payment_totals`), у банка с кодом без оплат — 0,00;
  банк без кода и код без банка не трогаются. Строки — `origin = pms_report`, повтор заменяет
  их новым отчётом без удвоения. Черновик становится «Не сходится», редакция запоминает
  бизнес-дату и время отчёта (`RevisionRead.pms_business_date`, `pms_taken_at`,
  `pms_report_fields` — поля из отчёта; правка человека — снова `manual`). С этого момента
  `kind` в `save_field` — ERR-HANDOVER-002, а вид ставит `freeze`: «Сходится», когда проверка
  по карте сошлась без «Другого», пересчёт не расходится с X-отчётом и примечания нет, иначе
  «Не сходится»; подтянутая редакция при фиксации ничего вписанного не убирает. Кодов у отеля
  нет или отчёта не было — ERR-HANDOVER-006 (`not_configured` | `no_report`).
  `HandoverRead.pms_payments` — коды у отеля заданы, кнопка есть.
- `list_handovers(staff, limit=62)` → `HandoverSummary`, старший.
- `print_handover(staff, handover_id, number=None)` → `HandoverPrint` (§8, #1563): печатаемая
  редакция — без номера последняя, черновик как есть; `printable` — номера редакций с листом.
  Редакция, которую до закрытия заменило «Исправить», — ERR-HANDOVER-001. У исправления после
  закрытия — `corrects` (редакция, которую исправляют), кто и когда подтвердил. Черновика новой
  передачи чтение не создаёт.
- Хвосты: `open_tail(staff, TailInput)`, `change_tail(staff, tail_id, TailChange)` — поле
  `rooms` | `kind` | `amount` | `currency` | `text`, `add_note`, `reopen_tail`, `tail_board(staff)`
  → `TailBoard` (открытые — выехавшие гости первыми, закрытые за идущую смену, итоги по
  валютам). Закрытие: `close_tail(staff, tail_id, outcome)` — «Оплачено» и «Внесено по ошибке»
  у хвоста без суммы; `begin_tail_close` / `complete_tail_close(…, answer)` — «Возвращено гостю»
  (своё подтверждение), «Списано» и «Внесено по ошибке» у хвоста, у которого была сумма
  (старший, ERR-HANDOVER-005); `needs_confirmation(tail, outcome)`. `erase_tail_text` — старший.
- Кабинету: `count_departed_open()` — число у пункта меню, `stays_with_open_tails(stay_ids)` —
  метка в карточке проживания. Воркеру: `on_stay_checked_out(event)`; ретеншну:
  `clear_expired_tail_texts(cutoff)`.
- Подписи смены (§6, #1564; при `signatures_enabled`, иначе ERR-HANDOVER-001):
  `signer_options(staff)` — кого можно поставить в состав (служба ресепшена любого уровня
  и менеджеры); строки `out.N` / `in.N` в `save_field` несут id из него, один человек —
  один раз (`signer_twice`); `freeze` требует хотя бы одного сдающего и одного принимающего
  (`roster`). `awaiting_signatures(staff)` → `AwaitingSignature` — «Ждут моей подписи»;
  `begin_signature` / `complete_signature(staff, handover_id, revision, remark, answer)` —
  подпись редакции `revision`, которую человек видел (другая — ERR-HANDOVER-002), замечание —
  только у принимающего (`remark`). `HandoverRead.signatures` и `signed_revision` — подписи
  редакции под подпись; `ACTION_HAND_OVER` / `ACTION_ACCEPT` — действия предмета подтверждения.
- Подтверждение коллеги (§6, #1565; при `colleague_confirm_enabled`, у подписи — ещё и
  `signatures_enabled`, иначе ERR-HANDOVER-001): `staff` — вошедший, `signer_user_id` — чей пароль.
  `begin_colleague_signature` / `complete_colleague_signature(staff, handover_id, signer_user_id,
  revision, remark, *, challenge_id, password, unrecorded)` — подпись смены; `begin_colleague_return` /
  `complete_colleague_return(staff, tail_id, signer_user_id, *, challenge_id, password, unrecorded)` —
  «Возвращено гостю»; `colleague_options(staff)` — кто может подтвердить возврат. Правила те же, что
  в своей сессии; подпись, закрытие и строка истории — на подписанте, вошедший — в
  `handover_signatures.session_user_id` и в доказательстве. Пуш подписанту шлёт вызывающий —
  `staff_confirm_colleague.announce_colleague_confirmation`: записано — после ответа; пароль подошёл,
  а запись не удалась (ERR-HANDOVER-002 или сбой) — модуль сам ждёт `unrecorded()` до отказа.

## Конфигурация

`TenantConfig.shift_handover` (`platform/shift_handover_config.py`, spec 0103 §10): `enabled`,
`trial`, `shifts` (ключ, подпись, начало), `banks` — в порядке строк бланка, `denominations` —
по убыванию, `fiscal_cash_line`, `currency`, `tail_currencies` — иностранные валюты «Ценностей
на хранении» (умолчание USD, EUR, RUB), `pms_payment_codes` — код оплаты Opera → банк
бланка (до 32 кодов, код до 20 знаков, банк — из `banks`; пусто — «Подтянуть из Opera» нет),
`signatures_enabled` — подписи смены в программе (#1564), `colleague_confirm_enabled` —
подтверждение коллеги паролем на общем экране (#1565). Банки и коды задаёт суперадмин
на сервере отеля; с пустым списком банков раздел не включается. Онбординг переносит блок
из прежнего конфига (класс #177).

## Таблицы

- `shift_handovers` — передача: `shift_date` (местная дата начала), `shift_key`, `status`,
  кто и когда закрыл; уникальна по `(tenant_id, shift_date, shift_key)`.
- `handover_revisions` — редакция: `number`, `kind`, тексты шифртекстом, `frozen_at`,
  `content_sha256`, итог проверок (`card_unexplained`, `cash_difference`), причина
  исправления шифртекстом, `after_close`, доказательство подтверждения шифртекстом,
  отметка отчёта Opera `pms_business_date` и `pms_taken_at` (миграция 0142; входит в хэш
  подтянутой редакции); незамороженная у передачи одна (частичный уникальный индекс).
- `handover_lines` — строки: `source`, `key` (банк, номинал или поле), `amount` или `quantity`,
  `currency`, `origin`; уникальны по `(revision_id, source, key)`.
- `handover_revisions.roster` (0147) — состав смены: id сдающих и принимающих по строкам
  бланка; NULL — подписей в программе у редакции нет. Входит в хэш замороженной редакции.
- `handover_signatures` (0147) — подписи: редакция, сторона `out` | `in`, подписант, снимок
  имени и должности, способ, доказательство и замечание шифртекстом, `content_sha256`
  подписанного (у сдающего — хэш редакции, у принимающего — вместе с замечанием), в чьей
  сессии; один человек — одна подпись под редакцией. Подписывается сохранённый хэш редакции,
  а не пересчёт: когда в снимок войдут хвосты (#1562), прежние подписи останутся верными.

Замороженное не меняется и в базе: триггеры миграции 0134 отвергают правку и удаление
замороженной редакции и её строк и удаление передачи с замороженной редакцией; триггер
миграции 0147 — правку подписи, подпись незамороженной редакции и удаление подписи; каскад от
удаления отеля проходит. Срок хранения (`retention_days`, §8) приходит отдельным шагом.

- `shift_tails` — хвост: `rooms` (до 24 знаков), `kind`, `amount` и `currency` (обе пусты или
  обе есть), `had_amount`, суть шифртекстом, `outcome` (`NULL` — открыт), `stay_id` без FK
  (граница модулей), `guest_left_at`, кто и когда записал и закрыл.
- `shift_tail_events` — история: `opened` | `changed` («было → стало»; суть — шифртекстом) |
  `note` | `closed` (исход, доказательство подтверждения) | `reopened` | `text_erased`.
- `handover_tail_lines` — хвосты редакции кассы: id, номер, вид, сумма, валюта, исход и
  `text_sha256`; входят в `content_sha256`, только когда есть, — хэш прежних редакций тот же.

Триггеры миграции 0146: история не меняется и не удаляется, кроме обнуления текста; хвост с
историей (есть у каждого) сам не удаляется; снимок вставляется только в незамороженную редакцию,
не меняется и из замороженной не удаляется.

## Зависимости

Kernel: `platform/config` (настройка отеля), `platform/field_encryption` (тексты, причина,
доказательство), `platform/staff_confirm` (исправление после закрытия, хэш содержимого) и
`platform/staff_confirm_colleague` (общий экран),
`platform/staff_team` и `platform/staff_job_titles` (состав смены, снимок подписанта),
`shared/db`, `shared/metrics`, `shared/pii` (маска карт), порт PMS `shared/ports/pms` — отчёт
оплат Opera (ADR-034 §6). Из доменных — только `modules/guests/api.py`: заселённое проживание
номера и событие выезда; терминалы и касса — без порта (NG-8).

Тесты «Подтянуть из Opera» — в корне: `tests/test_handover_pms_pull.py` (модуль) и
`tests/test_handover_pms_screen.py` (экран). Им нужен Fake-адаптер PMS, а тестам модуля
импортировать `integrations/` нельзя (контракт import-linter); отель и сотрудники — фикстуры
`tests/conftest.py` этого модуля.

## Метрики и логи

`shift_handover_total{tenant_id, outcome}` — `frozen` | `signed_on_paper` | `passed_on_paper` |
`corrected_after_close` | `pulled_from_pms` | `signed_out` | `signed_in` | `signed_in_program`;
`shift_handover_unexplained_total{tenant_id}` — зафиксировано с остатком;
`shift_tails_open{tenant_id}` — открытые хвосты; `shift_tails_departed_open_total{tenant_id}` —
гость выехал, хвост открыт. Логи хвостов `shift_tail.opened | changed | noted | closed |
reopened | text_erased | guest_left | texts_expired` — id, вид, исход, id сотрудника. Логи
`shift_handover.opened | frozen | reopened | closed | passed_on_paper | corrected_after_close |
pulled_from_pms | signed | print_opened` — id, номер редакции, вид бланка (у `frozen` — `kind_by_server`),
исход проверок, у подтягивания — число банков и кодов отчёта без банка, у подписи — сторона,
способ и `session_user_id`; сумм, имён и текстов в логах нет.

## Типовые сценарии изменения

- **Новое поле бланка** — имя и строка в `blank.py`, ячейка в `calc.py` и `SheetNumbers`, тест
  в `tests/test_calc.py`; поле только «Не сходится» — в `_MISMATCH_ONLY`.
- **Новая формула проверки** — только по слову основателя: проверок ровно две (ADR-034 §3).
- **Новое действие с передачей** — замок `store.locked`, проверка состояния, ERR-HANDOVER-002
  на чужом состоянии; замороженную редакцию не трогать — следующая редакция `copy_revision`.
- **Новый вид хвоста** — значение `TailKind`, перечень `_KINDS` новой миграцией (VARCHAR со
  списком значений), подпись в `staff_portal/handover_tails.KIND_LABELS`; валюта — правилом
  `tail_store.checked_currency`.
- **Ещё одно действие на общем экране** — только по слову основателя (ADR-034 п. 4): предмет с
  `shared_screen=True`, пара `begin` / `complete` в `colleague.py`, пуш подписанту.
- **Новое действие с хвостом** — замок `tail_store.locked_tail`, строка истории `add_event`
  (текст — только шифртекстом в `text`), правила исхода — под тем же замком, как в
  `tail_close.write_close`.
