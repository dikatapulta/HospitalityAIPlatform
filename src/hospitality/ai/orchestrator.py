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

Здесь — вход и два вида хода; части хода живут рядом (R-3, #345):
`system_prompt_blocks` — блоки системного промпта (порядок склейки — здесь, в
`_handle_new_request`), `confirmation_gate` — ответ модели → гейт P-9,
`confirmation_classifier` — вердикт хода подтверждения, `action_execution` —
исполнение действий и реплика гостю, `unanswered_question` — сигнал «факта
нет», `turn_outcome` — типы исхода (здесь их реэкспорт).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import replace

from hospitality.ai import reply_language_gate
from hospitality.ai.action_execution import execute_calls, unknown_tool_turn
from hospitality.ai.city_guide import city_guide_block
from hospitality.ai.concierge_city import concierge_city_block
from hospitality.ai.confirmation_classifier import ConfirmationDecision, classify_confirmation
from hospitality.ai.confirmation_gate import turn_from_response
from hospitality.ai.gateway import api as gateway
from hospitality.ai.gateway.api import Deadline, LlmMessage, LlmProvider, LlmRequest
from hospitality.ai.prompts import load_prompt
from hospitality.ai.reception_fact import hotel_facts_for_turn
from hospitality.ai.stay_extension import stay_extension_block
from hospitality.ai.system_prompt_blocks import (
    active_requests_block,
    complaints_block,
    consultation_only_block,
    guest_language_reminder,
    hotel_facts_block,
    verified_room_block,
)
from hospitality.ai.tools import register_complaint, registry
from hospitality.ai.tools.base import ActiveRequest, GuestMessage, ToolTurnContext

# Типы исхода — публичный контракт оркестратора (README, «Публичный API»);
# живут в лист-модуле `turn_outcome`, чтобы части хода не импортировали
# оркестратор по кругу. `X as X` — явный реэкспорт для mypy strict.
from hospitality.ai.turn_outcome import OrchestratorTurn as OrchestratorTurn
from hospitality.ai.turn_outcome import PendingAction as PendingAction
from hospitality.ai.turn_outcome import TurnKind as TurnKind
from hospitality.ai.unanswered_question import unanswered_question_tool_spec
from hospitality.platform.config import TenantConfig, hotel_facts_total_chars, load_tenant_config
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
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


# Резерв ответа на отказ гостя, если классификатор не дал реплики, —
# трёхъязычный, как все резервы хода (почему — комментарий к
# `action_execution._ESCALATION_TEXT`).
_DECLINED_TEXT = (
    "Жақсы, ештеңе рәсімдемеймін.\n"
    "Хорошо, ничего не оформляю.\n"
    "All right, I won't place any request."
)


async def handle_message(
    *,
    message: str,
    history: list[LlmMessage] | None = None,
    pending_action: PendingAction | None = None,
    active_requests: Sequence[ActiveRequest] = (),
    verified_room_number: str | None = None,
    verified_stay_id: uuid.UUID | None = None,
    guest_message: GuestMessage | None = None,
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
    показывается. `guest_message` — то же сообщение в канале: на нём стоит дело о
    жалобе (spec 0119 §5); без него жалобу бот не принимает. `provider`
    переопределяют тесты и композиция; бизнес-код зовёт без него — боевой
    провайдер модели `LLM_MODEL`. `deadline` — потолок ожидания гостя (spec
    0055): один на ход, его делят все вызовы шлюза этого хода.
    """
    context = ToolTurnContext(
        active_requests=tuple(active_requests),
        verified_room_number=verified_room_number,
        verified_stay_id=verified_stay_id,
        guest_message=guest_message,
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
    classified: bool = False,
) -> OrchestratorTurn:
    """Обычный ход: консьерж-промпт + инструменты реестра, гейт на предложении.

    `classified` — реплику гостя уже судил классификатор хода подтверждения
    (вердикт `other`): гейт её второй раз не классифицирует (#861).
    """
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
        complaints = config.complaints
        context = replace(
            context,
            service_quotas=config.service_quotas,
            takes_complaints=complaints.enabled and complaints.chat_enabled,
        )
    # Прибор §9 спеки 0036, парный к строке выше: видно и то, что справочник
    # доехал до промпта, и во что он обходится. Второе не бюрократия — ход со
    # справочником дорожает почти вдвое (§4), а потолок `LLM_TENANT_DAILY_
    # BUDGET_USD` у тенанта один на всё: упёршись в него, отель замолкает
    # (ERR-AI-002). Знаки считает `hotel_facts_total_chars` — та же арифметика,
    # что у предела схемы и у счётчика страницы (P-12).
    logger.info("hotel_facts_in_context", count=len(facts), chars=hotel_facts_total_chars(facts))
    facts_block = hotel_facts_block(facts)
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
        + complaints_block(register_complaint.NAME in registry.offered_tool_names(context))
        + facts_block
        + city_guide_block(config)
        + consultation_only_block()
    )
    request = LlmRequest(
        messages=[*(history or []), LlmMessage(role="user", content=message)],
        system=stable
        + verified_room_block(context.verified_room_number)
        + extension_block
        + weather_block
        + active_requests_block(context.active_requests)
        + guest_language_reminder(facts_block),
        system_cache_prefix=stable,
        tools=[
            *await registry.build_tool_specs(context, config),
            # Сигнал — не из реестра (§7.3): сервиса ядра он не зовёт. Объявлен
            # на КАЖДОМ обычном ходу, в том числе у отеля с пустым справочником:
            # там не покрыт фактом любой вопрос, и список вопросов — единственный
            # способ узнать, чем справочник заполнять (spec 0036 §6).
            unanswered_question_tool_spec(),
        ],
    )
    # AppError провайдера (ERR-AI-001/002/003) пробрасывается — деградацию при
    # недоступности LLM обрабатывает канал (§7.8), а не оркестратор. Так же — и
    # неполный ответ (ERR-AI-007, #236): оборванный лимитом вызов инструмента
    # несёт правдоподобно неполные аргументы, и исполнять его нельзя.
    response = await gateway.complete_whole(request, provider=provider, deadline=deadline)
    turn = await turn_from_response(
        response,
        context,
        offered=frozenset(spec.name for spec in request.tools),
        message=message,
        history=history,
        provider=provider,
        deadline=deadline,
        classified=classified,
    )
    # У хода может быть и цена классификатора гейта (#858) — складываем.
    return replace(turn, llm_cost_usd=turn.llm_cost_usd + response.cost_usd)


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
    decision, reply, cost_usd = await classify_confirmation(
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
            turn = unknown_tool_turn(stale.tool_name, stale.arguments)
            return replace(turn, llm_cost_usd=cost_usd)
        executed = await execute_calls(calls, context=context, reply_text=reply)
        # Предложение родилось рядом с жалобой — заявка ложится к делу (spec 0119 §5).
        complaint_id = pending_action.complaint_id
        await register_complaint.link_requests(complaint_id, executed.created_request_ids)
        return replace(executed, llm_cost_usd=cost_usd, complaint_id=complaint_id)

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
        message=message,
        history=history,
        context=context,
        provider=provider,
        deadline=deadline,
        classified=True,
    )
    return replace(turn, llm_cost_usd=turn.llm_cost_usd + cost_usd)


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
