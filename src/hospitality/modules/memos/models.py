"""ORM-модели модуля memos: служебные записки, объяснительные (spec 0077 §8), лист
ознакомления (§13), журнал выгрузок архива (spec 0088 §5) и отметка утреннего уведомления (§14.3).
Редакции записки и доработка (spec 0095 §5) — `revision_models.py`,
отметки исполнения (spec 0117 §5) — `execution_models.py`.

Все десять таблиц тенантные: канон RLS скопирован с `TenantIsolationCanary`
(`platform/models.py`), RLS-блок — в миграциях 0071, 0088, 0089, 0093, 0094 и 0095 (копия
канона 0002).

Тексты (заголовок, текст, комментарий получателя, вопрос и ответ, имя вложения), образец
подписи, хэш содержимого и доказательства подтверждения — шифртекст канона
`platform/field_encryption.py` (колонки `*_ciphertext`, формат — `codec.py`).
Хэш и доказательство шифруются тоже: иначе по копии базы можно проверить догадку
о коротком тексте (ревью PR #938). Сотрудник — FK на `users` без каскада: учётки
гасятся, а не удаляются (ADR-008 §1), и запись переживает увольнение автора.
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    ARRAY,
    Boolean,
    Date,
    Enum,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    SmallInteger,
    String,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.tenancy import current_tenant_id


class MemoKind(enum.StrEnum):
    MEMO = "memo"  # служебная записка, «СЗ-2026/14»
    EXPLANATION = "explanation"  # объяснительная, «ОБ-2026/3» (код — PR 5)


class MemoStatus(enum.StrEnum):
    """Ход записки (§3): `draft` → `signing` ⇄ `question` → `approved` | `rejected` |
    `returned`; отзыв — до закрытия. `submitted` — поданная объяснительная (§6).
    `issued` — записка без подписантов, направленная на ознакомление (§13.3): конечный,
    как `approved`, но не решение. `revising` — записке поручена доработка (spec 0095 §5):
    стоит, как на вопросе, пока её не сдадут или не заберут."""

    DRAFT = "draft"
    SIGNING = "signing"
    QUESTION = "question"  # получатель спросил, записка ждёт ответа автора (§3.4)
    SUBMITTED = "submitted"
    APPROVED = "approved"
    REJECTED = "rejected"
    RETURNED = "returned"
    WITHDRAWN = "withdrawn"
    ISSUED = "issued"
    REVISING = "revising"


class SignatureRole(enum.StrEnum):
    AUTHOR = "author"  # подтвердил отправку
    SIGNER = "signer"  # получатель записки на своём этапе (§3)


class SignatureResponse(enum.StrEnum):
    """Ответ строки листа (§3.4); у автора — `signed`: подтвердил отправку."""

    SIGNED = "signed"
    RETURNED = "returned"  # «На переделку»
    REJECTED = "rejected"  # «Отказ»


class DepositDecision(enum.StrEnum):
    """Решение ГМ по возврату депозита (spec 0095 §4): вариант строки листа шага «Решение»."""

    BY_RULES = "by_rules"  # «По инструкции: удержать P % — X ₸, вернуть Y ₸»
    NO_RETENTION = "no_retention"  # «Без удержания — вернуть всё»
    OTHER = "other"  # «Другое» — комментарий обязателен


def _string_enum(enum_class: type[enum.StrEnum], name: str) -> Enum:
    # Канон `request_status`: VARCHAR со значениями `.value`, а не тип Postgres.
    return Enum(
        enum_class,
        name=name,
        native_enum=False,
        length=16,
        values_callable=lambda members: [member.value for member in members],
    )


def tenant_column() -> Mapped[uuid.UUID]:
    return mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )


class MemoDemand(Base):
    """Требование письменного объяснения (§6): фото бумажного и получение. Код — PR 5."""

    __tablename__ = "memo_demands"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = tenant_column()
    demanded_by_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    employee_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    # Фото подписанного требования — `uploaded_files` (назначение `memo_demand`, PR 5).
    file_id: Mapped[uuid.UUID] = mapped_column(Uuid())
    received_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    received_proof_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    due_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class Memo(Base):
    """Записка или объяснительная — одна редакция и один лист подписей (§3).

    `number` выдаётся отправкой (`memo_counters`) и не меняется; у черновика — NULL.
    `content_hash_ciphertext` — SHA-256 неизменного содержимого на момент отправки.
    `sent_at` — первая отправка: от неё считается срок хранения (§8); `submitted_at` —
    подача объяснительной. `addressee_id` — только у объяснительной; у записки получатели —
    строки листа с этапом, `current_stage` — этап, на котором она стоит или остановилась.
    `decision_comment_ciphertext` — колонка прежнего хода, новый код её не пишет (миграция 0089).
    `deposit_ciphertext` — поля и расчёт шаблона «Возврат депозита» (spec 0095 §3), у других
    записок — NULL; отправка пишет расчёт по правилам на её момент.
    `form_ciphertext` — способ оплаты денежной записки и снимок порядка на день отправки (spec
    0117 §4), у остальных — NULL; `execution_step` — ключ открытого шага исполнения для «Ждут
    меня» (`execution_state.py`), отметки — `memo_executions` (`execution_models.py`).
    `ack_service_keys`, `ack_user_ids` — выбор черновика «На ознакомление» как есть (§13.1):
    службы раскрываются в людей отправкой (`memo_acknowledgements`), выбор переносит «на
    основе». `ack_reminded_at` — последнее «Напомнить» автора (§13.5).
    `monetary` — отметка автора «Денежная записка» (§5.2, #1593): при включённых вложениях без
    вложения-основания записка не отправляется; у «Возврата депозита» основание нужно всегда.
    Текст, заголовок и поля здесь — редакции 1; следующие — `memo_revisions` (spec 0095 §5).
    `revision_*` — открытая доработка (`revising`): кто поручил и когда, и право правки — чья
    очередь в цепочке исполнителей (`memo_revision_assignees`) и с какого времени (миграция
    0100). Сдача последним, «Забрать» и отзыв их очищают. `revision_note_ciphertext` — колонка
    доработки до цепочки, новый код её не пишет: «Что исправить» — у каждого исполнителя.
    """

    __tablename__ = "memos"
    __table_args__ = (UniqueConstraint("tenant_id", "number", name="uq_memos_tenant_id_number"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = tenant_column()
    kind: Mapped[MemoKind] = mapped_column(_string_enum(MemoKind, "memo_kind"))
    number: Mapped[str | None] = mapped_column(String(24))
    template_key: Mapped[str | None] = mapped_column(String(40))
    author_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    addressee_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), index=True)
    title_ciphertext: Mapped[bytes] = mapped_column(LargeBinary())
    body_ciphertext: Mapped[bytes] = mapped_column(LargeBinary())
    content_hash_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    status: Mapped[MemoStatus] = mapped_column(_string_enum(MemoStatus, "memo_status"))
    current_stage: Mapped[int | None] = mapped_column(SmallInteger())
    based_on_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("memos.id", ondelete="SET NULL")
    )
    demand_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("memo_demands.id", ondelete="SET NULL")
    )
    decision_comment_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    deposit_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    form_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    execution_step: Mapped[str | None] = mapped_column(String(40))
    monetary: Mapped[bool] = mapped_column(Boolean(), default=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), index=True)
    submitted_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    withdrawn_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # Ключ службы = `request_categories.key` (String(63)), как `tenant_memberships.service_keys`.
    ack_service_keys: Mapped[list[str]] = mapped_column(
        ARRAY(String(63)), default=list, server_default=text("'{}'")
    )
    ack_user_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(Uuid()), default=list, server_default=text("'{}'")
    )
    ack_reminded_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # Последнее «Напомнить» (§14.4): раз в день отеля на шаг; до начала нынешнего шага — не в счёт.
    reminded_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    revision_assigned_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    revision_note_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    revision_assigned_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    revision_editor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    revision_locked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class MemoSignatureSample(Base):
    """Образец подписи (§4); новая версия — новая строка, прежняя гасится. В шифртексте —
    штрихи или снимок подписи (§4.1), вид знает `codec.drawing`; имя колонки — от штрихов.

    Действующий образец у сотрудника в отеле один — частичный уникальный индекс."""

    __tablename__ = "memo_signature_samples"
    __table_args__ = (
        Index(
            "uq_memo_signature_samples_current",
            "tenant_id",
            "user_id",
            unique=True,
            postgresql_where="revoked_at IS NULL",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = tenant_column()
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    strokes_ciphertext: Mapped[bytes] = mapped_column(LargeBinary())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class MemoSignature(Base):
    """Строка листа подписей (§8): кто, в какой роли и на каком этапе, что ответил и чем
    подтвердил.

    Получатели черновика — строки без ответа; правка черновика и отправка их заменяют,
    отправка ставит каждому этап (§3.2). Строка автора появляется его подтверждённой
    отправкой. `remark_ciphertext` — комментарий «на переделку» и отказа, у решения ГМ — его
    комментарий. Один сотрудник может стоять на двух шагах шаблона с заданным порядком (spec
    0095 §2) — две строки с разным этапом; строка автора — с этапом NULL, поэтому UNIQUE
    `NULLS NOT DISTINCT` (миграция 0098). `decision` — вариант решения ГМ (spec 0095 §4).
    `revision` — номер редакции, которую подтвердила строка (spec 0095 §5): подпись проверяется
    по ней, а не по последней; у записок без редакций — 1.

    `signer_name`, `signer_job_title` — имя и должность в момент подтверждения (§5.1,
    #1335): переименование учётки подписанную строку не трогает. NULL у имени — строка
    не подтверждена, показ берёт нынешнее имя. Открытым текстом, как `users.display_name`:
    связь «кто подписал» и так видна по `user_id`, а psql исправляет снимок по обращению
    (рунбук subject-requests-staff §4). Остальное у подписанной строки база менять и удалять
    не даёт (миграция 0165)."""

    __tablename__ = "memo_signatures"
    __table_args__ = (
        UniqueConstraint(
            "memo_id",
            "user_id",
            "role",
            "stage",
            name="uq_memo_signatures_memo_id_user_id_role_stage",
            postgresql_nulls_not_distinct=True,
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = tenant_column()
    memo_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("memos.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    role: Mapped[SignatureRole] = mapped_column(_string_enum(SignatureRole, "memo_signature_role"))
    stage: Mapped[int | None] = mapped_column(SmallInteger())
    response: Mapped[SignatureResponse | None] = mapped_column(
        _string_enum(SignatureResponse, "memo_signature_response")
    )
    remark_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    decision: Mapped[DepositDecision | None] = mapped_column(
        _string_enum(DepositDecision, "memo_deposit_decision")
    )
    # `passkey` | `password` — `staff_confirm.ConfirmationMethod`.
    method: Mapped[str | None] = mapped_column(String(16))
    proof_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    sample_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("memo_signature_samples.id"), index=True
    )
    signed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    signer_name: Mapped[str | None] = mapped_column(String(255))
    signer_job_title: Mapped[str | None] = mapped_column(String(120))
    revision: Mapped[int] = mapped_column(SmallInteger(), default=1, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class MemoQuestion(Base):
    """Вопрос получателя и ответ автора (§3.4) — переписка без подтверждения: записку не
    двигает и не закрывает. Открытый вопрос (`answered_at` NULL) у записки один — пока он
    есть, она в `question`."""

    __tablename__ = "memo_questions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = tenant_column()
    memo_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("memos.id", ondelete="CASCADE"), index=True
    )
    asked_by_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    question_ciphertext: Mapped[bytes] = mapped_column(LargeBinary())
    asked_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    answer_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    answered_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class MemoAcknowledgement(Base):
    """Строка листа ознакомления (§13.5): кому записка направлена на ознакомление и его
    отметка «Ознакомлен(а)» — когда, чем подтверждена, доказательство (шифртекст, как
    у листа подписей) и снимок имени с должностью на момент отметки (§5.1).

    Строки пишет отправка — список больше не меняется и входит в хэш содержимого
    (`codec.content_parts`, части `ack:`). Выдаётся список, когда записка закрыта
    подписью (`approved`) или отправлена без подписантов (`issued`); до этого строки
    есть, а ознакомляемый записку не видит. Образца подписи у отметки нет."""

    __tablename__ = "memo_acknowledgements"
    __table_args__ = (
        UniqueConstraint("memo_id", "user_id", name="uq_memo_acknowledgements_memo_id_user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = tenant_column()
    memo_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("memos.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    # `passkey` | `password` — `staff_confirm.ConfirmationMethod`; NULL — не отметил.
    method: Mapped[str | None] = mapped_column(String(16))
    proof_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    acknowledged_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    signer_name: Mapped[str | None] = mapped_column(String(255))
    signer_job_title: Mapped[str | None] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class MemoAttachment(Base):
    """Вложение записки (§5.2): файл узла `platform/files.py` (назначение `memo_attachment`)
    и его место в «Приложениях» — 1…5 без пропусков, порядок прикрепления.

    `file_id` без FK, как у фото требования: файл удаляется раньше строки (ретеншн,
    «Убрать»), и строка, чей файл уже стёрт, должна дожить до повтора. Имя — шифртекст:
    в `uploaded_files` лежит нейтральное «вложение.<расширение>». Размер — для списка
    черновика; подписывается сумма байтов, прочитанных из хранилища (`attachments.py`).

    `revision` — с какой редакции файл в записке (spec 0095 §5.2): отправленное — 1; дальше
    «Приложения» редакции — список `memo_revisions.attachment_ids`, а строка убранного файла
    остаётся у прежней. `staged_by_id` — файл приложен этим сотрудником к ещё не сданной
    редакции: до сдачи он не часть записки, и видит его только он (`revision_files.py`)."""

    __tablename__ = "memo_attachments"
    __table_args__ = (
        Index(
            "uq_memo_attachments_memo_id_revision_position",
            "memo_id",
            "revision",
            "position",
            unique=True,
            postgresql_where="staged_by_id IS NULL",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = tenant_column()
    memo_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("memos.id", ondelete="CASCADE"), index=True
    )
    position: Mapped[int] = mapped_column(SmallInteger())
    revision: Mapped[int] = mapped_column(SmallInteger(), default=1, server_default=text("1"))
    staged_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), index=True)
    file_id: Mapped[uuid.UUID] = mapped_column(Uuid(), unique=True)
    name_ciphertext: Mapped[bytes] = mapped_column(LargeBinary())
    size_bytes: Mapped[int] = mapped_column(Integer())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class MemoView(Base):
    """Журнал просмотров (§5): кто и когда открывал отправленную запись."""

    __tablename__ = "memo_views"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = tenant_column()
    memo_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("memos.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    viewed_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class MemoCounter(Base):
    """Последний выданный номер внутри отеля, вида и года (§3.2)."""

    __tablename__ = "memo_counters"

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True, default=current_tenant_id
    )
    kind: Mapped[MemoKind] = mapped_column(_string_enum(MemoKind, "memo_kind"), primary_key=True)
    year: Mapped[int] = mapped_column(Integer(), primary_key=True)
    last_number: Mapped[int] = mapped_column(Integer())


class MemoArchiveExport(Base):
    """Выгрузка архива месяца (spec 0088 §5): кто, какой месяц, когда, сколько записок,
    SHA-256 файла и доказательство подтверждения (шифртекст).

    `period_start`…`period_end` — границы месяца в UTC, по которым собран файл: карточка
    находит выгрузки своей записки по ним и пояс отеля для этого не читает.

    Выгрузка за период с отбором (§3.1, #1396) — `selection` (даты и отбор,
    `ArchiveSelection`) и `memo_ids` — какие записки вошли: отбор по службе автора на день
    выгрузки потом не повторить, поэтому карточка ищет себя в списке, а не по датам.
    `month` у неё — месяц первой даты: колонка остаётся NOT NULL ради старого образа."""

    __tablename__ = "memo_archive_exports"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = tenant_column()
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    month: Mapped[date] = mapped_column(Date())  # первое число месяца по поясу отеля
    period_start: Mapped[datetime] = mapped_column(UTCDateTime())
    period_end: Mapped[datetime] = mapped_column(UTCDateTime())
    memo_count: Mapped[int] = mapped_column(Integer())
    sha256: Mapped[str] = mapped_column(String(64))
    proof_ciphertext: Mapped[bytes] = mapped_column(LargeBinary())
    exported_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    # `none_as_null`: у файла месяца — SQL NULL, а не JSON `null`, иначе `IS NULL` его не найдёт.
    selection: Mapped[dict[str, Any] | None] = mapped_column(postgresql.JSONB(none_as_null=True))
    # Диалектный ARRAY: карточке нужен `@>` (`contains`), у общего ARRAY его нет.
    memo_ids: Mapped[list[uuid.UUID] | None] = mapped_column(postgresql.ARRAY(Uuid()))


class MemoDigestDay(Base):
    """Утреннее уведомление «Вас ждут N записок» (§14.3): сутки отеля, за которые рассылка
    прошла. Строка на отель, пишется после отправки — рестарт воркера в то же утро её
    не повторяет."""

    __tablename__ = "memo_digest_days"

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True, default=current_tenant_id
    )
    day: Mapped[date] = mapped_column(Date())  # сутки по поясу отеля
    sent_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
