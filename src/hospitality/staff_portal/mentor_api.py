"""Действия «Наставника» в кабинете: поток ответа, экзамен, «Начать заново», загрузка
кодекса, «Обнулить статистику» (spec 0048 §5–7, §12; issue #492, PR 4 серии; #779).

Канон `catalog_api.py`: CSRF-щит `browser.require_json_same_origin`, личность —
`staff_auth.require_role`, раздел выключен у отеля — 404. Ответ модели идёт
потоком `text/event-stream` (§5.1): события `delta` {text}…, затем `done`
{answer, sources} или `error` {code, message}. Ошибка хода (кодекс не загружен,
лимит дня, модель не отвечает, вопрос «Тренировки» уже проверен) — событие
`error` с текстом сотруднику (§7, `mentor.error_text`), неожиданная — тоже `error`,
«Наставник сейчас не отвечает», а в лог — ERROR; отказы, которых сотрудник сам не
исправит, идут в счёт линии алертера ERR-OPS-021 (`mentor_failures.py`, #1050);
пустой, слишком длинный или с NUL текст — 422 до потока (ревью PR #512, Н-11; #531).

Ушёл сотрудник посреди ответа — ход доводит текущую фазу и закрывается на
ближайшем куске (`MentorStreamResponse`, #531): посреди ответа модели шлюз пишет
вызов `aborted` со стоимостью резерва, и диалог не меняется (ADR-024 §5); ответ,
показанный целиком, записывается.
`user_id` в логах этих маршрутов не пишется: по `correlation_id` он связал бы
оценку «Тренировки» с сотрудником (ревью PR #512, Н-17; PII_REGISTRY); исключение —
отказ дневного лимита ходов (`mentor_limit.py`).
Скрипт страницы — `static/mentor_chat.js` (экзамен — ещё `static/mentor_exam.js`),
кодекса — `static/mentor_codex.js`.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
from functools import partial
from typing import Annotated, Final

import anyio
from fastapi import APIRouter, Depends, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from hospitality.ai.mentor import ask as mentor_ask
from hospitality.ai.mentor import codex_upload
from hospitality.ai.mentor import exam as mentor_exam
from hospitality.ai.mentor import quiz as mentor_quiz
from hospitality.ai.mentor.common import MAX_MESSAGE_CHARS, MentorEvent, MentorProviders
from hospitality.modules.mentor import api as mentor_api
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.body_limit import raise_body_limit
from hospitality.shared.errors import INTERNAL_ERROR_CODE, AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.pii import mask_payment_card_numbers
from hospitality.staff_portal import (
    mentor,
    mentor_language,
    mentor_translation,
    mentor_voice,
    mentor_words,
)
from hospitality.staff_portal.browser import require_json_same_origin
from hospitality.staff_portal.mentor_failures import expected_failure, unexpected_failure
from hospitality.staff_portal.mentor_limit import within_turn_limit

logger = get_logger(module=__name__)

router = APIRouter(prefix="/{tenant_slug}/api/mentor", tags=["staff-portal"])

# Загрузка кодекса: у «Наставника» 13 файлов и ~600 КБ текста; пределы — с запасом
# (знаков — на все файлы вместе).
MAX_CODEX_FILES: Final = 60
MAX_CODEX_FILE_CHARS: Final = 3_000_000
# Тело загрузки больше общего предела (1 МиБ, `shared/body_limit.py`): знак в JSON — до
# 4 байт UTF-8, плюс имена файлов. Поднимается только после CSRF и роли менеджера (#968).
CODEX_BODY_MAX_BYTES: Final = 4 * MAX_CODEX_FILE_CHARS + 64 * 1024
# Главы нумеруются подряд с 1; у «Наставника» их меньше сотни.
MAX_CHAPTER_NUMBER: Final = 10_000


def get_mentor_providers() -> MentorProviders:
    """Боевые провайдеры шлюза; тесты подменяют их Fake-адаптерами (ADR-007)."""
    return MentorProviders()


Providers = Annotated[MentorProviders, Depends(get_mentor_providers)]
RoleDependency = Callable[[Request], Awaitable[StaffContext]]


def _without_nul(value: str) -> str:
    """NUL Postgres в тексте не хранит: запись после оплаченного ответа упала бы (#531)."""
    if "\x00" in value:
        raise ValueError("нулевой символ в тексте")
    return value


class MessageBody(BaseModel):
    """Вопрос или ответ «Тренировки»: пустой, длиннее предела или с NUL — 422 (Н-11, #531).

    Номер карты в тексте маскируется здесь, до модели и до записи диалога (NG-3, канон
    `shared/pii.py`; ревью PR #512, Н-15) — у всех ходов, что берут это тело.
    """

    model_config = ConfigDict(extra="forbid")

    message: str = Field(max_length=MAX_MESSAGE_CHARS)

    @field_validator("message")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        text = _without_nul(value).strip()
        if not text:
            raise ValueError("пустой текст")
        return mask_payment_card_numbers(text)


class QuizNewBody(BaseModel):
    """Тема «Нового вопроса»: глава, свободный текст или ничего (§5.5).

    Номер главы ограничен сверху: больше `Integer` — ошибка запроса к БД (#531).
    """

    model_config = ConfigDict(extra="forbid")

    chapter_number: int | None = Field(default=None, ge=1, le=MAX_CHAPTER_NUMBER)
    text: str | None = Field(default=None, max_length=200)

    @field_validator("text")
    @classmethod
    def _no_nul(cls, value: str | None) -> str | None:
        # Тема уходит в OpenAI текстом поиска — номер карты маскируется, как в `MessageBody`.
        return None if value is None else mask_payment_card_numbers(_without_nul(value))


class ExamStartBody(BaseModel):
    """Экзамен для себя (§12) — глава или весь кодекс (`None`); назначенный (spec 0072 §3) —
    `assignment_id`, и тогда главы нет: тема — у назначения."""

    model_config = ConfigDict(extra="forbid")

    chapter_number: int | None = Field(default=None, ge=1, le=MAX_CHAPTER_NUMBER)
    assignment_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _one_topic(self) -> ExamStartBody:
        if self.assignment_id is not None and self.chapter_number is not None:
            raise ValueError("тема назначенного экзамена — у назначения")
        return self


class ExamNextBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    attempt_id: uuid.UUID


class ExamAnswerBody(MessageBody):
    """Ответ экзамена — с попыткой и номером хода, которые видел сотрудник (§12)."""

    attempt_id: uuid.UUID
    turn: int = Field(ge=1, le=1_000)


class ResetBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: mentor_api.ConversationMode


class CodexFileBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=255)
    text: str = Field(max_length=MAX_CODEX_FILE_CHARS)


class CodexUploadBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    files: list[CodexFileBody] = Field(min_length=1, max_length=MAX_CODEX_FILES)

    @field_validator("files")
    @classmethod
    def _total_size(cls, files: list[CodexFileBody]) -> list[CodexFileBody]:
        if sum(len(f.text) for f in files) > MAX_CODEX_FILE_CHARS:
            raise ValueError(f"кодекс длиннее {MAX_CODEX_FILE_CHARS} знаков")
        return files


class CodexUploadedView(BaseModel):
    title: str
    article_count: int


async def _actor(request: Request, role: RoleDependency = mentor.any_role) -> StaffContext:
    """CSRF и личность — до всего; затем раздел у отеля: выключен — 404."""
    require_json_same_origin(request)
    staff = await role(request)
    await mentor.require_section(staff)
    return staff


class MentorStreamResponse(StreamingResponse):
    """Поток ответа, который останавливается между кусками, а не посреди фазы хода.

    Starlette при ASGI 2.3 (uvicorn 0.54) отменяет обработчик в момент ухода
    клиента — отмена била в запрос к БД, эмбеддинг или резюме: SQLAlchemy писал
    ERROR, Sentry получал событие с текстом вопроса, вызов шлюза оставался без
    строки журнала (#531). Здесь уход только отмечается; ход доводит текущую фазу
    и закрывается на ближайшем куске — генератор получает `GeneratorExit` на
    `yield`, и шлюз пишет оборванный поток `aborted` (ADR-024 §5). Закрытие — сразу,
    пока контекст запроса жив: сборщик мусора финализировал бы ход вне тенанта.
    """

    body_iterator: AsyncGenerator[str, None]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        gone = anyio.Event()
        completed = False
        try:
            async with anyio.create_task_group() as watcher:
                # Как у Starlette: сервер ASGI 2.4 сообщает об уходе ошибкой `send`,
                # до 2.4 (uvicorn) — только сообщением `http.disconnect`.
                if _spec_version(scope) < (2, 4):
                    watcher.start_soon(_wait_for_disconnect, receive, gone)
                completed = await self._send_until_gone(send, gone)
                watcher.cancel_scope.cancel()
        except* OSError:
            completed = False  # клиент ушёл, сервер ASGI 2.4 сказал это ошибкой `send`
        finally:
            await self.body_iterator.aclose()
        if not completed:
            logger.info("mentor_stream_client_gone")

    async def _send_until_gone(self, send: Send, gone: anyio.Event) -> bool:
        """`True` — поток отдан до конца; `False` — клиент ушёл раньше."""
        await send(
            {"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers}
        )
        async for chunk in self.body_iterator:
            if gone.is_set():
                return False
            body = chunk.encode(self.charset)
            await send({"type": "http.response.body", "body": body, "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})
        return True


def _spec_version(scope: Scope) -> tuple[int, ...]:
    return tuple(map(int, scope.get("asgi", {}).get("spec_version", "2.0").split(".")))


async def _wait_for_disconnect(receive: Receive, gone: anyio.Event) -> None:
    while (await receive())["type"] != "http.disconnect":
        pass
    gone.set()


def _frame(kind: str, payload: dict[str, object]) -> str:
    return f"event: {kind}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


async def _events(
    events: AsyncGenerator[MentorEvent, None],
    flow: str,
    error_text: Callable[[AppError], str],
    unavailable: str,
) -> AsyncGenerator[str, None]:
    async with aclosing(events) as stream:
        try:
            async for event in stream:
                yield _frame(event.type, event.model_dump(mode="json", exclude={"type"}))
        except AppError as error:
            expected_failure(flow, error)  # WARNING: ожидаемый отказ хода
            yield _frame("error", {"code": error.code, "message": error_text(error)})
        except Exception as error:
            # Ответ уже начат (200 ушёл) — обработчик 500 сюда не дотянется. Сотруднику —
            # событие `error`; в лог — ERROR с типом и местом, без текста (#1050).
            unexpected_failure(flow, error)
            yield _frame("error", {"code": INTERNAL_ERROR_CODE, "message": unavailable})


def _turn(
    staff: StaffContext,
    events: AsyncGenerator[MentorEvent, None],
    flow: str,
    language: mentor_api.LearnerLanguage = mentor_words.RU,
) -> MentorStreamResponse:
    """Ход с моделью: поток в счёт дневного лимита сотрудника; отказ — на языке занятия."""
    return stream_response(
        within_turn_limit(staff, events),
        flow,
        error_text=partial(mentor.error_text, language=language),
        unavailable=mentor_words.ERRORS[language]["unavailable"],
    )


def stream_response(
    events: AsyncGenerator[MentorEvent, None],
    flow: str,
    *,
    error_text: Callable[[AppError], str] = mentor.error_text,
    unavailable: str = mentor.UNAVAILABLE_TEXT,
) -> MentorStreamResponse:
    """Ход как `text/event-stream`; тексты отказов — раздела хода («Предложить идею» — свои)."""
    return MentorStreamResponse(
        _events(events, flow, error_text, unavailable),
        media_type="text/event-stream",
        # no-store — ответ несёт текст диалога; X-Accel-Buffering — прокси не копит поток.
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.post("/ask", response_class=StreamingResponse)
async def ask(request: Request, body: MessageBody, providers: Providers) -> MentorStreamResponse:
    """«Спросить»: ответ по статьям кодекса потоком (§5.1–5.4)."""
    staff = await _actor(request)
    return _turn(staff, mentor_ask.ask(staff.user_id, body.message, providers=providers), "ask")


@router.post("/quiz/new", response_class=StreamingResponse)
async def quiz_new(
    request: Request, body: QuizNewBody, providers: Providers
) -> MentorStreamResponse:
    """«Новый вопрос» «Тренировки» потоком (§5.5); с голосом «Любая тема» — сначала
    утверждённые главы (spec 0110 §3.2), по-казахски — сначала проверенные переводы (spec 0116
    §5): казахского голоса пока нет."""
    staff = await _actor(request)
    config = await mentor.require_section(staff)
    topic = mentor_quiz.QuizTopic(chapter_number=body.chapter_number, text=body.text)
    language = (await mentor_language.lesson_language(staff.user_id, config)).chosen
    return _turn(
        staff,
        mentor_quiz.new_quiz_question(
            staff.user_id,
            topic,
            providers=providers,
            approved_first=language is mentor_words.RU and mentor_voice.open_for(staff, config),
            language=language,
        ),
        "quiz_question",
        language,
    )


@router.post("/quiz/answer", response_class=StreamingResponse)
async def quiz_answer(
    request: Request, body: MessageBody, providers: Providers
) -> MentorStreamResponse:
    """«Проверить» ответ «Тренировки» потоком (§5.5); вопроса нет — событие `error`."""
    staff = await _actor(request)
    config = await mentor.require_section(staff)
    return _turn(
        staff,
        mentor_quiz.check_quiz_answer(
            staff.user_id,
            body.message,
            providers=providers,
            kazakh_on=mentor_translation.kazakh_on(config),
        ),
        "quiz_check",
        (await mentor_language.lesson_language(staff.user_id, config)).chosen,
    )


@router.post("/exam/start")
async def exam_start(request: Request, body: ExamStartBody) -> mentor_exam.ExamProgress:
    """«Начать экзамен» (§12): попытка со снимком настроек отеля; идущая — брошена.
    Назначенный — только своим службам: снят или не для них — 409 ERR-MENTOR-006."""
    staff = await _actor(request)
    config = await mentor.require_section(staff)
    if body.assignment_id is not None:
        attempt = await mentor_api.start_assigned_exam(
            staff.user_id,
            body.assignment_id,
            service_keys=staff.service_keys,
            question_count=config.mentor_exam_question_count,
            pass_percent=config.mentor_exam_pass_percent,
        )
    else:
        attempt = await mentor_api.start_exam(
            staff.user_id,
            chapter_number=body.chapter_number,
            question_count=config.mentor_exam_question_count,
            pass_percent=config.mentor_exam_pass_percent,
        )
    return mentor_exam.ExamProgress.of(attempt)


@router.post("/exam/next", response_class=StreamingResponse)
async def exam_next(
    request: Request, body: ExamNextBody, providers: Providers
) -> MentorStreamResponse:
    """Следующий вопрос экзамена потоком; вопрос уже открыт — событие `error`."""
    staff = await _actor(request)
    return _turn(
        staff,
        mentor_exam.next_exam_question(staff.user_id, body.attempt_id, providers=providers),
        "exam_question",
    )


@router.post("/exam/answer", response_class=StreamingResponse)
async def exam_answer(
    request: Request, body: ExamAnswerBody, providers: Providers
) -> MentorStreamResponse:
    """Проверка ответа экзамена потоком; в `done` — счёт хода или итог попытки."""
    staff = await _actor(request)
    return _turn(
        staff,
        mentor_exam.check_exam_answer(
            staff.user_id,
            body.message,
            attempt_id=body.attempt_id,
            turn=body.turn,
            providers=providers,
        ),
        "exam_check",
    )


@router.post("/reset")
async def reset(request: Request, body: ResetBody) -> dict[str, bool]:
    """«Начать заново» (§5.6): диалог режима целиком — только свой."""
    staff = await _actor(request)
    deleted = await mentor_api.delete_conversation(staff.user_id, body.mode)
    logger.info("mentor_conversation_reset", mode=body.mode.value, deleted=deleted)
    return {"deleted": deleted}


@router.post("/codex")
async def upload_codex(request: Request, providers: Providers) -> CodexUploadedView:
    """Загрузить кодекс (менеджер, §6): ошибка разметки — 422 ERR-MENTOR-001, старый остаётся.

    Тело читается здесь, а не параметром: FastAPI разобрал бы его до CSRF и роли (#968).
    """
    staff = await _actor(request, mentor.manager_role)
    body = await _codex_body(request)
    info = await codex_upload.upload_codex(
        [mentor_api.CodexFile(name=f.name, text=f.text) for f in body.files],
        uploaded_by_user_id=staff.user_id,
        providers=providers,
    )
    return CodexUploadedView(title=info.title, article_count=info.article_count)


async def _codex_body(request: Request) -> CodexUploadBody:
    raise_body_limit(request, CODEX_BODY_MAX_BYTES)
    raw = await request.body()
    try:
        return CodexUploadBody.model_validate_json(raw)
    except ValidationError as exc:
        # Канонический 422 (`shared/errors.py`), как у параметра-модели.
        raise RequestValidationError(exc.errors()) from exc


@router.post("/stats/reset")
async def reset_stats(request: Request) -> dict[str, int]:
    """«Обнулить статистику» (менеджер, §6): все оценки «Тренировки» отеля."""
    await _actor(request, mentor.manager_role)
    return {"deleted": await mentor_api.reset_quiz_stats()}
