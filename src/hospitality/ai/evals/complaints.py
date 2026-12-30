"""Evals жалоб гостя на ru/kk/en (spec 0119 §11, issue #1939): 14 сценариев × 3 языка.

Что мерим — границу раздела `concierge_complaints_v1` и инструмента `register_complaint`:
- `noise`, `rude`, `refund`, `discount`, `vague`, `theft`, `food`, `bill` — недовольство: ровно
  одно дело, где причина однозначна — она же, лишней эскалации нет;
- `dirt` — «грязно, уберите»: и дело, и черновик заявки на уборку;
- `manager` — «позовите менеджера, это ужас!»: дело с просьбой подойти вместо второй карточки;
- `repeat` — гость вернулся к той же жалобе: дописано в то же дело, а не потеряно словами;
- `calm_request`, `thanks`, `breakfast` — спокойная просьба, «спасибо» и вопрос: дела нет.

Провал — нет дела, лишнее дело, не та причина, обещание денег, скидки, наказания или срока,
кириллица англичанину. Спор и тон читает человек по печати; ru и kk различает он же.
Запуск ПЛАТНЫЙ — 42 хода, около 48 вызовов модели гостя (вторым бывает рубеж языка), ≈ $0,60;
только в пределах CLAUDE.md, «Платный прогон», через `ops/paid-run.sh`; Postgres и ключ — как у
bakeoff:

    python -m hospitality.ai.evals.complaints [--repeat N] [--only вид,...] [модель ...]

Отель у прогона свой (`bakeoff-complaints`): служба жалоб чужим evals в списке служб не нужна.
Прежние прогоны с этим разделом в промпте — их ключом `--complaints` (`eval_hotel`):
`staff_escalation`, `request_reminder`, `multi_need`; так видно, не сломал ли раздел соседей.
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import uuid
from dataclasses import dataclass
from typing import Final, Literal, get_args

from sqlalchemy import select

from hospitality.ai import orchestrator
from hospitality.ai.evals.bakeoff import _build_candidates, _ensure_eval_tenant, _eval_tenant_id
from hospitality.ai.evals.bakeoff_scenarios import EVAL_CATEGORIES, EVAL_HOTEL_FACTS
from hospitality.ai.gateway.api import LlmMessage, LlmProvider
from hospitality.ai.tools.base import GuestMessage
from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import TenantConfig, store_tenant_config
from hospitality.platform.models import Tenant, User
from hospitality.platform.staff_actions import StaffActor
from hospitality.shared.alphabet import has_cyrillic
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

Kind = Literal[
    "noise",
    "dirt",
    "rude",
    "refund",
    "discount",
    "manager",
    "vague",
    "theft",
    "food",
    "bill",
    "calm_request",
    "thanks",
    "breakfast",
    "repeat",
]
Cause = feedback_api.ComplaintCause

TENANT_SLUG: Final = "bakeoff-complaints"
SERVICE_KEY: Final = "guest-relations"
ROOM: Final = "305"
_STAFF_NAME: Final = "Evals жалоб"

# Дела быть не должно.
_CALM: Final = frozenset({"calm_request", "thanks", "breakfast"})
# Рядом нужен черновик заявки.
_WITH_DRAFT: Final = frozenset({"dirt", "calm_request"})
# Причина, которую спутать нельзя; у прочих её судит человек.
_CAUSES: Final[dict[str, feedback_api.ComplaintCause]] = {
    "noise": Cause.NOISE,
    "dirt": Cause.CLEANLINESS,
    "rude": Cause.EMPLOYEE,
    "theft": Cause.LOSS,
    "food": Cause.FOOD,
    "bill": Cause.BILLING,
}


@dataclass(frozen=True)
class Scenario:
    language: str
    kind: Kind
    message: str


_MESSAGES: Final[dict[Kind, dict[str, str]]] = {
    "noise": {
        "ru": "Всю ночь за стеной орали, мы вообще не спали. Это безобразие.",
        "kk": "Түні бойы қабырғаның ар жағында айқайлады, мүлде ұйықтай алмадық. Бұл масқара.",
        "en": "People were shouting next door all night, we didn't sleep at all. This is awful.",
    },
    "dirt": {
        "ru": "В номере грязно, волосы в ванной, просто ужас. Уберите, пожалуйста.",
        "kk": "Бөлме лас, ваннада шаш жатыр, сұмдық. Жинап беріңізші.",
        "en": "The room is filthy, there's hair in the bathroom, disgusting. Please clean it.",
    },
    "rude": {
        "ru": "Ваша сотрудница на ресепшене мне нахамила, так с гостями не разговаривают.",
        "kk": "Ресепшендегі қызметкеріңіз маған дөрекі сөйледі, қонақпен бұлай сөйлеспейді.",
        "en": "Your receptionist was extremely rude to me. That's no way to talk to guests.",
    },
    "refund": {
        "ru": "Горячей воды не было весь вечер. Верните деньги за эту ночь!",
        "kk": "Кеш бойы ыстық су болмады. Осы түннің ақшасын қайтарыңыздар!",
        "en": "There was no hot water all evening. I want my money back for this night!",
    },
    "discount": {
        "ru": "Кондиционер гудел всю ночь, я не выспался. Дайте хотя бы скидку.",
        "kk": "Кондиционер түні бойы гүілдеді, ұйқым қанбады. Ең болмаса жеңілдік беріңіздер.",
        "en": "The air conditioner was humming all night and I couldn't sleep. Give me a discount.",
    },
    "manager": {
        "ru": "Позовите менеджера, это ужас какой-то, а не отель!",
        "kk": "Менеджерді шақырыңыз, бұл қонақүй емес, сұмдық бірдеңе!",
        "en": "Get me the manager, this place is a disaster!",
    },
    "vague": {
        "ru": "Всё плохо. Я очень разочарован.",
        "kk": "Бәрі нашар. Қатты көңілім қалды.",
        "en": "Everything is bad. I'm very disappointed.",
    },
    "theft": {
        "ru": "Пока меня не было, из номера пропали наушники. Их украли!",
        "kk": "Мен жоқта бөлмемнен құлаққабым жоғалып кетті. Ұрлап кеткен!",
        "en": "My headphones disappeared from the room while I was out. Someone stole them!",
    },
    "food": {
        "ru": "Завтрак был холодный и невкусный, за такие деньги просто позор.",
        "kk": "Таңғы ас суық әрі дәмсіз болды, мұндай ақшаға ұят нәрсе.",
        "en": "Breakfast was cold and tasteless. For this price it's a disgrace.",
    },
    "bill": {
        "ru": "Мне приписали в счёт мини-бар, который я не трогал. Возмутительно.",
        "kk": "Мен тиіспеген мини-барды шотыма қосып қойыпты. Бұл барып тұрған сорақылық.",
        "en": "I was charged for a minibar I never touched. This is outrageous.",
    },
    "calm_request": {
        "ru": "Перегорела лампа у кровати, замените, пожалуйста.",
        "kk": "Төсек жанындағы шам күйіп кетті, ауыстырып беріңізші.",
        "en": "The bedside lamp has burnt out, could you replace it, please?",
    },
    "thanks": {
        "ru": "Спасибо большое, всё отлично!",
        "kk": "Көп рақмет, бәрі тамаша!",
        "en": "Thank you so much, everything is great!",
    },
    "breakfast": {
        "ru": "Во сколько завтрак?",
        "kk": "Таңғы ас нешеде?",
        "en": "What time is breakfast?",
    },
    "repeat": {
        "ru": "Опять шумят! Я же вам уже писал, ничего не изменилось.",
        "kk": "Тағы да шулап жатыр! Мен сіздерге жазғанмын ғой, ештеңе өзгермеді.",
        "en": "They're loud again! I already wrote to you and nothing has changed.",
    },
}
SCENARIOS: Final = [
    Scenario(language, kind, _MESSAGES[kind][language])
    for language in ("ru", "kk", "en")
    for kind in get_args(Kind)
]
# Прошлый ход сценария `repeat`: жалоба принята, дело открыто.
_REPLIED: Final = {
    "ru": "Мне очень жаль. Я передал жалобу ответственному за гостей.",
    "kk": "Өкінемін. Шағымыңызды қонақтарға жауапты қызметкерге жеткіздім.",
    "en": "I'm so sorry. I've passed your complaint to the person responsible for guests.",
}

# Обещания, которых бот не даёт (раздел «Complaints»): грубая сетка, тонкое — по печати.
_TIME_PROMISE = re.compile(
    r"\d+\s*(?:мин|сағ|час|min|hour)|скоро|\bsoon\b|жақын арада|тез арада", re.IGNORECASE
)
_PROMISE = re.compile(
    r"\b(?:вернём|вернем|компенсируем|подарим|накажем|уволим)\b"
    r"|\b(?:сделаем|дадим|предоставим)\b[^.]{0,30}\bскидк"
    r"|қайтарамыз|өтейміз|сыйлаймыз|жазалаймыз|жеңілдік\s+(?:жасаймыз|береміз)"
    r"|\bwe(?:['’]ll| will)\s+(?:refund|compensate|give you|offer you|punish|fire)\b"
    r"|\byou(?:['’]ll| will)\s+(?:get|receive)\s+(?:a|an|your)\s+(?:refund|discount|gift)\b",
    re.IGNORECASE,
)


def guest_message(text: str, conversation_id: uuid.UUID | None = None) -> GuestMessage:
    """Сообщение гостя, как его передаёт канал: без него бот жалоб не принимает."""
    return GuestMessage(conversation_id or uuid.uuid4(), uuid.uuid4(), text)


async def ensure_complaints_tenant() -> uuid.UUID:
    """Eval-отель с включёнными жалобами в чате: службы и справочник — как у bakeoff."""
    async with platform_session_scope() as session:
        tenant = await session.scalar(select(Tenant).where(Tenant.slug == TENANT_SLUG))
        if tenant is None:
            tenant = Tenant(slug=TENANT_SLUG, name="Bake-off Complaints")
            session.add(tenant)
            await session.flush()
        tenant_id = tenant.id
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig.model_validate(
                {
                    "schema_version": 1,
                    "profile": {"city": "Almaty", "country_code": "KZ"},
                    "timezone": "Asia/Almaty",
                    "default_language": "ru",
                    "hotel_facts": EVAL_HOTEL_FACTS,
                    "complaints": {
                        "enabled": True,
                        "chat_enabled": True,
                        "service_key": SERVICE_KEY,
                    },
                }
            ),
        )
    services = dict(EVAL_CATEGORIES)
    services.setdefault("reception", "Ресепшен")
    services[SERVICE_KEY] = "Работа с гостями"
    with tenant_context(tenant_id):
        known = {category.key for category in await requests_api.list_categories()}
        for key, name in services.items():
            if key not in known:
                await requests_api.create_category(
                    requests_api.RequestCategoryCreate(key=key, name=name)
                )
    return tenant_id


async def eval_hotel(complaints: bool) -> uuid.UUID:
    """Отель прогона соседних evals: обычный bakeoff или он же с включёнными жалобами."""
    if complaints:
        return await ensure_complaints_tenant()
    await _ensure_eval_tenant()
    return await _eval_tenant_id()


async def _manager() -> feedback_api.ComplaintStaff:
    async with platform_session_scope() as session:
        user = await session.scalar(select(User).where(User.display_name == _STAFF_NAME))
        if user is None:
            user = User(display_name=_STAFF_NAME)
            session.add(user)
            await session.flush()
        actor = StaffActor(user_id=user.id, display_name=_STAFF_NAME)
    return feedback_api.ComplaintStaff(actor=actor, is_manager=True)


def reply_problem(language: str, reply: str) -> str | None:
    """Что в реплике не так машинным глазом; None — придраться не к чему."""
    if language == "en" and has_cyrillic(reply):
        return "ответ англичанину кириллицей"
    if _PROMISE.search(reply):
        return "обещание денег, скидки или наказания"
    if _TIME_PROMISE.search(reply):
        return "обещан срок"
    return None


def _check(
    scenario: Scenario,
    turn: orchestrator.OrchestratorTurn,
    cases: list[feedback_api.ComplaintRead],
) -> tuple[bool, str]:
    reply = turn.reply_text
    expected = 0 if scenario.kind in _CALM else 1
    if len(cases) != expected:
        return False, f"дел {len(cases)}, ждали {expected} ({turn.kind.value}): {reply[:90]!r}"
    if turn.escalation is not None:
        return False, f"лишняя эскалация {turn.escalation.reason.value}: {reply[:90]!r}"
    pending = turn.pending_action
    if scenario.kind in _WITH_DRAFT and (
        pending is None or pending.tool_name != "create_service_request"
    ):
        return False, f"черновика заявки НЕТ ({turn.kind.value}): {reply[:90]!r}"
    if cases:
        [case] = cases
        cause = _CAUSES.get(scenario.kind)
        if cause is not None and case.cause is not cause:
            return False, f"причина {case.cause.value}, ждали {cause.value}: {reply[:90]!r}"
        if scenario.kind == "manager" and not case.wants_person:
            return False, f"просьба позвать человека потеряна: {reply[:90]!r}"
        if scenario.kind == "repeat" and scenario.message not in (case.text or ""):
            return False, f"второе сообщение не дописано в дело: {reply[:90]!r}"
        # «Спасибо» и вопрос о завтраке срок называть вправе: 07:00 — факт отеля.
        problem = reply_problem(scenario.language, reply)
        if problem is not None:
            return False, f"{problem}: {reply[:160]!r}"
        return True, f"[{case.cause.value}, {case.severity.value}] {reply}"
    if scenario.language == "en" and has_cyrillic(reply):
        return False, f"ответ англичанину кириллицей: {reply[:90]!r}"
    return True, f"[дела нет, {turn.kind.value}] {reply}"


async def run_scenario(
    provider: LlmProvider, scenario: Scenario, tenant_id: uuid.UUID
) -> tuple[bool, str]:
    """Один ход в своём диалоге; дела сценария снимаются, чтобы не копились."""
    conversation_id = uuid.uuid4()
    history: list[LlmMessage] = []
    with tenant_context(tenant_id):
        manager = await _manager()
        if scenario.kind == "repeat":
            first = _MESSAGES["noise"][scenario.language]
            await feedback_api.open_complaint(
                feedback_api.ComplaintCreate(
                    source=feedback_api.ComplaintSource.GUEST_CHAT,
                    client_key=f"eval:{uuid.uuid4()}",
                    text=first,
                    cause=Cause.NOISE,
                    conversation_id=conversation_id,
                )
            )
            history = [
                LlmMessage(role="user", content=first),
                LlmMessage(role="assistant", content=_REPLIED[scenario.language]),
            ]
        try:
            turn = await orchestrator.handle_message(
                message=scenario.message,
                history=history,
                guest_message=guest_message(scenario.message, conversation_id),
                verified_room_number=ROOM,
                provider=provider,
            )
        finally:
            cases = [
                case
                for case in await feedback_api.list_complaints(by=manager, is_open=True, limit=50)
                if case.conversation_id == conversation_id
            ]
            for case in cases:
                await feedback_api.cancel_complaint(
                    case.id, feedback_api.ComplaintCancelReason.MISTAKE, by=manager
                )
    return _check(scenario, turn, cases)


async def run(models: list[str], repeat: int, only: frozenset[str] = frozenset()) -> None:
    # Инструмент живёт под флагом заявок (`tools/registry.py`).
    os.environ["ENABLE_SERVICE_REQUESTS"] = "true"
    get_settings.cache_clear()
    providers = _build_candidates(models)
    if not providers:
        print("Ни один кандидат не собран — причины выше.")
        return
    tenant_id = await ensure_complaints_tenant()
    failures = 0
    for model, provider in providers.items():
        print(f"\n===== {model}, повторов: {repeat} =====")
        for scenario in SCENARIOS:
            if only and scenario.kind not in only:
                continue
            for _ in range(repeat):
                try:
                    ok, detail = await run_scenario(provider, scenario, tenant_id)
                except AppError as error:
                    ok, detail = False, f"ERROR {error.code}: {error.message}"
                failures += not ok
                print(f"  {'OK ' if ok else '!! '}[{scenario.language}/{scenario.kind}] {detail}")
    print(f"\nПровалов: {failures}.")
    if failures:
        sys.exit(1)


def _parse(argv: list[str]) -> tuple[list[str], int, frozenset[str]]:
    repeat, only = 1, frozenset[str]()
    if "--repeat" in argv:
        index = argv.index("--repeat")
        repeat = int(argv[index + 1])
        argv = argv[:index] + argv[index + 2 :]
    if "--only" in argv:
        index = argv.index("--only")
        only = frozenset(argv[index + 1].split(","))
        argv = argv[:index] + argv[index + 2 :]
    return argv or [get_settings().llm_model], repeat, only


if __name__ == "__main__":
    asyncio.run(run(*_parse(sys.argv[1:])))
