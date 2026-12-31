"""Схемы модуля memos на границе (R-6): ввод черновика и действий, чтение записи.

Тексты в схемах чтения — расшифрованные: схему отдают только участнику записи
(§5), в логи она не идёт.
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime
from typing import Annotated, Final, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from hospitality.modules.memos.ack_schemas import AcknowledgementRead, ProofRead
from hospitality.modules.memos.attachment_schemas import MemoAttachmentRead, StagedFile
from hospitality.modules.memos.banquet_change_schemas import BanquetClosed
from hospitality.modules.memos.banquet_schemas import BanquetRead
from hospitality.modules.memos.deposit_schemas import (
    DecideIntent,
    DepositFields,
    DepositRecord,
    ShownRevision,
)
from hospitality.modules.memos.evidence_schemas import MemoEvidence
from hospitality.modules.memos.execution_schemas import ExecutionRead, ExecutionSummary
from hospitality.modules.memos.models import (
    DepositDecision,
    MemoKind,
    MemoStatus,
    SignatureResponse,
    SignatureRole,
)
from hospitality.modules.memos.revision_schemas import (
    MemoRevisionRead,
    RevisionApprovalRead,
    RevisionNoteRead,
    RevisionTaskRead,
)
from hospitality.modules.memos.selection_schemas import ArchiveSelection
from hospitality.platform.config_values import CATEGORY_KEY_PATTERN
from hospitality.platform.memo_routes_config import MemoRouteKind, PaymentMethod
from hospitality.platform.staff_confirm import ConfirmationMethod, ProofStatus

TITLE_MAX_CHARS: Final = 200
BODY_MAX_CHARS: Final = 6000
COMMENT_MAX_CHARS: Final = 1000  # комментарий получателя, вопрос и ответ (§3.4)
MAX_RECIPIENTS: Final = 15
# «На ознакомление» (§13.1): людей после раскрытия служб — защита от ошибки, не правило отеля.
MAX_ACKNOWLEDGERS: Final = 300
MAX_ACK_SERVICES: Final = 30
# Образец подписи: штрихи в квадрате 0…1000; больше — не рука, а мусор.
MAX_STROKES: Final = 64
MAX_STROKE_POINTS: Final = 4000

_Title = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=TITLE_MAX_CHARS)
]
_Body = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=BODY_MAX_CHARS)
]
_Comment = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=COMMENT_MAX_CHARS)
]


# Служба — ключ категории заявок (`it-support`), его формат и предел — у конфига отеля.
_ServiceKey = Annotated[str, StringConstraints(pattern=CATEGORY_KEY_PATTERN.pattern, max_length=63)]


class MemoDraftInput(BaseModel):
    """Черновик записки (§3.1): получатели — сотрудники с этапом; обязательных черновик
    добавит сам, поэтому пустой выбор сохранить можно — отправить нельзя. «На
    ознакомление» (§13.1) — службы целиком и люди; раскрывает службы отправка. Шаблон
    «Возврат депозита» (spec 0095 §3) — с полями `deposit` и без получателей: маршрут задан
    шаблоном. `monetary` — «Денежная записка» (§5.2, #1593): отправка требует вложение-основание.
    `payment_method` — «Как платить» у денежной записки с порядком (spec 0117 §4): без него
    черновик сохраняется, а отправка отказывает (`method_required`). `template_key` порядка
    выплаты (spec 0117 §4) — без получателей, ознакомления и отметки «Денежная записка», а
    заголовок пишется из порядка, что бы ни пришло в `title`. У черновика банкета (§6) из этого
    ввода берётся только текст: заводит его форма мероприятия (`banquets.create_banquet`)."""

    model_config = ConfigDict(frozen=True)

    template_key: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,39}$")
    title: _Title
    body: _Body
    recipient_ids: tuple[uuid.UUID, ...] = Field(default=(), max_length=MAX_RECIPIENTS)
    ack_service_keys: tuple[_ServiceKey, ...] = Field(default=(), max_length=MAX_ACK_SERVICES)
    ack_user_ids: tuple[uuid.UUID, ...] = Field(default=(), max_length=MAX_ACKNOWLEDGERS)
    deposit: DepositFields | None = None
    monetary: bool = False
    payment_method: PaymentMethod | None = None

    @field_validator("recipient_ids", "ack_service_keys", "ack_user_ids")
    @classmethod
    def _listed_once(cls, value: tuple[object, ...]) -> tuple[object, ...]:
        if len(set(value)) != len(value):
            raise ValueError("listed twice")
        return value


class ExplanationDraftInput(BaseModel):
    """Объяснительная (§6): по требованию (`demand_id`, адресат — затребовавший) или по
    своей инициативе (`addressee_id` — `senior` или `manager`) — ровно одно из двух."""

    model_config = ConfigDict(frozen=True)

    title: _Title
    body: _Body
    demand_id: uuid.UUID | None = None
    addressee_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _one_basis(self) -> Self:
        if (self.demand_id is None) == (self.addressee_id is None):
            raise ValueError("exactly one of demand_id and addressee_id is required")
        return self


class ExplanationText(BaseModel):
    """Правка черновика объяснительной и «Дополнить»: заголовок и текст. Адресата
    меняет только черновик без требования и не дополнение (§6)."""

    model_config = ConfigDict(frozen=True)

    title: _Title
    body: _Body
    addressee_id: uuid.UUID | None = None


class SendIntent(BaseModel):
    """Автор: «Отправить на подпись» (у объяснительной — «Подать»)."""

    model_config = ConfigDict(frozen=True)
    kind: Literal["send"] = "send"


class SignIntent(BaseModel):
    """Получатель своего этапа: «Подписать» (§3.4). `revision` — номер показанной редакции
    (обязателен у записки о возврате и у любой с редакциями, spec 0095 §5)."""

    model_config = ConfigDict(frozen=True)
    kind: Literal["sign"] = "sign"
    revision: ShownRevision = None


class ReturnIntent(BaseModel):
    """«На переделку» — записка закрыта и вернулась автору; комментарий обязателен."""

    model_config = ConfigDict(frozen=True)
    kind: Literal["return"] = "return"
    comment: _Comment
    revision: ShownRevision = None


class RejectIntent(BaseModel):
    """«Отказ» — записка закрыта; комментарий обязателен."""

    model_config = ConfigDict(frozen=True)
    kind: Literal["reject"] = "reject"
    comment: _Comment
    revision: ShownRevision = None


MemoIntent = Annotated[
    SendIntent | SignIntent | ReturnIntent | RejectIntent | DecideIntent,
    Field(discriminator="kind"),
]


class MemoText(BaseModel):
    """Вопрос получателя и ответ автора (§3.4): текст обязателен."""

    model_config = ConfigDict(frozen=True)
    text: _Comment


class PasskeyAnswer(BaseModel):
    """Ответ ключа устройства на окно подтверждения."""

    model_config = ConfigDict(frozen=True)
    challenge_id: str = Field(min_length=1, max_length=128)
    credential_json: str


class PasswordAnswer(BaseModel):
    """Пароль кабинета в том же окне; IP и токен устройства — бюджеты входа."""

    model_config = ConfigDict(frozen=True)
    challenge_id: str = Field(min_length=1, max_length=128)
    password: str
    client_ip: str
    device_token: str | None = None


class SignatureStrokes(BaseModel):
    """Образец подписи: штрихи пальцем, точки `[x, y]` в квадрате 0…1000."""

    model_config = ConfigDict(frozen=True)

    strokes: tuple[tuple[tuple[int, int], ...], ...] = Field(min_length=1, max_length=MAX_STROKES)

    @field_validator("strokes")
    @classmethod
    def _strokes_are_drawable(
        cls, value: tuple[tuple[tuple[int, int], ...], ...]
    ) -> tuple[tuple[tuple[int, int], ...], ...]:
        if sum(len(stroke) for stroke in value) > MAX_STROKE_POINTS:
            raise ValueError(f"signature has more than {MAX_STROKE_POINTS} points")
        for stroke in value:
            if not stroke:
                raise ValueError("empty stroke")
            if any(not (0 <= x <= 1000 and 0 <= y <= 1000) for x, y in stroke):
                raise ValueError("point outside 0..1000")
        return value


class SignatureImage(BaseModel):
    """Образец с фото (§4.1): чернила на прозрачном фоне. PNG собран сервером заново
    (`platform/file_signature.py`) — присланных байтов здесь нет. Байты — в JSON base64."""

    model_config = ConfigDict(frozen=True, ser_json_bytes="base64", val_json_bytes="base64")

    png: bytes = Field(min_length=1, repr=False)
    width: int = Field(gt=0)
    height: int = Field(gt=0)


# Вид образца — по его полям: `strokes` или `png`. Строки до #1881 — штрихи, как были.
SignatureDrawing = SignatureStrokes | SignatureImage


class SignatureSampleRead(BaseModel):
    id: uuid.UUID
    drawing: SignatureDrawing
    created_at: datetime


class SignatureRead(ProofRead):
    """Строка листа подписей (§5): автор или получатель со своим этапом. `response` None —
    ещё не ответил: ждут (его этап текущий), не дошла (этап дальше) или записка закрыта
    раньше. `comment` — комментарий «на переделку» и отказа. `signer_name`,
    `signer_job_title` — имя и должность на момент подтверждения (§5.1, #1335); у не
    подтвердившего — None, показ берёт нынешнее имя."""

    user_id: uuid.UUID
    role: SignatureRole
    stage: int | None
    response: SignatureResponse | None
    comment: str | None
    method: ConfirmationMethod | None
    signed_at: datetime | None
    sample: SignatureSampleRead | None
    signer_name: str | None = None
    signer_job_title: str | None = None
    # Решение ГМ на шаге «Решение» записки о возврате депозита (spec 0095 §4); `comment` — его.
    decision: DepositDecision | None = None
    # Редакция, которую подтвердила строка (spec 0095 §5): с более поздними подписавший её не
    # согласовывал. У записок без редакций — 1.
    revision: int = 1


class QuestionRead(BaseModel):
    """Вопрос получателя и ответ автора (§3.4); ответа ещё нет — None."""

    asked_by_id: uuid.UUID
    question: str
    asked_at: datetime
    answer: str | None
    answered_at: datetime | None


class ViewRead(BaseModel):
    user_id: uuid.UUID
    viewed_at: datetime


class MemoSummary(BaseModel):
    """Строка реестра (§5): без текста и листа."""

    id: uuid.UUID
    kind: MemoKind
    number: str | None
    status: MemoStatus
    title: str
    author_id: uuid.UUID
    # Адресат — только у объяснительной; у записки — None.
    addressee_id: uuid.UUID | None
    created_at: datetime
    sent_at: datetime | None
    updated_at: datetime
    # Этап, на котором записка стоит или остановилась (§3.3); у черновика — None.
    current_stage: int | None
    # Получатели — для поиска реестра по имени участника (§5) и «Кому» (последний этап).
    recipient_ids: list[uuid.UUID]
    final_recipient_ids: list[uuid.UUID]
    # С какого времени запись стоит на нынешнем шаге (§14.1): на этапе — с прихода на него,
    # на вопросе — с вопроса; закрытая и черновик — None. По нему идёт «Ждут меня».
    waiting_since: datetime | None = None
    # Шаблон записки — свой статус и шаги у «Возврата депозита» (spec 0095 §8); None — свободная.
    template_key: str | None = None
    # Записка с порядком (spec 0117 §4–§5): способ денежной, названия шагов подписи по номеру
    # строки листа (11, 12, …) и где исполнение; у остальных — None и пусто.
    payment_method: PaymentMethod | None = None
    # Записка о выплате (spec 0117 §9): сведения о заработке — без «На ознакомление» и «Оформить».
    payout: bool = False
    # Вид порядка: денежная, выплата или одна из трёх записок банкета (§6); без порядка — None.
    route_kind: MemoRouteKind | None = None
    # «По банкету отказ»: номера отказанных записок того же мероприятия — всем, кто видит эту.
    banquet_rejected: list[str] = []
    route_titles: dict[int, str] = {}
    execution: ExecutionSummary | None = None
    # Сколько файлов приложено — скрепка в строке реестра (§5).
    attachments_count: int = 0
    # Утверждающие, ещё не подтвердившие правку после своей подписи (spec 0095 §5.2): записка ждёт
    # их; на доработке и у закрытой — пусто.
    unapproved_ids: list[uuid.UUID] = []


class ArchiveExportRead(ProofRead):
    """Выгрузка архива, в которую вошла запись, — участнику (spec 0088 §5): подтвердить за
    хранителя мог задавший его пароль по ссылке, поэтому способ и сброс пароля названы."""

    month: date  # первое число месяца
    user_id: uuid.UUID
    exported_at: datetime
    method: ConfirmationMethod
    # Скачал суперадмин отеля — хранитель по умолчанию (#1358): кабинет называет его
    # «Суперадмин», в списке сотрудников его нет.
    by_superadmin: bool = False
    # Выгрузка за период с отбором (§3.1, #1396); None — файл месяца `month`.
    selection: ArchiveSelection | None = None


class MemoCard(MemoSummary):
    """Карточка (§5): текст, лист подписей, решение, просмотры."""

    body: str
    based_on_id: uuid.UUID | None
    # Номер записки, взамен которой эта («взамен СЗ-2026/14», §3.6); у объяснительной —
    # первой, которую эта дополняет (§6.4).
    based_on_number: str | None = None
    # Номер записки, отправленной взамен этой; ещё не отправлена или у объяснительной — None.
    replaced_by_number: str | None = None
    # Объяснительная по требованию — его id (`get_demand`: срок, получение, §6).
    demand_id: uuid.UUID | None = None
    submitted_at: datetime | None
    decided_at: datetime | None
    withdrawn_at: datetime | None
    signatures: list[SignatureRead]
    questions: list[QuestionRead] = []
    # Вложения в порядке «Приложений» (§5.2); сумма — от байтов хранилища.
    attachments: list[MemoAttachmentRead] = []
    # Отметка автора «Денежная записка» (§5.2, #1593) — черновик показывает её отмеченной.
    monetary: bool = False
    # Последние просмотры (`reading.MAX_VIEWS_READ`) по времени и их общее число.
    views: list[ViewRead]
    views_total: int = 0
    # Текст и вложения в базе те же, что были при отправке (хэш на момент отправки сходится).
    content_intact: bool
    # Кто и когда скачал архив месяца с этой запиской (spec 0088 §5).
    archive_exports: list[ArchiveExportRead] = []
    # «На ознакомление» (§13): лист — автору и подписантам целиком, ознакомляемому — своя
    # строка; выбор черновика и последнее «Напомнить» — автору и подписантам.
    acknowledgements: list[AcknowledgementRead] = []
    ack_service_keys: list[str] = []
    ack_user_ids: list[uuid.UUID] = []
    ack_reminded_at: datetime | None = None
    # Последнее «Напомнить» нынешнего шага (§14.4); раньше его начала или не было — None.
    reminded_at: datetime | None = None
    # «Возврат депозита» (spec 0095 §3): поля и расчёт — после отправки тот, что подписан.
    # С редакциями (§5) `title`, `body`, `deposit` и `attachments` — последней редакции, `revision`
    # — её номер, `revisions` — все по номеру, с первой (у записки без редакций — пусто).
    deposit: DepositRecord | None = None
    revision: int = 1
    revisions: list[MemoRevisionRead] = []
    # Кому из утверждающих подтвердить правку, сделанную после его подписи, и кто подтвердил (§5.2).
    approvals: list[RevisionApprovalRead] = []
    # Открытая доработка (`revising`) и примечания всех доработок — участникам хода, не
    # ознакомляемым (как вопросы).
    revision_task: RevisionTaskRead | None = None
    revision_notes: list[RevisionNoteRead] = []
    # Файлы, приложенные вошедшим к ещё не сданной редакции (§5.2): другим их не видно.
    staged_files: list[StagedFile] = []
    # Исполнение целиком — участникам, не ознакомляемым (spec 0117 §9).
    execution: ExecutionRead | None = None
    # Мероприятие и расчёт записки банкета (spec 0117 §6): у отправленной — подписанные.
    banquet: BanquetRead | None = None
    # Мероприятие изменили или отменили — записка закрыта вместе с ним; в архиве — None.
    banquet_closed: BanquetClosed | None = None


class ArchivedMemo(MemoCard):
    """Завершённая записка в архиве месяца (spec 0088 §4): карточка без просмотров, зато
    с доказательствами подписей для проверки без программы (§4.1)."""

    completed_at: datetime
    evidence: MemoEvidence


class UnfinishedMemo(BaseModel):
    """Отправлена до конца месяца и не завершена на день выгрузки — без текста (§4)."""

    number: str
    status: MemoStatus
    sent_at: datetime


class MonthArchive(BaseModel):
    """Архив месяца по поясу отеля (spec 0088 §4) или выгрузка за период с отбором (§3.1);
    порядок строк — по времени отправки."""

    month: date  # первое число месяца; у выгрузки — месяц её первой даты
    memos: list[ArchivedMemo]
    unfinished: list[UnfinishedMemo]
    selection: ArchiveSelection | None = None


class ArchiveExportDetail(ArchiveExportRead):
    """Строка журнала выгрузок — хранителю: число записок и сумма файла (§5)."""

    memo_count: int
    sha256: str


class ArchiveMonth(BaseModel):
    """Закончившийся месяц во вкладке хранителя (spec 0088 §3): записок нет — ноль."""

    month: date  # первое число месяца
    memo_count: int
    exports: list[ArchiveExportDetail]


class ArchiveFile(BaseModel):
    """Собранный файл: отдаётся один раз и на сервере не остаётся (spec 0088 §5)."""

    content: bytes = Field(repr=False)
    sha256: str
    memo_count: int
    export_id: uuid.UUID
    # Скачал суперадмин (#1358) — кабинет шлёт пуш менеджерам отеля.
    by_superadmin: bool = False


class MemoParticipants(BaseModel):
    """Участники записи без текста — кому слать пуш о шаге (§3); вид — какой текст пуша."""

    id: uuid.UUID
    kind: MemoKind
    # Номер — в пуше «Вам на ознакомление: {номер}» (§13.3); у черновика — None.
    number: str | None = None
    status: MemoStatus
    author_id: uuid.UUID
    addressee_id: uuid.UUID | None
    current_stage: int | None
    # Получатели текущего этапа, ещё не ответившие (§3.3) — им пуш «ждёт подписи».
    waiting_ids: list[uuid.UUID]
    # Получатели, подписавшие на любом этапе, каждый один раз (§3.4, #1871) — им пуш о возврате
    # и отказе; строка вернувшего и отказавшего — не подпись.
    signed_ids: list[uuid.UUID] = []
    # Кто задал последний вопрос (§3.4) — ему пуш об ответе.
    last_asker_id: uuid.UUID | None
    # Выданные на ознакомление и ещё не отметившие (§13.3) — им пуш «Вам на ознакомление».
    ack_waiting_ids: list[uuid.UUID] = []
    # Открытая доработка записки (spec 0095 §5): кто поручил и кому — пуши о сдаче, «Забрать» и
    # примечаниях.
    revision_assigned_by_id: uuid.UUID | None = None
    revision_assignee_ids: list[uuid.UUID] = []
    # Утверждающие, кому подтвердить последнюю редакцию сейчас (§5.2), — им пуш «подтвердите».
    approver_ids: list[uuid.UUID] = []
    # Шаблон — у «Возврата депозита» пуш шага «Решение» свой (spec 0095 §8).
    template_key: str | None = None
    # Люди открытого шага исполнения (spec 0117 §5) — им пуш «ждёт исполнения».
    executor_ids: list[uuid.UUID] = []


class MemoBox(enum.StrEnum):
    """Вкладки реестра (§5)."""

    WAITING = "waiting"  # «Ждут меня»: подписать, ответить на вопрос, отметить ознакомление
    MINE = "mine"  # «Мои»: я автор
    ALL = "all"  # «Все»: я участник


class DemandState(enum.StrEnum):
    """Где требование объяснения (§6): что видят затребовавший и сотрудник."""

    AWAITING_RECEIPT = "awaiting_receipt"  # «Получение не подтверждено — вручите лично»
    OPEN = "open"  # получено, срок идёт
    EXPIRED = "expired"  # срок прошёл, поданной объяснительной нет
    EXPLAINED = "explained"  # подана хотя бы одна объяснительная


class DemandExplanation(BaseModel):
    """Объяснительная по требованию в его карточке; черновик видит только автор."""

    id: uuid.UUID
    number: str | None
    status: MemoStatus
    sent_at: datetime | None
    # Подана после срока — с фактическим временем, это её право (§6.4).
    late: bool


class DemandSummary(BaseModel):
    """Требование объяснения (§6): кто, у кого, получение и срок."""

    id: uuid.UUID
    demanded_by_id: uuid.UUID
    employee_id: uuid.UUID
    created_at: datetime
    received_at: datetime | None
    # Конец второго рабочего дня после дня получения по поясу отеля (§6.3).
    due_at: datetime | None
    state: DemandState


class DemandCard(DemandSummary):
    """Карточка требования: способ подтверждения получения и объяснительные по нему."""

    received_method: ConfirmationMethod | None
    # Сходится ли доказательство получения (как у строки листа подписей).
    received_proof_status: ProofStatus | None
    # Особые случаи сброса пароля — как у строки листа (`SignatureRead`, §4).
    received_password_reset_at: datetime | None = None
    received_key_reset_revoked_at: datetime | None = None
    received_key_bound_after_reset_at: datetime | None = None
    explanations: list[DemandExplanation]
