# budgets — бюджеты подразделений

## Назначение

Отель делит деньги на подразделения: контролёр бюджета ставит лимит на период, распорядитель
подразделения просит закупку служебной запиской, отправка записки занимает сумму, одобрение
держит её занятой, отказ и отзыв освобождают. Числа «Лимит / Занято / Оплачено / Свободно»
считаются по журналу лимитов и закупкам — отдельного поля остатка нет
([spec 0093](../../../../docs/specs/0093-department-budgets.md), [ADR-027](../../../../docs/adr/ADR-027-department-budgets.md), #1317).

Серия (spec 0093 §10): модуль — PR 1, миграция 0107; **экраны контролёра и распорядителя —
PR 2** и **закупка с её запиской — PR 3** (кабинет,
[readme/budgets.md](../../staff_portal/readme/budgets.md)), **предупреждения о порогах, «К оплате» и
Excel — PR 4**, миграция 0156 — оплаты (PR 5) — ИИ-инструменты (PR 6).
Маршрутов, экранов и событий в модуле нет; флаг `budgets_enabled` проверяет кабинет.

## Состав

| Файл | Что даёт |
| --- | --- |
| `api.py` | Публичный интерфейс: единственная точка импорта извне (R-5) |
| `models.py` | Шесть тенантных таблиц (канон RLS); `AllocationKind`, `PurchaseState`, `MONEY` (NUMERIC 14,2) |
| `schemas.py` | Ввод (`NameInput`, `LimitInput`, `TransferInput`, `PurchaseInput`), чтение (`DepartmentRead`, `ArticleRead`, `AllocationRead`, `PurchaseRead`, `ToPayRow`, `BudgetNumbers`), пределы длины и `MAX_DEPARTMENT_OWNERS` (5) |
| `access.py` | Кто что видит и может (§6): `BudgetViewer` по отметке членства и распорядительству; коды ERR-BUDGET-001…003 |
| `periods.py` | Начало периода (месяц, квартал, год), охват чисел с переносом остатка (`budget_scope`), «сегодня» по поясу отеля |
| `numbers.py` | Числа §3 одним запросом на подразделения; «% израсходовано» с округлением вниз; список по убыванию процента. `SPENT_STATES` — закупки, чьи деньги заняты или потрачены: завершённая до загрузки оплат (PR 5) входит в `paid` всей суммой |
| `service.py` | Справочники: подразделения с распорядителями, статьи; выключение вместо удаления |
| `allocations.py` | Журнал лимитов: «Установить лимит», «Перенести» парой строк с общим `transfer_id`; причина — шифртекстом |
| `purchases.py` | Закупка и её переходы: черновик, отправка занимает сумму под блокировкой подразделения, исход записки, «Закупка завершена» |
| `purchase_pair.py` | Закупка глазами своей записки: есть ли она, поля своего черновика, копия «на основе», полоса бюджета подписанту и сверка воркера |
| `alerts.py` | Предупреждения §5: `record_crossed` пишет впервые пройденные пороги в транзакции события (отправка закупки, лимит, перенос) под его блокировкой подразделения; `pushes_due` и `mark_pushed` — рассылке воркера |
| `to_pay.py` | «К оплате» §7: одобренные закупки, давние сверху; «осталось» до PR 5 — вся сумма |
| `export.py`, `book.py` | «Скачать Excel» §8: `export.py` собирает год, `book.py` рисует листы «Сводка», «Закупки», «Журнал лимитов», «К оплате» на `shared/xlsx.py`. Книга для чтения, а не метод порта бухгалтерии (ADR-029 п. 1) |
| `labels.py` | Слова, общие у экрана и книги: статусы закупки, вид строки журнала, период, «Без статьи» |

## Публичный API

Справочники и журнал открывают свою сессию; функции хода записки берут сессию кабинета.
Всё без отметки и не своё — `ERR-BUDGET-001` (404): чужое и несуществующее неразличимы.

- `create_department(staff, NameInput)`, `update_department(staff, id, NameInput, *,
  is_active)`, `set_department_owners(staff, id, owner_ids)` — только контролёр; до
  `MAX_DEPARTMENT_OWNERS` распорядителей из действующих членов отеля, набор заменяется
  целиком. `list_departments(staff)` — видимые подразделения с `owner_ids`.
- `create_article`, `update_article`, `list_articles` — статьи расходов, необязательные (§2).
  Повтор названия у отеля — `VALIDATION_ERROR` (422).
- `has_budget_access(staff) -> bool` — показывать ли раздел (отметка или распорядительство);
  `budget_viewer(staff) -> BudgetViewer` — те же права целиком (`is_controller`, `sees_all`,
  `owned`): экрану кабинета — что показать; каждое действие проверяет их само.
- `add_limit(staff, LimitInput)`, `transfer(staff, TransferInput)` — только контролёр, в
  действующие подразделения; дата приводится к началу периода отеля. Перенос свободного
  остатка у отдающего не требует (P-9). `list_allocations(staff, *, department_id=None)`.
- `department_numbers(staff, department_id) -> BudgetNumbers`, `list_numbers(staff)` — числа
  на «сегодня» отеля; `paid` до PR 5 — сумма завершённых закупок; `limit_set` — лимит в охвате задавали.
- `list_to_pay(staff) -> list[ToPayRow]` — «К оплате» по видимым подразделениям.
- `export_years(staff)`, `export_year(staff, year=None) -> ExportFile` — «Скачать Excel»: контролёру и
  наблюдателю; год без данных и будущий — `ERR-BUDGET-001`. Файл не хранится.
- `pushes_due() -> list[BudgetPush]`, `mark_pushed(pushes)` — рассылка: о чём ещё не звали и кого.
  Порог — распорядителям подразделения и контролёрам, одно уведомление на подразделение, старший
  порог; старше суток не зовёт. Закупка сверх лимита, пока на подписи, — контролёрам, кроме автора.
- `create_purchase(session, staff, memo_id, PurchaseInput)` — закупка в `draft` к черновику
  записки, только распорядителем действующего подразделения. `update_purchase(...)` — автор,
  только черновик, иначе `ERR-BUDGET-002` (409). `save_purchase(...)` — форме: закупки у записки
  ещё нет — создать, есть — поправить. `copy_purchase(session, staff, source_memo_id, memo_id)` —
  «Создать новую на основе этой»: новая строка в `draft`; автор больше не распорядитель или
  подразделение выключено — `None`, выключенная статья не переносится.
- `has_purchase(session, memo_id)`, `own_purchase(staff, memo_id)` — есть ли у записки закупка и её
  поля автору. `purchase_budget(staff, memo_id, *, as_signer) -> PurchaseBudget | None` — полоса §8:
  живые числа подразделения на период закупки, `committed` — остальные закупки без этой, `free` —
  сколько останется с ней. `as_signer` — кабинет узнал сотрудника в листе записки: подписанту полоса
  видна и без прав на бюджеты, остальным — по правам на подразделение.
- `reserve_on_send(session, memo_id, *, memo_number, signer_ids) -> PurchaseRead | None` —
  отправка записки: `FOR UPDATE` закупки и `FOR NO KEY UPDATE` подразделения (две отправки на
  один лимит идут по очереди), числа, `over_limit_by`. Режим `overrun = controller` при
  превышении требует контролёра среди подписантов кроме автора — иначе `ERR-BUDGET-003` (409),
  ничего не занято. Без подписантов — 422; автор больше не распорядитель — `ERR-BUDGET-001`.
  Не закупка — `None`; повтор — как есть.
- `on_memo_status(session, memo_id, MemoOutcome) -> PurchaseRead | None` — `APPROVED`:
  `pending → approved`; `NOT_APPROVED` (отказ, отзыв, удаление черновика): `draft | pending →
  released`. Повтор — как есть; исход не по состоянию — warning `budgets.purchase_out_of_sync`
  без ошибки: действие записки не падает из-за бюджета.
- Сверка воркера (§4, «Страховка»; проход — `staff_portal/budgets_purchase_sweep.py`):
  `open_purchases(session)` — закупки в `draft` и `pending`; `settle_purchase(session, memo_id,
  outcome) -> bool` — довести до исхода записки под блокировкой (`False` — уже переведена);
  `release_orphans(session) -> int` — освободить те, чью записку удалил срок хранения.
- `complete_purchase(staff, purchase_id)` — «Закупка завершена»: `approved → closed`,
  распорядитель или контролёр; сумма остаётся в расходе (`committed → paid`). `get_purchase`, `list_purchases(staff, *, department_id=None)` —
  черновик видит только автор, отозванный до отправки — никто.
- `period_start(day, period)` — начало периода для экранов; `period_label`, `article_label`,
  `allocation_labels`, `STATE_LABELS` — те же слова, что в книге; `AllocationKind`, `PurchaseState`,
  `MemoOutcome` и коды ошибок — для кабинета.

## Конфигурация

`TenantConfig.budgets_enabled` (по умолчанию `false`, требует `memos_enabled`) и
`TenantConfig.budgets` — `BudgetSettings` (`platform/budget_config.py`): период, перенос
остатка, пороги предупреждений, режим превышения; умолчания — spec 0093 §9. Отметка
`tenant_memberships.budget_access` (`controller` / `viewer`) — `platform/models.py`, читает и
пишет `platform/staff_budget_access.py` (ставит суперадмин, контролёров до трёх — ERR-AUTH-023). Онбординг переносит настройки из прежнего конфига.

## События

Нет. Предупреждение о пороге — строка `budget_alerts` в транзакции события, пуш шлёт рассылка
воркера ([readme/budgets.md](../../staff_portal/readme/budgets.md), `budgets_push.py`).

## Таблицы

Миграция 0107, RLS-канон 0002: `departments`, `budget_articles` (название уникально у отеля,
`is_active`), `department_owners` (подразделение — сотрудник), `budget_allocations` (сумма
со знаком, не ноль; `kind` `limit` / `transfer`, у переноса — `transfer_id`; причина —
шифртекст), `purchases` (`memo_id` — FK `memos` `ON DELETE SET NULL` и номер записки
снимком: закупка переживает удаление записки по сроку; сумма > 0; состояние, `period_start`
и `over_limit_by` — с отправки; `overrun_pushed_at` — 0156). Миграция 0156 — `budget_alerts`:
подразделение, начало периода, порог (уникальны вместе), когда пройден и когда позвали. PII — строка в `docs/PII_REGISTRY.md`. FK `memos` объявлен
только в миграции; `alembic check` пропускает его по имени (`_MIGRATION_ONLY_FOREIGN_KEYS`
в `alembic/env.py`).

## Зависимости

Внутренние: `hospitality.shared` (Base, session_scope, AppError, логирование, utc_now),
`hospitality.platform` (`StaffContext`, `field_encryption`, `config`, `budget_config`,
`staff_budget_access`). Модуль записок не импортируется (ADR-027 §3): у `Purchase.memo_id`
внешнего ключа в ORM нет, он только в миграции. Внешних сверх общих нет.

## Метрики и логи

`budgets.department_created`, `budgets.owners_set`, `budgets.article_created` /
`_updated`, `budgets.limit_added`, `budgets.transfer_added`, `budgets.purchase_drafted`,
`budgets.purchase_reserved` (`over_limit`), `budgets.purchase_moved`,
`budgets.purchase_closed`, `budgets.threshold_crossed` (подразделение и порог), `budgets.exported`
(год, число строк, кто), warning `budgets.purchase_out_of_sync` (`settled=true` — довела сверка
воркера) — только id и состояния, без сумм и текстов. Метрика
`budget_purchases_settled_total{tenant_id, outcome}` — сколько закупок довела сверка, в норме ноль;
её сбой — ERR-BUDGET-004.

## Типовые сценарии изменения

- Оплаты (PR 5) → таблица оплат, `paid` в `compute_numbers`, переход `approved → closed` по
  полной оплате; числа §3 и тесты `test_numbers.py`.
- Новое предупреждение → `alerts.py` (кого и о чём) и адрес нажатия в
  `staff_portal/budgets_push.py`; текст — без сумм и названий.
- Новый лист или колонка Excel → `book.py`; данные собирает `export.py`.
- Новый режим превышения → значение `BudgetOverrun` и ветка в `reserve_on_send`; ошибка — в
  `access.py` и статья в `docs/runbooks/errors.md`.
- Новая отметка прав → значение `BudgetAccess` в `platform/models.py`, свойство
  `BudgetViewer`, строка в `docs/RBAC.md`.
