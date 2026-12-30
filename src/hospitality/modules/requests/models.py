"""ORM-модели модуля requests (Task 0012, FOUNDATION §5.2, GLOSSARY).

Все таблицы тенантные: канон RLS скопирован с `TenantIsolationCanary`
(`platform/models.py`, Task 0009), RLS-блок — в миграции 0006 (копия канона
0002). `tenant_id` берётся из `tenant_context` по умолчанию, подлог чужого
tenant_id отвергает RLS-политика (WITH CHECK).
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    Enum,
    ForeignKey,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    false,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.tenancy import current_tenant_id


class RequestStatus(enum.StrEnum):
    """Жизненный цикл заявки (§5.2, ADR-013): new → in_progress → done/cancelled.

    Статус `assigned` удалён (ADR-013): персонал пилота не различал «назначено»
    и «в работе», а смысла состояние не несло; «кто взял» в Phase 1 станет
    атрибутом assignee, не статусом. Допустимые переходы — `STATUS_TRANSITIONS`
    в `service.py`: статус меняется только через `change_request_status`,
    прямые UPDATE статуса запрещены.
    """

    NEW = "new"
    IN_PROGRESS = "in_progress"
    DONE = "done"
    CANCELLED = "cancelled"


# Единственное место истины для колонки status: значения — .value членов enum
# (по умолчанию SQLAlchemy пишет ИМЕНА членов — "NEW", а не "new").
# native_enum=False — обычный VARCHAR вместо типа Postgres: изменение состава
# значений остаётся обычной миграцией данных, а не ALTER TYPE.
request_status_column_type = Enum(
    RequestStatus,
    name="request_status",
    native_enum=False,
    length=32,
    values_callable=lambda members: [member.value for member in members],
)


class ServiceRequestOrigin(enum.StrEnum):
    """Источник заявки (spec 0035 §4, GLOSSARY): чем заявка была при рождении.

    Знаменатель и числитель Exit-критерия Phase 1 («≥ 70% заявок без участия
    ресепшена» — формулировка и число в PROJECT_EXECUTION_PLAN): доля считается
    как `guest_chat` + `guest_form` ко всем заявкам отеля за период (spec 0035
    §4). Поэтому у поля нет
    умолчания ни в схеме, ни в БД: путь, забывший назвать источник, молча
    подмешался бы в одну из двух измеряемых долей.

    Не путать с `RequestOrigin` (`channels/common/models.py`) — там привязка
    заявки к диалогу-источнику для обратной адресации гостю (ADR-011).
    """

    GUEST_CHAT = "guest_chat"
    STAFF_MANUAL = "staff_manual"
    API = "api"
    # Бот не справился и позвал человека: ЧП-перехват, ИИ не ответил, бот не
    # смог оформить (spec 0039 §2.4). Назвать такую заявку `guest_chat` значило
    # бы солгать в числитель Exit-критерия; в знаменатель она входит честно —
    # гостю понадобился человек. Значение влезает в VARCHAR(16): без миграции.
    ESCALATION = "escalation"
    # Гость оформил сам формой на странице, без бота и без сотрудника: заказ в
    # номер (spec 0038 Р-7), запрос АВР (#493). Работа без ресепшена — входит
    # в числитель Exit-критерия вместе с `guest_chat`. Влезает в VARCHAR(16).
    GUEST_FORM = "guest_form"
    # Посетитель 3D-витрины отправил запрос формой (spec 0069 §2.4): агент группы или
    # будущий гость — не проживающий гость. Вне доли Exit-критерия: ни в числителе,
    # ни в знаменателе (spec 0035 §4). Влезает в VARCHAR(16).
    SHOWROOM_FORM = "showroom_form"
    # Гость поставил палец вниз выполненной заявке (spec 0076 §4.3): карточка в
    # службе эскалаций. Как `escalation` — в знаменателе Exit-критерия, не в
    # числителе: ресепшену понадобилось работать. Влезает в VARCHAR(16).
    FEEDBACK = "feedback"
    # Остаток частично выполненной заявки (spec 0079 §2.2): сотрудник закрыл
    # «Готово» с примечанием и оставил остальное новой заявкой. Вне доли
    # Exit-критерия: не новая просьба, а продолжение посчитанной. Влезает в VARCHAR(16).
    REMAINDER = "remainder"
    # Карточка дела о жалобе (spec 0119 §2) в службе жалоб. Как `escalation` — в
    # знаменателе Exit-критерия, не в числителе: гостю понадобился человек. Заводит и
    # двигает её только дело (`complaint_cards.py`). Влезает в VARCHAR(16).
    COMPLAINT = "complaint"


# Тот же канон, что у `status` выше: VARCHAR со значениями `.value`, состав
# значений меняется миграцией данных, а не ALTER TYPE (spec 0035 §4).
service_request_origin_column_type = Enum(
    ServiceRequestOrigin,
    name="service_request_origin",
    native_enum=False,
    length=16,
    values_callable=lambda members: [member.value for member in members],
)


class CancelReason(enum.StrEnum):
    """Причина отмены заявки (spec 0057, решение основателя 06.08 — аудит §12 п. 7).

    Список, а не свободный текст: по причине выбирается текст гостю (у `duplicate`
    — никакого), и отель может посчитать «почему отменяем». Свободный текст —
    только у `other`, он и уходит гостю. `by_guest` ставит домен сам на отмене
    гостем (`initiator=guest`); персоналу его не выбрать.
    """

    UNAVAILABLE = "unavailable"
    GUEST_DECLINED = "guest_declined"
    DUPLICATE = "duplicate"
    NOT_PROVIDED = "not_provided"
    OTHER = "other"
    BY_GUEST = "by_guest"


# Подписи причин персоналу — язык кабинета и staff-чата русский (spec 0033).
# Один словарь на все входы персонала: кабинет и Telegram (PR 2 spec 0057).
CANCEL_REASON_LABELS: dict[CancelReason, str] = {
    CancelReason.UNAVAILABLE: "Нет в наличии",
    CancelReason.GUEST_DECLINED: "Гость отказался или уехал",
    CancelReason.DUPLICATE: "Дубль — такая заявка уже есть",
    CancelReason.NOT_PROVIDED: "Отель такого не делает",
    CancelReason.OTHER: "Другое — напишу сам",
    CancelReason.BY_GUEST: "Гость отменил сам",
}

# Канон `status`/`origin`: VARCHAR со значениями `.value` (spec 0057, миграция 0050).
cancel_reason_column_type = Enum(
    CancelReason,
    name="cancel_reason",
    native_enum=False,
    length=16,
    values_callable=lambda members: [member.value for member in members],
)


class RequestCategory(Base):
    """Категория заявки: конфигурируемый тип (GLOSSARY) — уборка, ремонт, IT…

    Новый тип заявки = строка в этой таблице у тенанта, а не новый модуль
    (ключевое решение §5.2). Маршрутизация в службу, SLA и кастомные поля
    категории появятся в Phase 1 — добавлением колонок, не сменой модели.
    """

    __tablename__ = "request_categories"
    # `key` уникален в пределах тенанта, не глобально: у каждого отеля свой
    # набор категорий с одинаковыми типовыми ключами ("housekeeping" и т.п.).
    __table_args__ = (UniqueConstraint("tenant_id", "key"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    # key — стабильный идентификатор категории (конфиги, AI-инструменты, сиды);
    # name — отображаемое название, может меняться свободно (паттерн Tenant.slug).
    key: Mapped[str] = mapped_column(String(63))
    name: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)


class ServiceRequest(Base):
    """Заявка: единица работы для службы отеля (GLOSSARY: «Заявка»).

    Один жизненный цикл для всех категорий; создание и смена статуса — только
    через `service.py` (там же публикуются события `request.created` /
    `request.status_changed` в той же транзакции, P-6).
    """

    __tablename__ = "service_requests"
    # Дневной номер `#N` уникален в паре (тенант, день отеля): этот же индекс —
    # защита от гонки присвоения (второй INSERT с занятым номером отвергается,
    # service.create_request пересчитывает и повторяет). Явное имя — оно же
    # опознаётся в тексте IntegrityError сервисом. Разные дни повторяют `#12`:
    # номер — метка, не ключ (issue #38, заход 2а).
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "service_day", "daily_number", name="uq_service_requests_daily_number"
        ),
        # Отметка оплаты без признака — ошибка данных (spec 0038 §3, миграция 0037).
        CheckConstraint("paid_at IS NULL OR payment_required", name="paid_requires_payment"),
        # Квота и число штук — пара (spec 0056 §3, миграция 0049): ключ без штук
        # счёт не сложит, штуки без ключа ни к чему не относятся.
        CheckConstraint("(quota_key IS NULL) = (quota_units IS NULL)", name="quota_pair"),
        CheckConstraint("quota_units BETWEEN 1 AND 20", name="quota_units_range"),
        # Причина — только у отменённой (spec 0057, миграция 0050).
        CheckConstraint(
            "cancel_reason IS NULL OR status = 'cancelled'", name="cancel_reason_only_cancelled"
        ),
        # Счёт напоминаний гостя (spec 0070 §3, миграция 0061).
        CheckConstraint("guest_reminder_count >= 0", name="guest_reminder_count_non_negative"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    category_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("request_categories.id"), index=True)
    status: Mapped[RequestStatus] = mapped_column(
        request_status_column_type, default=RequestStatus.NEW
    )
    # summary — короткая суть для списков и уведомлений; details — свободный
    # текст (полное пожелание гостя).
    summary: Mapped[str] = mapped_column(String(500))
    details: Mapped[str | None] = mapped_column(Text())
    room_number: Mapped[str | None] = mapped_column(String(20))
    # Проживание, для которого заявка (spec 0054, миграция 0048): комната —
    # где сделать, Stay — для кого. Пишет только путь с проверенным Stay
    # (веб-гость); Telegram, кабинет и HTTP API оставляют NULL. БЕЗ FK —
    # `stays` принадлежит модулю guests (довод `request_origins.request_id`).
    # Через 90 дней ретеншн обнуляет его вместе с текстом (spec 0032).
    stay_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), index=True)
    # Заявка по квоте бесплатного (spec 0056 §3, миграция 0049): ключ квоты из
    # конфига отеля и сколько штук. Ставит только AI-инструмент; платная заявка
    # сверх нормы и заявка без Stay их не несут. Сумма `quota_units` за день
    # отеля по Stay — «уже заказано» (`check_quota`). Не ПД: ключ — класс
    # сведений категории, связь с гостем — через `stay_id`.
    quota_key: Mapped[str | None] = mapped_column(String(63))
    quota_units: Mapped[int | None] = mapped_column(SmallInteger())
    # Дневной номер `#N` и день отеля, за который он присвоен (локальная дата из
    # tz тенанта, §9). NULLABLE: строки до миграции 0010 номера не имеют. Новые
    # заявки всегда получают оба поля в service.create_request.
    service_day: Mapped[date | None] = mapped_column(Date())
    daily_number: Mapped[int | None] = mapped_column(Integer())
    # Язык гостя (ISO 639-1) — снимок на момент создания заявки (spec 0021 П-1):
    # на нём уходят статусные уведомления гостю. NULL — язык неизвестен (заявка
    # мимо AI-инструмента или до миграции 0012) → default_language тенанта.
    guest_language: Mapped[str | None] = mapped_column(String(2))
    # Срочная заявка (spec 0034 §5, миграция 0024): ставит её AI-инструмент по
    # решению модели, а снимает гейт подтверждения оркестратор (ADR-018).
    # NOT NULL с умолчанием false: «неизвестно, срочная ли» — не состояние,
    # заявка либо срочная, либо обычная. Отдельного статуса нет намеренно —
    # срочность ортогональна стадии работы (тот же довод, что в ADR-013).
    is_urgent: Mapped[bool] = mapped_column(Boolean(), default=False, server_default=false())
    # Примечание персонала к закрытию (spec 0021 П-4): «что не сделано/почему» при
    # частичном выполнении или причина отмены. Пишется только на терминальном
    # переходе (`change_request_status`); язык — персонала (ru), гостю уходит
    # переводом в уведомлении. Отдельного статуса «done_partial» нет — намеренно.
    resolution_note: Mapped[str | None] = mapped_column(String(500))
    # Причина отмены (spec 0057, миграция 0050): пишется только переходом в
    # `cancelled`. Пустая — отмена без причины (Telegram до PR 2 spec 0057, HTTP
    # API, заказ в номер и запрос АВР со своей причиной, строки до миграции).
    # Класс, не ПД: ретеншн (spec 0032) её не обнуляет.
    cancel_reason: Mapped[CancelReason | None] = mapped_column(cancel_reason_column_type)
    # Кто взял заявку в работу из кабинета (spec 0033 §5, миграция 0018): FK на
    # платформенного User + денормализованный снапшот имени на момент взятия
    # (список заявок не ходит в платформенные таблицы; переименование или
    # деактивация сотрудника не переписывают историю). Оба NULL: заполняет их
    # только переход new → in_progress с `acting_user`; Telegram-путь персонала
    # идентичности не несёт (ADR-008 §7) и оставляет колонки пустыми.
    claimed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    claimed_by_display_name: Mapped[str | None] = mapped_column(String(255))
    # Кому старший направил невзятую заявку (spec 0053 §4а, #856, миграция 0062):
    # та же пара «FK + снапшот имени», что у `claimed_by_*`. Направленная видна и
    # звучит этому сотруднику, даже если её этаж не его; взять её может любой,
    # кто её видит. Пишет только `direct_request` из кабинета; передача в другую
    # службу пару снимает — направляли сотруднику прежней службы.
    directed_to_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    directed_to_display_name: Mapped[str | None] = mapped_column(String(255))
    # Когда заявку взяли и когда закрыли (spec 0035 §3, миграция 0025). В
    # отличие от пары `claimed_by_*` выше, ВРЕМЯ пишется на каждом переходе из
    # любого канала: медиана времени взятия, посчитанная только по кабинету,
    # занизила бы объём работы, сделанной через Telegram (оба пути живут
    # одновременно, spec 0033 §8). Предикат: `claimed_by_user_id IS NOT NULL`
    # ⟹ `claimed_at IS NOT NULL`, обратное неверно — «взято, но некем» это
    # норма данных. `closed_at` отвечает на «когда закрыли», а не «закрыта ли»:
    # у терминальных строк, обезличенных ДО миграции 0025, он остаётся NULL
    # навсегда, поэтому «заявка открыта» считается по статусу.
    claimed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # Кто закрыл — зеркало `claimed_by_*` (та же пара «FK + снапшот имени», тот
    # же ondelete SET NULL): пишется только переходом с `acting_user`, то есть
    # из кабинета. Пусто при закрытии из Telegram и при отмене гостем.
    closed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    closed_by_display_name: Mapped[str | None] = mapped_column(String(255))
    # Оплата при выполнении (spec 0038 Р-2, миграция 0037): у заявки с признаком
    # домен не ставит `done`, пока сотрудник не отметил «Оплачено». Отметка, а не
    # статус: это факт о деньгах, не стадия работы. Тройка `paid_*` — зеркало
    # `claimed_*`; ставит её человек из кабинета (P-9) или подписанное уведомление
    # провайдера об онлайн-оплате (`paid_online`, spec 0112 §5, ADR-037 п. 3); снимать
    # её нечем. Не финансовая запись: денег и карт платформа не видит (NG-3).
    payment_required: Mapped[bool] = mapped_column(Boolean(), default=False, server_default=false())
    paid_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    paid_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    paid_by_display_name: Mapped[str | None] = mapped_column(String(255))
    # «Оплачено» поставил провайдер (миграция 0138): `paid_by_user_id` тогда NULL.
    paid_online: Mapped[bool] = mapped_column(Boolean(), default=False, server_default=false())
    # Открытый спор с гостем (spec 0105 §2.4, миграция 0105): пока в будущем, обезличивание
    # стёртой учётки не трогает имена сотрудников на этой заявке. Ставит суперадмин SQL'ом.
    staff_names_hold_until: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # Службы создателя формой кабинета на момент создания (spec 0063 §2,
    # миграция 0056) — ключи `service_keys` его членства; по ним вкладка
    # «Отправленные». Пусто — заявка не из формы (гость, ИИ, HTTP API) или у
    # создателя нет служб (менеджер). Ключи, а не имя: не ПД. `server_default`
    # навсегда — старый образ вставляет строки без колонки.
    created_by_service_keys: Mapped[list[str]] = mapped_column(
        ARRAY(String(63)), default=list, server_default=text("'{}'")
    )
    # Источник заявки (spec 0035 §4, миграция 0025). NOT NULL и БЕЗ умолчания —
    # ни в Python, ни в БД: каждый создатель называет источник явно, а INSERT
    # без него падает громко (server_default снят сразу после бэкфилла).
    origin: Mapped[ServiceRequestOrigin] = mapped_column(service_request_origin_column_type)
    # Гость напоминает о заявке (spec 0070 §3, миграция 0061): сколько раз и когда
    # последний, UTC. Пишет только `reminders.record_guest_reminder`; кого звать,
    # решает лестница кабинета. Число и время — не текст гостя, не ПД.
    # `server_default` навсегда — старый образ вставляет строки без колонки.
    guest_reminder_count: Mapped[int] = mapped_column(
        Integer(), default=0, server_default=text("0")
    )
    guest_reminded_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # Исходная заявка остатка (spec 0079 §3, миграция 0073): пишет только
    # `remainder.complete_with_remainder`, у остальных заявок NULL. SET NULL —
    # удаление исходной (тенанта целиком) не уносит остаток.
    parent_request_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("service_requests.id", ondelete="SET NULL"), index=True
    )
    # Сколько раз выполненную возвращали в работу (spec 0080 §2, миграция 0080).
    # Пишет только `reopen.reopen_request`; по нему уведомитель гостя различает
    # закрытия одной заявки. `server_default` навсегда — старый образ вставляет
    # строки без колонки.
    reopen_count: Mapped[int] = mapped_column(Integer(), default=0, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)


class RequestPhoto(Base):
    """Фото гостя, приложенное к заявке (spec 0081 §5, миграция 0084).

    Файл — строка `uploaded_files` узла (назначение `request_photo`): проверку,
    шифрование и срок держит узел, модуль хранит только связь. Оба FK — ON DELETE
    CASCADE (канон `act_request_files`): ретеншн узла удаляет файл — уходит и связь.
    Пишет только `photos.attach_request_photos`.
    """

    __tablename__ = "request_photos"
    __table_args__ = (
        UniqueConstraint("request_id", "file_id", name="uq_request_photos_request_file"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    request_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("service_requests.id", ondelete="CASCADE"), index=True
    )
    file_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("uploaded_files.id", ondelete="CASCADE"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
