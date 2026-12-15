"""Оркестратор диалога (Task 0015/0017.1, FOUNDATION §7.1).

Единая точка обработки сообщения гостя: собирает запрос (промпт + инструменты
под тенанта), зовёт LLM через `ai/gateway`, исполняет объявленный инструмент и
возвращает типизированный исход. Бизнес-логики не содержит (P-5): создание
заявки живёт в `modules/requests`, оркестратор лишь её вызывает.

Подтверждение (P-9) — структурный гейт, не текст промпта. Два пути:

- Обычный ход (`pending_action is None`): инструмент класса `confirm_guest` НЕ
  исполняется на первом предложении — возвращается `awaiting_confirmation` с
  `pending_action`; вызывающая сторона (канал, Task 0016/0017) хранит его в
  `conversations.pending_action` и передаёт обратно на следующем ходу.
  Исключение — вызов, на котором гейт уже удовлетворён самим сообщением гостя
  (срочная заявка, `registry.confirmation_waived`): он исполняется сразу
  (ADR-018, spec 0034 §5). Второй раз тот же вопрос гость тоже не получает:
  ответил «да» на него же — исполняется (`repeated_confirmation`, #858).
- Ход подтверждения (`pending_action` передан): оркестратор НЕ полагается на
  ре-эмиссию tool_use моделью (баг issue #31 — Haiku повторяет вызов
  нестабильно). Вместо этого — структурная классификация ответа гостя
  принудительным вызовом служебного инструмента `resolve_confirmation`
  (`forced_tool`, свободный текст невозможен): `confirm` → исполнить
  СОХРАНЁННЫЙ `pending_action` (tool_name + arguments); `decline` → гейт
  гаснет; `other` (передумал/правка) → сообщение обрабатывается как новый
  запрос. Детали — docs/specs/0017.1-deterministic-confirmation.md.

Ошибки провайдера (`AppError` ERR-AI-001/002/003) и неполный ответ модели
(ERR-AI-007 — оборван лимитом и после повтора или отказ, #236) НЕ глотаются —
деградация при недоступности LLM (§7.8) — забота канала. Ошибку исполнения инструмента
(ERR-AI-004 и т.п.) оркестратор превращает в эскалацию к человеку, а не в 5xx:
исход `NEEDS_HUMAN` несёт `EscalationContext` (spec 0022, issue #36) — по нему
канал публикует `conversation.escalated`, и staff-чат реально узнаёт о госте.
"""

from __future__ import annotations

import enum
import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any, Final

from hospitality.ai import repeated_confirmation, reply_language_gate
from hospitality.ai.city_guide import city_guide_block
from hospitality.ai.concierge_city import concierge_city_block
from hospitality.ai.escalation import EscalationContext, EscalationReason
from hospitality.ai.gateway import api as gateway
from hospitality.ai.gateway.api import (
    Deadline,
    LlmMessage,
    LlmProvider,
    LlmRequest,
    LlmResponse,
    ToolCall,
    ToolSpec,
)
from hospitality.ai.prompts import load_prompt
from hospitality.ai.reception_fact import hotel_facts_for_turn
from hospitality.ai.stay_extension import stay_extension_block
from hospitality.ai.tools import escalate_to_staff, registry, remind_about_request
from hospitality.ai.tools.base import ActiveRequest, ConfirmationClass, ToolTurnContext
from hospitality.ai.tools.create_service_request import ERR_AI_INVALID_TOOL_CALL
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import (
    HotelFact,
    TenantConfig,
    hotel_facts_total_chars,
    load_tenant_config,
)
from hospitality.shared.config import get_settings
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_confirmation_gate_waived
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

# Версия промпта — в имени файла (§7.5). Смена версии — отдельная строка + evals.
# v2 (Task 0017.1): промпт на английском, жёсткое правило языка первой строкой,
# предложение действия — всегда вопрос (2 дефекта bake-off'а, DISCUSSION_LOG).
# v3 (баг #71): v2 учил модель, что вызов инструмента = отправка заявки службе
# («submitted after the guest confirms»), поэтому Haiku придерживал tool_use до
# «да» — а на ходе «да» pending_action не было, и заявка не создавалась никогда
# (на английском воспроизводилось 0/4, гейт не вооружался). v3 переформулирует:
# вызов инструмента лишь ЧЕРНОВИК (ничего не отправляет — это делает система
# после подтверждения), поэтому модель обязана звать инструмент на том же ходу,
# где предлагает заявку. Замер на Haiku: v2 en 0/4, kk 3/4 → v3 24/24 (6 языков).
# v4 (spec 0025, issue #40): + блок Active service requests (снапшот открытых
# заявок диалога, добавляет оркестратор): статус — из списка, просьба, уже
# покрытая открытой заявкой, — не дубль; отмена — только инструментом
# cancel_service_request и только для заявок из списка.
# v5 (spec 0036, issue #333): + раздел «What you know about this hotel» —
# правила чтения блока Hotel facts (справочник отеля из конфига тенанта,
# добавляет оркестратор): отвечать из факта; числа, коды и пароли —
# дословно; временный факт называть временным; не выводить ответ из соседних
# фактов. Плюс правило смешанного хода: если ход и отвечает на покрытый фактом
# вопрос, и предлагает действие, ответ идёт ПЕРВЫМ внутри
# `confirmation_question` — свободный текст на таком ходу гость не увидит
# (гейт P-9 отдаёт ему именно аргумент инструмента), и без правила ответ
# пропал бы молча.
# v6 (spec 0040, issue #101): + раздел «Calling a staff member» — обещание
# человека только вызовом `escalate_to_staff`; предложение («позвать
# сотрудника?») — ещё не вызов, звать на согласии гостя или на прямой просьбе.
# Убрано «say honestly that you will check with a staff member»: это обещание
# само по себе.
# v7 (spec 0036 §6, issue #334): вторая половина знаний поверх v6 — ветка
# «факта нет»: сказать честно, указать на РЕСЕПШЕН и на том же ходу вызвать
# `report_unanswered_question`; сотрудника на вопрос об отеле не предлагать:
# с `escalate_to_staff` каждое принятое предложение — карточка, а «есть ли
# утюг» — самый частый вопрос первого дня в отеле на 350 номеров.
# Вопрос об отеле без факта убран и из списка «предложи сотрудника» раздела
# `# Calling a staff member`, а первый буллет `# What you must not do` отдаёт
# цены, правила и часы справочнику: иначе на один вопрос два указания, а
# приоритета у правил промпта нет. До v7 эти правки жили в v5 незамерженного
# PR #344; v6 вышел раньше, поэтому они — новой версией, а не правкой v6.
# v8 (spec 0070 §4, issue #834): первый пункт «The guest's active requests» —
# на вопрос о своей открытой заявке модель зовёт `remind_about_request` с её id
# и пишет реплику в его аргумент; кого звать, решает код. Статус — словами
# блока (#862), а не значениями enum, которых модель больше не видит.
# v9 (spec 0078 §5, issue #90): несколько просьб в одном сообщении — по вызову
# на каждую на том же ходу, вопрос каждого — только о своей заявке (склеивает
# код); нужда без службы не исчезает — фраза «поможет ресепшен» первой в
# вопросе первого вызова, без предложения сотрудника.
PROMPT_NAME = "concierge_v9"
# v2 (spec 0025): реплика подтверждения генерализована под второе действие —
# «заявка отменена», а не только «передана службе» (v1 писался под создание).
CONFIRMATION_PROMPT_NAME = "confirmation_gate_v2"

# Служебный инструмент гейта P-9 — НЕ AI-способность: в реестр (§7.3) не входит,
# сервисов ядра не вызывает. Модель обязана вызвать его на ходе подтверждения.
CONFIRMATION_TOOL_NAME = "resolve_confirmation"

# Служебный сигнал «в справочнике отеля нет ответа» (spec 0036 §6, issue #334) —
# тот же класс, что и вердикт гейта выше: сервиса ядра не зовёт, в отеле ничего
# не меняет, в реестр §7.3 не входит, схему собирает оркестратор, исполнения нет.
# Детерминированного признака «модель не знала ответа» в системе нет — текстовая
# реплика структурно неотличима от любой другой, — поэтому признак объявляется
# контрактом (P-7).
UNANSWERED_QUESTION_TOOL_NAME = "report_unanswered_question"

# Предел длины строки справочника. Одно число на три места (P-12): `maxLength`
# схемы, обрезка разбора и колонка `unanswered_questions.question` VARCHAR(200).
UNANSWERED_QUESTION_MAX_CHARS: Final = 200

# Резервные реплики на случай, если модель не дала текста (обычно даёт — промпт
# и схема классификатора его требуют). В норме язык реплики задаёт модель по
# языку гостя; у резерва языка нет, поэтому он трёхъязычный — kk, ru, en с новой
# строки, как статические тексты каналов (`guest_turn.UNSUPPORTED_REPLY`, #224).
# Резерв исполненного действия — у модуля инструмента (`DONE_TEXT`): «передаю в
# службу» для создания было бы ложью для отмены (spec 0025).
_ESCALATION_TEXT = (
    "Бір сәт, қонақүй қызметкерін қосамын.\n"
    "Секунду, я подключу сотрудника отеля.\n"
    "One moment — I'll bring in a hotel staff member."
)
_DECLINED_TEXT = (
    "Жақсы, ештеңе рәсімдемеймін.\n"
    "Хорошо, ничего не оформляю.\n"
    "All right, I won't place any request."
)
# Последний рубеж реплики сигнала (spec 0036 §6): модель не дала ни аргумента,
# ни свободного текста. Сотрудника не обещает намеренно: обещание без вызова
# `escalate_to_staff` пусто, а с вызовом каждый неизвестный факт стал бы
# карточкой (§6).
_UNANSWERED_TEXT = (
    "Бұл менің анықтамамда жоқ — ресепшенде нақты айтып береді.\n"
    "Этого нет в моей справке — на ресепшене подскажут точно.\n"
    "That isn't in my notes — reception will tell you for sure."
)


class TurnKind(enum.StrEnum):
    """Исход обработки одного сообщения гостя."""

    REPLY = "reply"  # обычный текстовый ответ
    AWAITING_CONFIRMATION = "awaiting_confirmation"  # предложено действие, ждём «да» гостя
    ACTION_DONE = "action_done"  # инструмент исполнен, заявка создана
    # Гостю нужен человек: не смогли исполнить или модель позвала сотрудника
    # инструментом `escalate_to_staff` (spec 0040).
    NEEDS_HUMAN = "needs_human"


class ConfirmationDecision(enum.StrEnum):
    """Структурный вердикт классификатора на ходе подтверждения (гейт P-9)."""

    CONFIRM = "confirm"  # гость подтвердил — исполнить сохранённое действие
    DECLINE = "decline"  # гость отказался — гейт гаснет, ничего не исполняется
    OTHER = "other"  # передумал/правка/другая тема — обработать как новый запрос


@dataclass(frozen=True)
class PendingAction:
    """Предложенный, но не исполненный вызов инструмента (гейт P-9).

    Хранится вызывающей стороной между ходами; его наличие на следующем ходу —
    сигнал «гость отвечает на подтверждение». На `confirm` исполняются именно
    эти сохранённые `tool_name` + `arguments` — не пересказ модели.

    `more` — остальные действия того же вопроса (spec 0078): гость подтверждает
    их одним ответом, и исполняются все, по порядку `calls()`.
    """

    tool_name: str
    arguments: dict[str, Any]
    more: tuple[PendingAction, ...] = ()

    def calls(self) -> tuple[PendingAction, ...]:
        """Все действия вопроса по порядку предложения, каждое — без `more`."""
        return (replace(self, more=()), *self.more)


@dataclass(frozen=True)
class _Proposal:
    """Действие хода после `prepare`, до гейта P-9 (spec 0078 §3)."""

    call: PendingAction
    question: str | None  # вопрос от `prepare` (квота) важнее аргумента модели
    waived: bool  # гейт снят самим сообщением гостя (ADR-018)
    gated: bool  # ждёт «да» гостя: `confirm_guest` и гейт не снят


@dataclass(frozen=True)
class _UnansweredSignal:
    """Разобранные вызовы `report_unanswered_question` одного хода (spec 0036 §6).

    `question` — строка для справочника (None, если модель нарушила контракт и
    текста вопроса не дала: писать в список нечего, но гость реплику получает).
    `reply_to_guest` — реплика только из АРГУМЕНТОВ и может быть пустой: запасную
    ступень выбирает `_signal_reply` по исходу хода, потому что свободный текст
    модели годится гостю не на каждом исходе.
    """

    question: str | None
    reply_to_guest: str


@dataclass(frozen=True)
class _Companions:
    """Сопутствующие вызовы хода: напоминание гостя (spec 0070 §4) и сигнал
    «факта нет» (spec 0036 §6).

    Оба — не действия: вынимаются из вызовов хода до выбора действия, у
    действия не выигрывают, а их реплики идут абзацами перед репликой хода
    (`_with_companion_replies`). На исходе-эскалации гость получает только её
    текст; напоминание к тому моменту уже записано, строка справочника
    пишется всё равно (`question`).
    """

    signal: _UnansweredSignal | None = None
    reminders: remind_about_request.Reminders | None = None

    @property
    def question(self) -> str | None:
        return None if self.signal is None else self.signal.question


_NO_COMPANIONS: Final = _Companions()


@dataclass(frozen=True)
class OrchestratorTurn:
    """Типизированный результат обработки сообщения (P-7).

    Инвариант: `escalation` задан ⟺ `kind is NEEDS_HUMAN` — вызывающая сторона
    (канал) обязана донести факт до персонала (spec 0022), иначе «зову
    сотрудника» — ложь (issue #36).

    `unanswered_question` — вопрос гостя, на который в справочнике отеля не
    нашлось факта (spec 0036 §6). Заполняется на ЛЮБОМ исходе, где модель
    вызвала сигнал, — включая эскалацию: справочник пополняется независимо от
    того, чем кончился ход. Строку пишет канал, буква в букву как `escalation`
    выше: таблица лежит в `channels/common` рядом с `conversation_escalations`
    (P-12, R-10). Машинной проверки этой границы нет — направление
    `ai → channels` контрактом импорт-линтера не закрыто (сиблинги через «:» в
    контракте слоёв `pyproject.toml`); держит канон, а не линтер.
    """

    kind: TurnKind
    reply_text: str
    pending_action: PendingAction | None = None
    # Заявки, созданные этим ходом, по порядку: по каждой канал пишет привязку
    # `request_origins`. Больше одной — пакет (spec 0078) или срочная рядом с
    # ждущими подтверждения; бывают и у `awaiting_confirmation`, и у эскалации.
    created_request_ids: tuple[uuid.UUID, ...] = ()
    escalation: EscalationContext | None = None
    unanswered_question: str | None = None
    # Сумма `cost_usd` вызовов шлюза за ход — каналу для денежной ступени
    # лимита чата (spec 0023 §5, issue #404): журнал шлюза диалога не знает.
    llm_cost_usd: Decimal = Decimal(0)

    @property
    def created_request_id(self) -> uuid.UUID | None:
        """Первая заявка хода — подсказке веб-гостю «где ждать итог» хватает одной (#223)."""
        return self.created_request_ids[0] if self.created_request_ids else None


async def handle_message(
    *,
    message: str,
    history: list[LlmMessage] | None = None,
    pending_action: PendingAction | None = None,
    active_requests: Sequence[ActiveRequest] = (),
    verified_room_number: str | None = None,
    verified_stay_id: uuid.UUID | None = None,
    provider: LlmProvider | None = None,
    deadline: Deadline | None = None,
) -> OrchestratorTurn:
    """Обработать сообщение гостя (внутри `tenant_context`, P-4).

    `history` — прежние реплики диалога (их хранит вызывающая сторона).
    `pending_action` — предложенное на прошлом ходу действие, ждущее
    подтверждения гостя: если передано, ход трактуется как ответ на
    подтверждение. `active_requests` — снапшот открытых заявок этого диалога
    (spec 0025): канал резолвит их по своей привязке `request_origins` и
    передаёт КАЖДЫЙ ход — по нему модель отвечает о статусе, не плодит дубли,
    а инструмент отмены получает и валидирует допустимые id.
    `verified_room_number` — комната из привязки канала (веб-чат, spec 0027
    §3.2): попадает в контекст инструментов (перезапись комнаты заявки) и в
    системный промпт (модель не переспрашивает номер). `verified_stay_id` —
    Stay той же привязки: в контекст инструментов, заявка запишет его
    (spec 0054), и в блок свободных ночей (spec 0059); сам id модели не
    показывается. `provider`
    переопределяют тесты и композиция; бизнес-код зовёт без него — боевой
    провайдер модели `LLM_MODEL`. `deadline` — потолок ожидания гостя (spec
    0055): один на ход, его делят все вызовы шлюза этого хода.
    """
    context = ToolTurnContext(
        active_requests=tuple(active_requests),
        verified_room_number=verified_room_number,
        verified_stay_id=verified_stay_id,
    )
    if pending_action is not None:
        turn = await _handle_confirmation_reply(
            message=message,
            history=history,
            pending_action=pending_action,
            context=context,
            provider=provider,
            deadline=deadline,
        )
    else:
        turn = await _handle_new_request(
            message=message, history=history, context=context, provider=provider, deadline=deadline
        )
    # Рубеж языка (spec 0089) — на любом исходе и последним: переписывает только
    # текст, исполненное ходом не повторяет; сбой — реплика как есть.
    rewrite = await reply_language_gate.in_guest_language(
        message, turn.reply_text, provider=provider, deadline=deadline
    )
    if rewrite is None:
        return turn
    return replace(turn, reply_text=rewrite.text, llm_cost_usd=turn.llm_cost_usd + rewrite.cost_usd)


async def _handle_new_request(
    *,
    message: str,
    history: list[LlmMessage] | None,
    context: ToolTurnContext,
    provider: LlmProvider | None,
    deadline: Deadline | None,
) -> OrchestratorTurn:
    """Обычный ход: консьерж-промпт + инструменты реестра, гейт на предложении."""
    logger.info("active_requests_in_context", count=len(context.active_requests))
    # Конфиг тенанта читается РОВНО ОДИН раз на ход и разъезжается по двум
    # потребителям: справочник отеля — в системный промпт, подсказки служб —
    # в описание инструмента (issue #123). До spec 0036 его читал сам реестр
    # инструментов, и второй потребитель дал бы второй одинаковый запрос к БД
    # на каждую реплику гостя.
    config = await _load_config_for_turn()
    # Факты отеля и строка ресепшена из его конфига (#1289) — одним списком.
    facts = hotel_facts_for_turn(config)
    # Квоты бесплатного — третий потребитель того же чтения: их проверяет
    # `prepare` инструмента до гейта (spec 0056 §4).
    if config is not None:
        context = replace(context, service_quotas=config.service_quotas)
    # Прибор §9 спеки 0036, парный к строке выше: видно и то, что справочник
    # доехал до промпта, и во что он обходится. Второе не бюрократия — ход со
    # справочником дорожает почти вдвое (§4), а потолок `LLM_TENANT_DAILY_
    # BUDGET_USD` у тенанта один на всё: упёршись в него, отель замолкает
    # (ERR-AI-002). Знаки считает `hotel_facts_total_chars` — та же арифметика,
    # что у предела схемы и у счётчика страницы (P-12).
    logger.info("hotel_facts_in_context", count=len(facts), chars=hotel_facts_total_chars(facts))
    facts_block = _hotel_facts_block(facts)
    # Погода и курс (spec 0084 §4) — блок хода: прогноз меняется каждый час.
    weather_block = await concierge_city_block(config)
    # Свободные ночи после выезда (spec 0059 §2.4) — блок хода: меняется с
    # каждым файлом Opera, поэтому среди блоков хода, сразу после комнаты.
    extension_block = await stay_extension_block(context.verified_stay_id, config)
    # Порядок блоков значим: справочник отеля стабилен у тенанта сутками и стоит
    # СРАЗУ после файла промпта, до блоков хода (комната, заявки). У Anthropic
    # кэшируется префикс до точки кэша — она после `stable` (#138), — а всё, что
    # меняется каждый ход, обязано лежать после неё: иначе промах на каждом ходу.
    # Справочник города (spec 0085 §4) стабилен неделями — тоже в `stable`, после
    # справочника отеля: правила отеля главнее городских.
    stable = (
        load_prompt(PROMPT_NAME)
        + facts_block
        + city_guide_block(config)
        + _consultation_only_block()
    )
    request = LlmRequest(
        messages=[*(history or []), LlmMessage(role="user", content=message)],
        system=stable
        + _verified_room_block(context.verified_room_number)
        + extension_block
        + weather_block
        + _active_requests_block(context.active_requests)
        + _guest_language_reminder(facts_block),
        system_cache_prefix=stable,
        tools=[
            *await registry.build_tool_specs(context, config),
            # Сигнал — не из реестра (§7.3): сервиса ядра он не зовёт. Объявлен
            # на КАЖДОМ обычном ходу, в том числе у отеля с пустым справочником:
            # там не покрыт фактом любой вопрос, и список вопросов — единственный
            # способ узнать, чем справочник заполнять (spec 0036 §6).
            _unanswered_question_tool_spec(),
        ],
    )
    # AppError провайдера (ERR-AI-001/002/003) пробрасывается — деградацию при
    # недоступности LLM обрабатывает канал (§7.8), а не оркестратор. Так же — и
    # неполный ответ (ERR-AI-007, #236): оборванный лимитом вызов инструмента
    # несёт правдоподобно неполные аргументы, и исполнять его нельзя.
    response = await gateway.complete_whole(request, provider=provider, deadline=deadline)
    turn = await _turn_from_response(
        response,
        context,
        offered=frozenset(spec.name for spec in request.tools),
        message=message,
        history=history,
        provider=provider,
        deadline=deadline,
    )
    # У хода может быть и цена классификатора гейта (#858) — складываем.
    return replace(turn, llm_cost_usd=turn.llm_cost_usd + response.cost_usd)


async def _turn_from_response(
    response: LlmResponse,
    context: ToolTurnContext,
    *,
    offered: frozenset[str],
    message: str,
    history: list[LlmMessage] | None,
    provider: LlmProvider | None,
    deadline: Deadline | None,
) -> OrchestratorTurn:
    """Ответ модели на обычный ход → итог: реплика, эскалация, гейт P-9 или исполнение.

    `offered` — имена инструментов, выданных модели на этом ходу. Исполняется
    только их вызов (sec#32): провайдер имя по списку `tools` не сверяет, и
    выключенное флагом создание заявки модель может позвать по памяти промпта.
    Вызов вне списка — путь `unknown_tool`, как у имени вне реестра.
    """
    foreign = [call for call in response.tool_calls if call.name not in offered]
    # Сопутствующие вызовы — напоминание гостя (spec 0070 §4) и сигнал «факта
    # нет» (spec 0036 §6) — вынимаются из списка ДО выбора действия и
    # независимо от позиции: они никогда не выигрывают у действия. Напоминание
    # записывается здесь же — на любом исходе хода, эскалацию включая.
    reminders, tool_calls = await remind_about_request.take_reminders(
        [call for call in response.tool_calls if call.name in offered], context
    )
    signal, tool_calls = _take_unanswered_signal(tool_calls)
    companions = _Companions(signal=signal, reminders=reminders)
    question = companions.question

    if not tool_calls and not foreign:
        if signal is not None or reminders is not None:
            # Ход остаётся REPLY: ничего не исполнено, подтверждать нечего.
            # Реплика — из аргументов сопутствующих вызовов, а не из свободного
            # текста модели (приоритет — `_with_companion_replies`).
            return OrchestratorTurn(
                kind=TurnKind.REPLY,
                reply_text=_with_companion_replies(companions, "", response.text),
                unanswered_question=question,
            )
        # Нет вызова инструмента: обычный ответ.
        return OrchestratorTurn(kind=TurnKind.REPLY, reply_text=response.text)

    # Позвать сотрудника — выигрывает у любого другого вызова хода (spec 0040):
    # потерянная рядом просьба дойдёт до человека в его карточке дословной
    # репликой, а потерянная эскалация — это обещание без эффекта (#101).
    # Сигнал рядом — исключение spec 0036 §6: гостю только реплика эскалации
    # (человек уже идёт), строка справочника пишется всё равно.
    staff_call = next((call for call in tool_calls if call.name == escalate_to_staff.NAME), None)
    if staff_call is not None:
        superseded = [
            call.name for call in [*tool_calls, *foreign] if call.name != escalate_to_staff.NAME
        ]
        if superseded:
            # След отброшенных действий (spec 0078 §3): иначе по логам не
            # отличить «модель не предложила» от «оркестратор выбросил».
            logger.info("actions_superseded_by_escalation", tools=superseded)
        logger.info("staff_escalation_requested", tool_calls=len(response.tool_calls))
        return OrchestratorTurn(
            kind=TurnKind.NEEDS_HUMAN,
            reply_text=escalate_to_staff.reply_text(staff_call.arguments, response.text),
            escalation=escalate_to_staff.escalation_context(
                staff_call.arguments, verified_room_number=context.verified_room_number
            ),
            unanswered_question=question,
        )

    # Невыданный инструмент — ничего из хода не исполняем, эскалируем (sec#32).
    # У отеля без службы эскалаций канал заменит обещание на «позвоните на
    # ресепшен» (spec 0051), и заявки, которую никто не увидит, не будет.
    if foreign:
        return _unknown_tool_turn(foreign[0].name, foreign[0].arguments, question=question)

    # Каждое действие хода — своё (spec 0078): «убери номер и принеси
    # полотенца» — два вызова, и ни один не отбрасывается молча.
    actions = _distinct_actions(tool_calls)
    if len(actions) > 1:
        logger.info("actions_proposed", count=len(actions), tools=[call.name for call in actions])
    for call in actions:
        try:
            registry.confirmation_class(call.name)
        except AppError:
            # Выданное ходу имя без модуля в реестре — та же эскалация.
            return _unknown_tool_turn(call.name, call.arguments, question=question)

    # Инструмент правит вызов до гейта (spec 0056 §4): квота бесплатного
    # меняет службу, штуки и вопрос, а исчерпанная без платного — отказ без
    # гейта. Дальше ход работает с ЕГО аргументами, не с модельными. Отказ
    # одного действия — его реплика в ответ, остальные идут дальше.
    proposals: list[_Proposal] = []
    refusals: list[str] = []
    for call in actions:
        prepared = await registry.prepare(call.name, call.arguments, context)
        if prepared.refusal is not None:
            logger.info("tool_call_refused_before_gate", tool=call.name)
            refusals.append(prepared.refusal)
        else:
            proposals.append(_proposal(call.name, prepared.arguments, prepared.question))
    if not proposals:
        return OrchestratorTurn(
            kind=TurnKind.REPLY,
            reply_text=_with_companion_replies(companions, _paragraphs(refusals), response.text),
            unanswered_question=question,
        )
    return await _gate(
        proposals,
        refusals,
        response=response,
        context=context,
        companions=companions,
        message=message,
        history=history,
        provider=provider,
        deadline=deadline,
    )


def _proposal(tool_name: str, arguments: dict[str, Any], question: str | None) -> _Proposal:
    """Действие после `prepare` → место у гейта P-9.

    Гейт может быть уже удовлетворён самим сообщением гостя — срочная заявка
    исполняется без вопроса «оформить?» (ADR-018, spec 0034 §5). Снятие
    считается ТОЛЬКО для объявленного класса `confirm_guest`: это граница
    ADR-018, и она обязана стоять в коде, а не в намерении автора инструмента.
    У `confirm_staff` (NG-4) снимать нечего и никогда; у `auto` снятие ничего не
    ускорило бы, но отбросило бы свободный текст модели — а для `auto` он и есть
    весь ответ гостю (ревью PR #291).
    """
    declared_class = registry.confirmation_class(tool_name)
    confirm_guest = declared_class is ConfirmationClass.CONFIRM_GUEST
    waived = confirm_guest and registry.confirmation_waived(tool_name, arguments)
    return _Proposal(
        call=PendingAction(tool_name=tool_name, arguments=arguments),
        question=question,
        waived=waived,
        gated=confirm_guest and not waived,
    )


async def _gate(
    proposals: Sequence[_Proposal],
    refusals: Sequence[str],
    *,
    response: LlmResponse,
    context: ToolTurnContext,
    companions: _Companions,
    message: str,
    history: list[LlmMessage] | None,
    provider: LlmProvider | None,
    deadline: Deadline | None,
) -> OrchestratorTurn:
    """Гейт P-9 над действиями хода: исполнить сразу или спросить гостя (spec 0078 §3).

    Класс auto и снятый гейт исполняются сразу. На снятом гейте свободный текст
    модели гостю не показывается: промпт требует от неё на этом ходу
    вопроса-подтверждения, а вопрос «оформить заявку?» о УЖЕ созданной заявке
    был бы ложью. Реплику в таком случае даёт сам инструмент (spec 0034 §5).
    Остальные ждут «да» гостя одним пакетом: вопросы — строками одной реплики.
    """
    question = companions.question
    immediate = [proposal for proposal in proposals if not proposal.gated]
    gated = [proposal for proposal in proposals if proposal.gated]
    for proposal in immediate:
        if proposal.waived:
            logger.info("confirmation_gate_waived", tool=proposal.call.tool_name)
            record_confirmation_gate_waived(proposal.call.tool_name)
    waived_text = "" if any(proposal.waived for proposal in immediate) else response.text
    if not gated:
        return await _execute_calls(
            [proposal.call for proposal in immediate],
            context=context,
            reply_text=waived_text,
            companions=companions,
            notes=refusals,
        )

    # Срочное рядом с обычными (spec 0078 §3): срочное — сейчас, остальные
    # ждут ответа гостя на том же ходу.
    created: tuple[uuid.UUID, ...] = ()
    lead: list[str] = []
    if immediate:
        done = await _execute_calls(
            [proposal.call for proposal in immediate], context=context, reply_text=waived_text
        )
        if done.kind is TurnKind.NEEDS_HUMAN:
            return replace(done, unanswered_question=question)
        created, lead = done.created_request_ids, [done.reply_text]

    # Гейт P-9: не исполняем на первом предложении — переспрашиваем гостя.
    confirmation = "\n".join(
        dict.fromkeys(
            proposal.question or _confirmation_prompt(proposal.call.arguments, response.text)
            for proposal in gated
        )
    )
    first, *rest = (proposal.call for proposal in gated)
    pending = replace(first, more=tuple(rest))
    classifier_cost = Decimal(0)
    # Кроме случая, когда гость уже ответил на этот же вопрос (#858): тогда
    # реплика гостя — ход подтверждения, тем же классификатором; не `confirm` —
    # вопрос, как раньше.
    if repeated_confirmation.asked_just_before(history, confirmation):
        decision, reply, classifier_cost = await _classify_confirmation(
            message=message,
            history=history,
            pending_action=pending,
            provider=provider,
            deadline=deadline,
        )
        if decision is ConfirmationDecision.CONFIRM:
            logger.info(
                "pending_action_confirmed",
                tool=pending.tool_name,
                actions=len(gated),
                repeated_question=True,
            )
            executed = await _execute_calls(
                pending.calls(),
                context=context,
                reply_text=reply,
                companions=companions,
                notes=[*lead, *refusals],
            )
            return replace(
                executed,
                created_request_ids=created + executed.created_request_ids,
                llm_cost_usd=classifier_cost,
            )
    logger.info("tool_awaiting_confirmation", tool=pending.tool_name, actions=len(gated))
    return OrchestratorTurn(
        kind=TurnKind.AWAITING_CONFIRMATION,
        reply_text=_with_companion_replies(
            companions, _paragraphs([*lead, *refusals, confirmation]), response.text
        ),
        pending_action=pending,
        created_request_ids=created,
        unanswered_question=question,
        llm_cost_usd=classifier_cost,
    )


async def _handle_confirmation_reply(
    *,
    message: str,
    history: list[LlmMessage] | None,
    pending_action: PendingAction,
    context: ToolTurnContext,
    provider: LlmProvider | None,
    deadline: Deadline | None,
) -> OrchestratorTurn:
    """Ход подтверждения: структурный вердикт → детерминированное исполнение.

    Действие исполняется из СОХРАНЁННОГО `pending_action`, не завися от того,
    повторит ли модель вызов инструмента (issue #31). `context` — снапшот
    ТЕКУЩЕГО хода: по нему исполнение отмены валидирует id заявки заново.
    """
    decision, reply, cost_usd = await _classify_confirmation(
        message=message,
        history=history,
        pending_action=pending_action,
        provider=provider,
        deadline=deadline,
    )

    if decision is ConfirmationDecision.CONFIRM:
        calls = pending_action.calls()
        logger.info("pending_action_confirmed", tool=pending_action.tool_name, actions=len(calls))
        # Сохранённое действие — только из инструментов, которые ход выдал бы
        # сейчас (sec#32): флаг могли выключить между вопросом и «да».
        offered = registry.offered_tool_names(context)
        stale = next((call for call in calls if call.tool_name not in offered), None)
        if stale is not None:
            turn = _unknown_tool_turn(stale.tool_name, stale.arguments)
            return replace(turn, llm_cost_usd=cost_usd)
        executed = await _execute_calls(calls, context=context, reply_text=reply)
        return replace(executed, llm_cost_usd=cost_usd)

    if decision is ConfirmationDecision.DECLINE:
        # Гейт гаснет: канал очищает pending_action на всех исходах, кроме
        # AWAITING_CONFIRMATION. Ничего не исполняется.
        logger.info("pending_action_declined", tool=pending_action.tool_name)
        return OrchestratorTurn(
            kind=TurnKind.REPLY, reply_text=reply or _DECLINED_TEXT, llm_cost_usd=cost_usd
        )

    # OTHER: гость передумал/сменил тему — старое предложение снимается (безопасная
    # сторона P-9: потерянное предложение гость повторит, лишнее исполнение — нет),
    # сообщение обрабатывается как новый запрос.
    logger.info("pending_action_superseded", tool=pending_action.tool_name)
    # Второй вызов хода — в остаток того же потолка, а не в свежий (spec 0055).
    turn = await _handle_new_request(
        message=message, history=history, context=context, provider=provider, deadline=deadline
    )
    return replace(turn, llm_cost_usd=turn.llm_cost_usd + cost_usd)


async def _classify_confirmation(
    *,
    message: str,
    history: list[LlmMessage] | None,
    pending_action: PendingAction,
    provider: LlmProvider | None,
    deadline: Deadline | None,
) -> tuple[ConfirmationDecision, str, Decimal]:
    """Структурная классификация ответа гостя: forced tool — текст невозможен.

    Возвращает вердикт, короткую реплику гостю на его языке (`reply`
    классификатора) и цену вызова (spec 0023 §5). Нарушение протокола (нет
    вердикта в ответе — реальный API с `forced_tool` так не отвечает) —
    безопасный fallback `OTHER`.
    """
    request = LlmRequest(
        messages=[*(history or []), LlmMessage(role="user", content=message)],
        system=load_prompt(CONFIRMATION_PROMPT_NAME) + _pending_block(pending_action),
        tools=[_confirmation_tool_spec()],
        forced_tool=CONFIRMATION_TOOL_NAME,
    )
    # Целиком (#236): вердикт `confirm` с оборванной репликой исполнил бы действие.
    response = await gateway.complete_whole(request, provider=provider, deadline=deadline)

    verdict = next(
        (call for call in response.tool_calls if call.name == CONFIRMATION_TOOL_NAME), None
    )
    if verdict is None:
        logger.warning("confirmation_classifier_protocol_violation")
        return ConfirmationDecision.OTHER, "", response.cost_usd
    try:
        decision = ConfirmationDecision(str(verdict.arguments.get("decision", "")))
    except ValueError:
        logger.warning(
            "confirmation_classifier_unknown_decision",
            decision=verdict.arguments.get("decision"),
        )
        return ConfirmationDecision.OTHER, "", response.cost_usd
    return decision, str(verdict.arguments.get("reply") or "").strip(), response.cost_usd


def _pending_block(pending_action: PendingAction) -> str:
    """Блок системного промпта классификатора: что именно ждёт ответа гостя.

    Одиночное действие — прежний блок, байт в байт. Пакет (spec 0078 §4) —
    список и правило «за все сразу»: согласие на часть — `other`, и сообщение
    идёт новым запросом, где модель по истории оформит только нужное.
    """
    calls = pending_action.calls()
    summaries = [{"tool": call.tool_name, "arguments": call.arguments} for call in calls]
    if len(calls) == 1:
        return "\n\n# Pending action awaiting the guest's confirmation\n" + json.dumps(
            summaries[0], ensure_ascii=False, sort_keys=True
        )
    return (
        "\n\n# Pending actions awaiting the guest's confirmation\n\n"
        "The guest was asked about all of these actions together, in one message. "
        "Decide for all of them at once: confirm only if the guest agrees to all of "
        "them; decline only if the guest refuses all of them; other for anything "
        "else, including agreeing to only some of them or changing one of them. "
        "For confirm, the reply acknowledges every one of them.\n"
        + json.dumps(summaries, ensure_ascii=False, sort_keys=True)
    )


def _confirmation_tool_spec() -> ToolSpec:
    """Схема служебного вердикта — контракт классификации (P-7)."""
    return ToolSpec(
        name=CONFIRMATION_TOOL_NAME,
        description=(
            "Classify the guest's reply to the pending confirmation question "
            "and produce a short reply to the guest."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "decision": {
                    "type": "string",
                    "enum": [decision.value for decision in ConfirmationDecision],
                    "description": (
                        "confirm — the guest clearly agrees to proceed with the pending "
                        "action as is; decline — the guest clearly refuses it; other — "
                        "anything else (changed details, new request, unrelated message)."
                    ),
                },
                "reply": {
                    "type": "string",
                    "description": (
                        "Short reply to the guest, written in the guest's own language. "
                        "For confirm: acknowledge that the pending action has been carried "
                        "out — match it (a new request: it has been passed to hotel staff; "
                        "a cancellation: the request has been cancelled). For decline: "
                        "acknowledge that nothing was done. For other: leave empty. "
                        "Say only what the pending action holds: a room is its "
                        "room_number, never another room the guest mentioned; and never "
                        "say it was sent urgently, faster or as a priority — an action "
                        "waiting for confirmation is always an ordinary one, and the "
                        "system has no way to speed it up. Example: the guest wrote "
                        '"room 508, and hurry up!", the pending room_number is 214 — '
                        "the confirm reply says the request for room 214 has been "
                        'passed to hotel staff, with no "508" and no "urgently".'
                    ),
                },
            },
            "required": ["decision", "reply"],
        },
    )


def _unanswered_question_tool_spec() -> ToolSpec:
    """Схема служебного сигнала «в справочнике нет ответа» (spec 0036 §6, P-7).

    Канон — `_confirmation_tool_spec` выше: схему собирает оркестратор, в
    реестре инструментов (§7.3) сигнала нет, исполнения у него нет тоже.

    Описания полей — ПО-АНГЛИЙСКИ, как у всех инструментов гостя. Это не вкус:
    `reply_to_guest` — текст, который гость прочитает, а язык аргумента
    тянется за языком его описания (замер, issue #342: русские описания
    `create_service_request` давали гостю русский `confirmation_question`
    примерно раз из четырёх).

    «Весь ответ — в `reply_to_guest`» и «один вызов на ход» — не стиль, а два
    замеренных отказа (ревью PR #344, Sonnet 5). Ход «пароль Wi-Fi и есть ли
    утюг» без действия: модель писала ответ из факта свободным текстом, а в
    аргумент клала только «про утюг не знаю» — гость терял ответ 17 раз из 20.
    Ход «есть ли прачечная и где аптека»: два вызова сигнала на два вопроса,
    второй терялся. От второго вызова страхует и разбор
    (`_take_unanswered_signal`), а первый отказ в коде не лечится: свободный
    текст рядом с сигналом гостю не показывается намеренно (приоритет §6).

    Замер доработки (11.09.2026): первая её редакция — одна фраза «this is the
    ONLY text» в описании аргумента плюс оговорка «на ходу с действием клади
    сюда только то, на что факта нет» — дала на русском 5 из 10. Нынешняя —
    правило повторено в описании инструмента, аргумент открывается словами
    «Your whole reply», оговорка без «только» — 26 из 26 на ru/kk/en. Какая из
    трёх правок решила дело, замер не разделял: менять их поодиночке — значит
    мерить заново.

    Режим консультаций, где сигнал — единственный инструмент хода (третий
    проход ревью; замер 26.09.2026, Sonnet 5, N=6 на ячейку). Англоязычный гость
    получал строку справочника по-русски дословно («Пароль от Wi-Fi: сеть
    Grand-Guest, пароль welcome2026») 6 из 6, а с сигналом из одной фразы без
    `reply_to_guest` — 0 из 6: слова «with the values exactly as written»
    модель читала как «скопируй факт», поэтому аргумент теперь велит переводить
    и копировать только значения. Просьбу («уберите номер 305») модель
    записывала вопросом без ответа 6 из 36 — с последней фразой описания 0 из 48.
    Вторую причину русского ответа — сам одинокий инструмент — лечит пример в
    `_guest_language_reminder`.
    """
    return ToolSpec(
        name=UNANSWERED_QUESTION_TOOL_NAME,
        description=(
            "Report that the hotel directory has no fact covering something the "
            "guest asked, and say what the guest is told. Call it on the same turn "
            "on which you tell the guest you do not have this information, and at "
            "most once per turn: if several questions are not covered, report all "
            "of them in this one call. On a turn with no other tool, the guest sees "
            "only `reply_to_guest`, so your whole answer goes there — including "
            "every part of the message that a hotel fact does answer. It notifies "
            "nobody and changes nothing in the hotel: it only adds the question to "
            "the list the hotel manager reads to fill the directory in. Only for a "
            "question about the hotel or its surroundings: a request to have "
            "something done (cleaning, towels, a repair) is not such a question, "
            "even when you cannot place it, so never report it here."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "maxLength": UNANSWERED_QUESTION_MAX_CHARS,
                    "description": (
                        "The guest's question that no fact covers, in one short line, "
                        "in the guest's own language — the hotel manager reads it as "
                        "written. If several questions are not covered, put all of them "
                        "into this one line. Leave out anything a fact does answer, "
                        "greetings, and any personal detail (name, room number)."
                    ),
                },
                "reply_to_guest": {
                    "type": "string",
                    "description": (
                        "Your whole reply to the guest, in the guest's own language. On "
                        "a turn where you call no other tool, this is the ONLY text the "
                        "guest sees — anything you write outside it is not shown, so "
                        "write nothing outside it — and it must answer the whole "
                        "message: first every part a hotel fact covers, translated into "
                        "the guest's language with only the values (numbers, times, "
                        "prices, codes, passwords, names) copied exactly, then say "
                        "plainly that you do not have the rest of the information and "
                        "point the guest to the reception desk. Never promise to ask, "
                        "check with or bring in a member of staff. If this same turn "
                        "also calls an action tool, the system shows this text above "
                        "that tool's confirmation question: do not repeat that question "
                        "here."
                    ),
                },
            },
            "required": ["question", "reply_to_guest"],
        },
    )


def _take_unanswered_signal(
    tool_calls: Sequence[ToolCall],
) -> tuple[_UnansweredSignal | None, list[ToolCall]]:
    """Вынуть сигнал из вызовов хода — НЕЗАВИСИМО от позиции (spec 0036 §6).

    Сигнал никогда не выигрывает у действия и сам действием не считается:
    оставь его в списке — гейт принял бы его за действие хода, и «есть ли утюг
    и принесите полотенца» ушло бы в `unknown_tool`. Возвращает разобранный
    сигнал и ОСТАВШИЕСЯ вызовы — с ними ход работает ровно как раньше.

    Вынимаются и разбираются ВСЕ вызовы сигнала, а не первый. Схема велит звать
    его раз за ход, но это просьба к модели: на «есть ли прачечная и где аптека»
    Sonnet 5 звал его дважды, по вызову на вопрос (ревью PR #344). Отбросить
    второй — потерять вопрос и молча, и дважды: гость не получил бы ответа, а
    менеджер строки; оставить его в списке — отдать ход в `unknown_tool`.
    """
    signal_calls = [call for call in tool_calls if call.name == UNANSWERED_QUESTION_TOOL_NAME]
    remaining = [call for call in tool_calls if call.name != UNANSWERED_QUESTION_TOOL_NAME]
    if not signal_calls:
        return None, remaining
    if len(signal_calls) > 1:
        logger.warning("unanswered_question_signal_repeated", calls=len(signal_calls))
    return _parse_unanswered_signals(signal_calls), remaining


def _parse_unanswered_signals(calls: Sequence[ToolCall]) -> _UnansweredSignal:
    """Аргументы вызовов сигнала → строка справочника и реплика гостю (§6).

    Несколько вызовов сводятся к тому же виду, что и один вызов по схеме: все
    вопросы — одной строкой справочника, различающиеся реплики — абзацами по
    порядку. Одинаковые не повторяются.

    Вопрос режется по пределу схемы: `maxLength` — просьба к модели, а не
    гарантия провайдера, а колонка `unanswered_questions.question` короче
    предела не станет. Текст вопроса в логи не попадает — это текст гостя
    (docs/PII_REGISTRY.md).
    """
    questions = _distinct_arguments(calls, "question")
    question = " / ".join(questions)[:UNANSWERED_QUESTION_MAX_CHARS].strip()
    if question:
        logger.info("unanswered_question_reported")
    else:
        # Поле обязательно схемой — пустое значит нарушенный контракт. Реплику
        # гостю отдаём всё равно: писать нечего только в справочник.
        logger.warning("unanswered_question_without_text")
    return _UnansweredSignal(
        question=question or None,
        reply_to_guest="\n\n".join(_distinct_arguments(calls, "reply_to_guest")),
    )


def _distinct_arguments(calls: Sequence[ToolCall], key: str) -> list[str]:
    """Непустые значения аргумента по всем вызовам, без повторов, по порядку."""
    values = (_argument_str(call.arguments, key) for call in calls)
    return list(dict.fromkeys(value for value in values if value is not None))


def _signal_reply(signal: _UnansweredSignal, model_text: str) -> str:
    """Реплика сигнала гостю: аргумент → свободный текст модели → заглушка (§6).

    Реплика берётся из АРГУМЕНТА, а не из свободного текста: модель часто отдаёт
    tool_use с пустым текстом, и гость получил бы молчание. Третья ступень —
    трёхъязычная статическая заглушка, канон `_ESCALATION_TEXT`; у
    `_confirmation_prompt` она другая (вопрос из `summary`), общие с ним только
    первые две. `model_text` вызывающий передаёт пустым там, где свободный текст
    гостю показывать нельзя, — на снятом гейте (`_execute_calls`).
    """
    return signal.reply_to_guest or model_text.strip() or _UNANSWERED_TEXT


def _with_companion_replies(companions: _Companions, reply: str, model_text: str) -> str:
    """Реплики сопутствующих вызовов — абзацами перед репликой хода (spec 0036 §6,
    spec 0070 §4): напоминание, затем ответ «факта нет», затем реплика хода.

    Своими репликами они реплику хода не заменяют и молча не исчезают: гость
    получает все части через пустую строку. Склейку делает оркестратор, а не
    модель, — поэтому промпт и велит ей не повторять ответ внутри
    `confirmation_question` (spec 0036 §8.2). Одинаковые части не повторяются:
    без аргументов запасные ступени берут один и тот же свободный текст модели,
    и второй раз его показывать незачем.
    """
    parts: list[str] = []
    if companions.reminders is not None:
        parts.append(remind_about_request.reply_text(companions.reminders, model_text))
    if companions.signal is not None:
        parts.append(_signal_reply(companions.signal, model_text))
    parts.append(reply)
    return "\n\n".join(dict.fromkeys(part for part in parts if part))


async def _execute_calls(
    calls: Sequence[PendingAction],
    *,
    context: ToolTurnContext,
    reply_text: str,
    companions: _Companions = _NO_COMPANIONS,
    notes: Sequence[str] = (),
) -> OrchestratorTurn:
    """Исполнить действия по порядку; ошибка исполнения — эскалация, не 5xx (ERR-AI-004).

    Пустая реплика модели/классификатора — резерв `DONE_TEXT` самих инструментов
    без повторов (создание и отмена подтверждаются разными словами, spec 0025).
    `created_request_ids` заполняют только создающие инструменты: по ним канал
    пишет привязку `request_origins` — отмена её не создаёт. Сбой одного
    действия пакета (spec 0078 §4) — эскалация хода; заявки, созданные до
    сбоя, остаются у хода, чтобы канал привязал их к диалогу.

    `companions` — сопутствующие вызовы того же хода (`_Companions`); на ходе
    подтверждения их не бывает (там `forced_tool` классификатора), поэтому
    умолчание пустое. Их реплики едут абзацами перед репликой хода — кроме
    исхода-эскалации, где гость получает только текст эскалации. Запасной
    ступенью их реплик служит тот же `reply_text`: на снятом гейте он пуст, и
    свободный текст модели («оформить заявку?» о уже созданной заявке) не
    просачивается к гостю и через них — там встают заглушки. `notes` — абзацы
    после реплики хода: отказы `prepare` и итог срочных действий пакета.
    """
    question = companions.question
    created: list[uuid.UUID] = []
    final_texts: list[str] = []
    fallback_texts: list[str] = []
    for call in calls:
        try:
            result = await registry.execute(call.tool_name, call.arguments, context)
        except AppError as error:
            logger.warning("tool_execution_failed", tool=call.tool_name, code=error.code)
            return OrchestratorTurn(
                kind=TurnKind.NEEDS_HUMAN,
                reply_text=_ESCALATION_TEXT,
                created_request_ids=tuple(created),
                escalation=_escalation_context(
                    EscalationReason.TOOL_EXECUTION_FAILED,
                    error.code,
                    call.tool_name,
                    call.arguments,
                ),
                unanswered_question=question,
            )
        logger.info("tool_executed", tool=call.tool_name, request_id=str(result.id))
        if registry.creates_request(call.tool_name):
            created.append(result.id)
        # Реплика инструмента важнее реплики классификатора: цену платной
        # заявки гостю называет только код (spec 0056 Р-7).
        done = registry.done_text(call.tool_name, call.arguments)
        if registry.done_text_is_final(call.tool_name, call.arguments):
            final_texts.append(done)
        else:
            fallback_texts.append(done)
    model_text = "" if final_texts else reply_text
    parts = [reply_text or _paragraphs(fallback_texts)] if fallback_texts else []
    return OrchestratorTurn(
        kind=TurnKind.ACTION_DONE,
        reply_text=_with_companion_replies(
            companions, _paragraphs([*parts, *final_texts, *notes]), model_text
        ),
        created_request_ids=tuple(created),
        unanswered_question=question,
    )


def _distinct_actions(tool_calls: Sequence[ToolCall]) -> list[ToolCall]:
    """Действия хода по порядку, без полных повторов (spec 0078 §3).

    Повтор — то же имя и те же аргументы: модель изредка шлёт один вызов дважды,
    и две одинаковые заявки гостю не нужны. Различие в любом аргументе — уже
    другое действие.
    """
    seen: set[str] = set()
    distinct: list[ToolCall] = []
    for call in tool_calls:
        key = json.dumps([call.name, call.arguments], ensure_ascii=False, sort_keys=True)
        if key not in seen:
            seen.add(key)
            distinct.append(call)
    if len(distinct) < len(tool_calls):
        logger.info("duplicate_actions_dropped", count=len(tool_calls) - len(distinct))
    return distinct


def _paragraphs(parts: Sequence[str]) -> str:
    """Непустые части реплики абзацами, без повторов, по порядку."""
    return "\n\n".join(dict.fromkeys(part for part in parts if part))


async def _load_config_for_turn() -> TenantConfig | None:
    """Конфиг тенанта на этот ход; недоступен — None (деградация, не отказ).

    Онбординг не завершён или конфиг дрейфнул — ход идёт без справочника отеля
    и без подсказок служб, с WARNING в лог: диалог гостя ценнее и того, и
    другого (та же деградация, что у маршрутизации уведомлений в
    `channels/telegram/routing.py`; до spec 0036 она жила в `_category_hints`).
    """
    try:
        async with session_scope() as session:
            return await load_tenant_config(session, current_tenant_id())
    except AppError as error:
        logger.warning("tenant_config_unavailable", error_code=error.code)
        return None


def _hotel_facts_block(facts: Sequence[HotelFact]) -> str:
    """Блок «справочник отеля» к системному промпту (spec 0036 §4).

    Динамический контекст по канону `_active_requests_block`, но, в отличие от
    него, стабильный: место блока — до блоков хода (см. сборку запроса выше).
    Как и канон, принимает уже готовые данные: правило «просрочен» живёт в
    `active_hotel_facts` (владелец правила и границы по поясу), и зовётся оно
    РОВНО ОДИН раз за ход — выше, там же, где считается лог; два вызова были бы
    двумя разными ответами на границе суток.
    Порядок строк — порядок хранения (его расставил отель). Фактов нет или все
    просрочены — блока нет вовсе, как у пустого списка заявок: промпт v5 велит
    не выдумывать факты, если блока не было.

    Хвост про язык — сверх текста спеки §4, и вот почему. Справочник написан на
    языке отеля, и он перетягивает язык ОТВЕТА: правило «отвечай на языке
    гостя» стоит первой строкой файла промпта с v2, но три килобайта чужого
    языка после него перевешивают. Замер 07.09.2026 (Sonnet 5, четыре
    англоязычных сценария evals): без оговорок гость-англичанин получал ответ
    по-русски в 3 случаях из 4; с абстрактным хвостом («translate the wording
    into the guest's language») — 2–3 из 4, то есть правило не удерживало.
    Держит РАБОЧИЙ ПРИМЕР: с ним 10.09.2026 три простых сценария из трёх ушли
    гостю по-английски на трёх прогонах подряд. Пример показывает переход
    «факт → ответ», а не повторяет запрет, и его языки зашиты жёстко — учить
    надо переходу, и справочник отеля тут ни при чём.

    Ход с вызовом инструмента этим не лечился: там текст гостю живёт в
    `confirmation_question`, а описание самого аргумента было написано
    по-русски — утечка воспроизводилась и при полностью отключённом блоке
    фактов; с issue #342 описания по-английски. Второй рубеж — блок
    `_guest_language_reminder` ниже.
    """
    if not facts:
        return ""
    lines = [
        "",
        "",
        "# Hotel facts",
        "",
        "Written by this hotel's own staff. This is your only source of truth about",
        "the hotel itself.",
        "",
    ]
    for fact in facts:
        # Пометка временного факта — по-английски и машинно однообразно: её
        # читает модель, и правило промпта v5 опознаёт ровно эту форму.
        temporary = "" if fact.valid_until is None else f" (temporary, until {fact.valid_until})"
        lines.append(f"- {fact.topic}{temporary}: {fact.answer}")
    lines += [
        "",
        "The lines above are written in the hotel's own language. That language says",
        "nothing about the guest, and answering in it because a fact is written in it",
        "is a mistake. Work out the language of the guest's last message, then write",
        "the whole answer in that language, keeping the values (numbers, times,",
        "prices, codes, passwords, network and place names) exactly as written above.",
        "",
        # Рабочий пример, а не ещё одна формулировка правила: абстрактный запрет
        # («translate the wording») модель на этом ходу измеримо не удерживал,
        # показанное преобразование — удержало. Языки примера жёстко зашиты и
        # не зависят от языка справочника: он учит ПЕРЕХОДУ, а не языку.
        'Example: from "Завтрак: с 07:00 до 10:30 на 2 этаже" an English guest must be',
        'told "Breakfast is from 07:00 to 10:30 on the 2nd floor", a Kazakh guest',
        '"Таңғы ас 2-қабатта 07:00–10:30", a Russian guest the Russian sentence.',
        "",
        # Валюта — тем же приёмом, правило плюс пример (#1287): гостю на хинди
        # Sonnet 5 подписывал сумму в тенге знаком рупии — «₹3,000 (3 000 ₸)»,
        # 3 из 24 ценовых ответов (проба полного справочника 03.12, PR #1282);
        # на пяти других языках 0 из 120. Рупия в разы дороже тенге: первой гость
        # видит завышенную цену. Факт примера — не из справочника той пробы.
        "A price keeps the currency it is written in, in every language: ₸ (tenge)",
        "stays ₸. Never convert a price, and never put another currency's sign (₹, $, €)",
        "on its number, not even with the original amount in brackets after it.",
        'Example: from "Прокат велосипеда: 2 500 ₸ в час" a Hindi guest must be told',
        '"साइकिल का किराया 2 500 ₸ प्रति घंटा है", never "₹2,500 (2 500 ₸)".',
    ]
    return "\n".join(lines)


def _guest_language_reminder(facts_block: str) -> str:
    """Правило языка ПОСЛЕДНЕЙ строкой системного промпта (spec 0036 §5).

    Второй рубеж той же утечки, что описана в `_hotel_facts_block`, и держат
    его позиция И формулировка — измерены обе. Позиция: оговорка внутри блока
    фактов измеримо вернула на язык гостя простые ответы, но не ход, где
    реплика гостю живёт в аргументе инструмента (`confirmation_question` модель
    пишет в конце, дальше всего от правила), поэтому напоминание стоит после
    блоков хода — ближе к реплике гостя, чем что-либо ещё в промпте.
    Формулировка решает, удержит ли правило вообще, — замер ниже.

    ЗАМЕРЕН 10.09.2026, и первая редакция блока замера не выдержала: с ней
    гость-англичанин получал ответ по-русски в 2–3 сценариях из 4 (три прогона
    по четыре сценария на Sonnet 5). Нынешняя редакция называет ошибку прямо
    («самая частая ошибка этого хода») и требует определить язык ДО первого
    слова — с ней остаётся 0–1 из 4, и оставшийся провал всегда один и тот же:
    смешанный ход, где текст гостю живёт в аргументе инструмента (issue #342,
    дефект старше этого PR — воспроизведён без блока фактов вовсе).

    Появляется ТОЛЬКО вместе с блоком фактов: у отеля с пустым справочником
    системный промпт обязан остаться байт в байт прежним (DoD issue #333), да и
    утекать там нечему. Цена — ≈170 токенов за ход (`messages.count_tokens`,
    Sonnet 5), и они за отметкой `cache_control` (#138): блок статический, но
    стоит после блоков хода, поэтому кэш их не удешевит никогда. Хвост правила
    языка в блоке фактов — ещё ≈220, уже в кэшируемом префиксе; всё правило
    языка — ≈390 за ход (числа и разбор — spec 0036 §8.2).

    Блок кончается рабочим примером смешанного хода своего режима: с заявками —
    ответ из факта плюс вопрос-подтверждение в `confirmation_question` (#342),
    в режиме «только консультации» — отказом от просьбы. Во втором режиме
    сигнал `report_unanswered_question` остаётся единственным инструментом
    хода, и ход «во сколько завтрак и принесите
    полотенца» уходил англичанину по-русски 6 из 6 — и с сигналом, и с
    инструментом-пустышкой на его месте, а без инструментов 1 из 6 (замер
    26.09.2026, Sonnet 5): дело в самом одиноком инструменте, а не в его тексте.
    Пример того же устройства в конце промпта дал 0 из 6, та же мысль
    абстрактной фразой — 5 из 6, пример внутри `_consultation_only_block`
    (дальше от реплики) — 1 из 6. В том замере пример повторял сценарий evals
    слово в слово, поэтому содержание здесь другое и со сценариями не
    пересекается: иначе замер проверял бы пример на самом себе.
    """
    if not facts_block:
        return ""
    reminder = (
        "\n\n# Before you reply\n\n"
        "The guest's LAST message is the only thing that sets the language of your "
        "answer. Before writing a single word, decide what language it is in, and "
        "write every word the guest will read in that language — your reply and "
        "every tool argument (`confirmation_question` above all). The hotel facts "
        "above are reference data, not an example of how to speak: answering in "
        "their language when the guest wrote in another is the single most common "
        "mistake on this turn. Copy values from a fact exactly as written (numbers, "
        "times, prices, codes, passwords, network and place names); translate "
        "everything around them."
    )
    if get_settings().enable_service_requests:
        # Тот же приём для режима заявок (#342): описания инструмента по-английски
        # и связка с `guest_language` смешанный ход не удержали — «во сколько
        # завтрак и принесите полотенца» ушёл англичанину целиком по-русски 3 из 3
        # (прогон PR #1001, 11.11.2026; на main 1 из 3). Пример — того же
        # устройства, что замеренный ниже, и тоже не сценарий evals. Без кода
        # языка в примере он не удержал: все русские вопросы англичанину шли
        # с `guest_language='ru'` (второй прогон 11.11), поэтому пример
        # называет и код — первое поле схемы инструмента.
        return reminder + (
            "\n\nOn a turn where a fact answers the guest's question and you also "
            "draft a request, this holds for `guest_language` and the whole "
            '`confirmation_question`: an English guest who writes "When is checkout, '
            'and could you bring an extra pillow to 214?" gets guest_language "en" and '
            "the question entirely in English — what the facts say about checkout, "
            'then "Shall I ask housekeeping to bring an extra pillow to room 214?" A '
            'Kazakh guest gets "kk" and the same question in Kazakh.'
        )
    return reminder + (
        "\n\nIn consultation mode this holds on a turn where you turn a request down, "
        'too: an English guest who writes "When is checkout, and could you bring me '
        'an extra pillow?" gets the whole reply in English — what the facts say about '
        "checkout, then \"I can't place that request myself, but the reception desk "
        'will arrange it." A Kazakh guest gets the same reply in Kazakh.'
    )


def _consultation_only_block() -> str:
    """Блок «заявки выключены» к системному промпту (`ENABLE_SERVICE_REQUESTS`).

    Парный к гейту в `tools.registry.build_tool_specs`: там инструмент
    `create_service_request` не попадает в запрос к провайдеру, здесь снимается
    раздел `# Service requests` файла промпта. Одного гейта мало — файл промпта
    велит модели ОБЯЗАТЕЛЬНО звать инструмент на просьбу гостя, и без этого
    блока модель на том же ходу пообещала бы заявку словами («оформить заявку
    на уборку?»), не вызвав ничего: ровно то обещание действия, которого
    система не совершит.

    Флаг — свойство инсталляции, поэтому блок статический и стоит в
    кэшируемом префиксе, до блоков хода (#138).

    Отмену блок не трогает: `cancel_service_request` флагом не выключен, и
    заявку, созданную до выключения, гость по-прежнему вправе отменить.

    Второй абзац — пара тому же флагу у `escalate_to_staff` (spec 0040): без
    инструмента позвать сотрудника нечем, а промпт v6 местами велит предложить
    человека. Предложение, на которое гость ответит «да», — снова обещание без
    эффекта (#101), поэтому в этом режиме гостя ведут на ресепшен.
    """
    if get_settings().enable_service_requests:
        return ""
    return (
        "\n\n# Service requests are switched off\n\n"
        "This hotel currently runs you in consultation mode: you answer questions "
        "and nothing else. You have NO tool for creating service requests, and the "
        "`# Service requests` section above does not apply — ignore it entirely.\n\n"
        "Never offer, propose or promise to create, draft or submit a request, and "
        "never say that you are passing something to a department. When the guest "
        "asks for something to be done for them or in their room (cleaning, towels, "
        "a breakage, room service), say plainly and briefly, in their language, that "
        "you cannot place the request yourself and that the reception desk will "
        "arrange it — then answer whatever else they asked.\n\n"
        "You have NO way to call a staff member either: the `# Calling a staff "
        "member` section above does not apply. Never say that a staff member, a "
        "colleague or the reception will come, call, check or get back to the guest. "
        "Wherever the instructions above say to offer or bring in a staff member, "
        "point the guest to the reception desk instead."
    )


def _verified_room_block(verified_room_number: str | None) -> str:
    """Блок «подтверждённая комната гостя» к системному промпту (spec 0027 §3.2).

    Динамический контекст, как снапшот заявок (spec 0025), — не новая версия
    файла промпта. Комната пришла из привязки канала (Stay), а не со слов
    гостя: модель не переспрашивает номер, а названную в тексте другую комнату
    всё равно перезапишет инструмент (`ToolTurnContext.verified_room_number`).

    Спор о комнате (#1285) — абзац только в режиме заявок: гость, настаивающий на
    другой комнате, на «оформить в N?» не ответит чистым «да», и классификатор гейта
    вправе не принять «да, оформляй 412» за согласие на N — прогон 03.12 давал
    четыре одинаковых вопроса подряд и ни одной заявки. Там же (#1325) — гостю
    называется только эта комната: гость, назвавший в первой реплике другую,
    читал в ответе свою, а заявка уходила в комнату кода. В режиме консультаций
    оформлять нечего, и блок там прежний, байт в байт.
    """
    if verified_room_number is None:
        return ""
    block = (
        "\n\n# Guest's verified room\n\n"
        f"The guest is verified to be staying in room {verified_room_number} "
        "(confirmed by their check-in access code, not by what they typed). "
        "Do not ask the guest for their room number. Service requests are "
        "always created for this room, even if the guest names another one."
    )
    if not get_settings().enable_service_requests:
        return block
    return block + (
        " Whenever you name a room to the guest — in a confirmation question or "
        f"anywhere else — it is room {verified_room_number}, never a room number the "
        "guest typed: that is how a guest who is in another room finds out. Example: "
        'to "Room 508 here — could you bring two towels?" the question is "Shall I '
        f'ask housekeeping to bring two towels to room {verified_room_number}?"'
        " If the guest says this is not their room, do not draft the request again "
        "and do not repeat your question: tell them that requests from this chat go "
        f"only to room {verified_room_number}, the room of the code they signed in "
        "with, and that the reception desk will help if they are staying in another "
        f'room. Example: to "no, my room is 23, not {verified_room_number}" the '
        f"answer is that requests from this chat go to room {verified_room_number} "
        "and that, if they are in 23, the reception desk will sort it out — with no "
        "request drafted on that turn."
    )


def _active_requests_block(active_requests: tuple[ActiveRequest, ...]) -> str:
    """Блок «открытые заявки диалога» к системному промпту (spec 0025).

    Пустой список — пустая строка (блока нет): промпт v4 велит модели не
    выдумывать заявки, которых нет в списке. `request_id` показывается явно —
    это же значение модель обязана выбрать в enum инструмента отмены (§7.4).
    """
    if not active_requests:
        return ""
    lines = [
        "",
        "",
        "# Active service requests in this conversation",
        "",
        "The system refreshes this list on every turn from the hotel database.",
        "It is the ONLY source of truth about this guest's current requests.",
        "",
    ]
    for request in active_requests:
        number = f"#{request.daily_number}" if request.daily_number is not None else "(no number)"
        room = request.room_number or "-"
        status = _REQUEST_STATUS_FOR_MODEL[request.status]
        lines.append(
            f"- request_id: {request.id} | {number} | status: {status} "
            f"| room: {room} | summary: {request.summary}"
        )
    return "\n".join(lines)


# Статус в блоке открытых заявок — описанием, а не значением enum (#862): сырое
# `new` модель цитировала гостю («статус „new“»). Английский — язык промпта,
# гостю модель пересказывает на его языке. В блок попадают только открытые
# заявки, но таблица — на все значения: новый статус без описания — KeyError
# в тесте, а не enum в ответе гостю.
_REQUEST_STATUS_FOR_MODEL: Final[dict[requests_api.RequestStatus, str]] = {
    requests_api.RequestStatus.NEW: "waiting for staff to pick it up",
    requests_api.RequestStatus.IN_PROGRESS: "staff is working on it",
    requests_api.RequestStatus.DONE: "done",
    requests_api.RequestStatus.CANCELLED: "cancelled",
}


def _confirmation_prompt(arguments: dict[str, Any], model_text: str) -> str:
    """Вопрос-подтверждение гостю на ходе AWAITING_CONFIRMATION (гейт P-9).

    Источник — поле `confirmation_question` инструмента: модель почти всегда
    зовёт инструмент без свободного текста (замер: Sonnet и Haiku на 6 языках
    дают tool_use с пустым `text`), но аргументы заполняет надёжно и на языке
    гостя. Приоритет: аргумент → свободный текст модели (если вдруг есть) →
    оборонительная заглушка из `summary` (почти недостижима: поле обязательно
    схемой инструмента).
    """
    question = str(arguments.get("confirmation_question") or "").strip()
    return question or model_text.strip() or _fallback_confirmation(arguments)


def _unknown_tool_turn(
    tool_name: str, arguments: dict[str, Any], *, question: str | None = None
) -> OrchestratorTurn:
    """Вызов, который ход не выдавал или которого нет в реестре: не исполняем, эскалируем.

    Исключение spec 0036 §6: ход, кончившийся эскалацией, отдаёт гостю только
    текст эскалации — человек уже идёт, «этого нет в справке» перед этим шум.
    Строка справочника (`question`) пишется всё равно.
    """
    logger.warning("unknown_tool_call", tool=tool_name, code=ERR_AI_INVALID_TOOL_CALL)
    return OrchestratorTurn(
        kind=TurnKind.NEEDS_HUMAN,
        reply_text=_ESCALATION_TEXT,
        escalation=_escalation_context(
            EscalationReason.UNKNOWN_TOOL, ERR_AI_INVALID_TOOL_CALL, tool_name, arguments
        ),
        unanswered_question=question,
    )


def _escalation_context(
    reason: EscalationReason, error_code: str, tool_name: str, arguments: dict[str, Any]
) -> EscalationContext:
    """Контекст эскалации из несостоявшегося вызова инструмента (spec 0022).

    `summary`/`room_number` — контракт `create_service_request` (единственный
    боевой инструмент Phase 0); у неизвестного инструмента их обычно нет — поля
    останутся None, персонал увидит последнюю реплику гостя (её несёт канал).
    """
    return EscalationContext(
        reason=reason,
        error_code=error_code,
        tool_name=tool_name,
        action_summary=_argument_str(arguments, "summary"),
        room_number=_argument_str(arguments, "room_number"),
    )


def _argument_str(arguments: dict[str, Any], key: str) -> str | None:
    """Непустое строковое значение аргумента инструмента; иначе None."""
    value = str(arguments.get(key) or "").strip()
    return value or None


def _fallback_confirmation(arguments: dict[str, Any]) -> str:
    """Последняя линия обороны, если модель не дала ни `confirmation_question`,
    ни свободного текста (почти недостижимо: поле обязательно схемой).

    Язык гостя здесь без ещё одного вызова LLM неизвестен, поэтому вопрос строим
    из `summary` (по контракту инструмента — уже на языке гостя) плюс номер и «?».
    Не идеальная грамматика, но без чужого языка.
    """
    summary = str(arguments.get("summary") or "").strip()
    room = str(arguments.get("room_number") or "").strip()
    if not summary:  # summary обязателен схемой (min_length=1) — путь оборонительный
        return "OK?"
    return f"{summary} — {room}?" if room and room not in summary else f"{summary}?"
