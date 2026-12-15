"""Рубеж языка ответа гостю (spec 0089, issue #1250) — на Fake-провайдере.

Поведение модели не симулируется (§8, правило 7): тесты держат контракт — когда
рубеж зовёт модель, что ей уходит, что получает гость, что сбой рубежа не
отнимает у гостя реплику и что исполненное ходом не повторяется.
"""

from __future__ import annotations

import time
import uuid

import pytest
from prometheus_client import REGISTRY

from hospitality.ai import orchestrator, reply_language_gate
from hospitality.ai.gateway.api import (
    Deadline,
    LlmRequest,
    MockLlmProvider,
    MockTurn,
    ScriptedLlmProvider,
    ToolCall,
)
from hospitality.ai.orchestrator import PendingAction, TurnKind
from hospitality.ai.prompts import load_prompt
from hospitality.modules.requests import api as requests_api
from hospitality.shared.alphabet import Alphabet
from hospitality.shared.tenancy import tenant_context

ENGLISH_GUEST = "What time is breakfast?"
RUSSIAN_REPLY = "Завтрак с 07:00 до 10:30 на втором этаже."
ENGLISH_REPLY = "Breakfast is from 07:00 to 10:30 on the second floor."
HINDI_GUEST = "कृपया कमरा 305 साफ़ कर दीजिए।"
TURKISH_GUEST = "Merhaba, odama 4 şişe içme suyu rica edebilir miyim?"
SPANISH_REPLY = (
    "Lo siento, no puedo gestionar esa solicitud directamente, pero la recepción del hotel "
    "podrá organizar la limpieza de su habitación 305."
)


@pytest.mark.parametrize(
    ("guest", "reply", "expected"),
    [
        (ENGLISH_GUEST, RUSSIAN_REPLY, Alphabet.LATIN),
        # Прогон 02.12: латиницы 21 буква из 39 — счётчик §8.2 смесь не сверяет, рубеж ловит.
        (
            "What is the Wi-Fi password?",
            "Пароль от Wi-Fi: сеть Grand-Guest, пароль welcome2026.",
            Alphabet.LATIN,
        ),
        # Живые прогоны 03.12 (#1284): английская реплика с русским словом — латиницы
        # 43–75 % букв, порог счётчика её не решает; латиница — по большинству слов.
        ("What time is завтрак?", RUSSIAN_REPLY, Alphabet.LATIN),
        (
            "How much is a поздний выезд?",
            "У меня нет информации о стоимости позднего выезда.",
            Alphabet.LATIN,
        ),
        ("The кондиционер is not working in my room.", RUSSIAN_REPLY, Alphabet.LATIN),
        ("What time is завтрак?", ENGLISH_REPLY, None),
        # Большинство слов кириллицей — гость кириллический, рубеж не трогает.
        ("Где пароль от wifi?", ENGLISH_REPLY, None),
        (HINDI_GUEST, "Maine aapka request record kiya hai.", Alphabet.OTHER),
        (HINDI_GUEST, "I have passed your request to housekeeping.", Alphabet.OTHER),
        # Транслит — латиница; что это русский, решает модель и вернёт реплику как есть.
        ("Kakoi parol ot wifi?", RUSSIAN_REPLY, Alphabet.LATIN),
        (ENGLISH_GUEST, ENGLISH_REPLY, None),
        # Русское имя в английском ответе — всё ещё ответ латиницей.
        (ENGLISH_GUEST, "Breakfast is in the restaurant «Достык» on the ground floor.", None),
        # Кириллицу гостя рубеж не трогает (spec 0089 §2).
        ("Во сколько завтрак?", ENGLISH_REPLY, None),
        ("Таңғы ас қашан басталады?", RUSSIAN_REPLY, None),
        # Короткий гость — алфавит не решён; реплика без букв — сверять нечего.
        ("wifi?", RUSSIAN_REPLY, None),
        (ENGLISH_GUEST, "07:00–10:30 ✅", None),
        # Латинский ответ латинскому гостю — по языку (#1284 п. 2): ответы живых прогонов 03.12.
        ("Please clean my room, 305.", SPANISH_REPLY, Alphabet.LATIN),
        (
            "Is the pool open today?",
            "To bez pool hiện tại đang đóng cửa để sửa chữa.",
            Alphabet.LATIN,
        ),
        ("Thanks, the towels just arrived!", "Rất vui vì khăn đã đến với bạn!", Alphabet.LATIN),
        # Турку — английская строка (квота воды, прогон 03.12): тоже не его язык.
        (
            TURKISH_GUEST,
            "Bottled water: 2 free per day for your room. Shall I order?",
            Alphabet.LATIN,
        ),
        (TURKISH_GUEST, "Kahvaltı 07:00–10:30 arası, ikinci katta.", None),
        # Короткий английский гость и верный ответ — без вызова.
        ("Is the pool open today?", "Yes, the pool is open from 08:00 to 22:00.", None),
        # Ответ из одних имён и кодов — язык неуверен, вызова нет.
        ("What is the Wi-Fi password?", "Demo-Guest / sunrise2026", None),
    ],
)
def test_needs_rewrite(guest: str, reply: str, expected: Alphabet | None) -> None:
    assert reply_language_gate.needs_rewrite(guest, reply) is expected


def test_language_detector_failure_keeps_the_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сбой определителя языка (файл модели, библиотека) — реплика как есть, ход живёт."""

    def broken(text: str) -> dict[str, float]:
        raise OSError("model file is gone")

    monkeypatch.setattr(reply_language_gate, "language_probabilities", broken)
    assert reply_language_gate.needs_rewrite("Please clean my room, 305.", SPANISH_REPLY) is None
    # Сверка алфавита от определителя не зависит.
    assert reply_language_gate.needs_rewrite(ENGLISH_GUEST, RUSSIAN_REPLY) is Alphabet.LATIN


def _rewrites(tenant_id: uuid.UUID, result: str) -> float:
    value = REGISTRY.get_sample_value(
        "guest_reply_language_rewrites_total", {"tenant_id": str(tenant_id), "result": result}
    )
    return value or 0.0


async def test_rewrite_sends_guest_and_reply_as_data_and_returns_translation(
    demo_tenant: uuid.UUID,
) -> None:
    provider = MockLlmProvider(text=ENGLISH_REPLY)
    before = _rewrites(demo_tenant, "rewritten")
    with tenant_context(demo_tenant):
        rewrite = await reply_language_gate.in_guest_language(
            ENGLISH_GUEST, RUSSIAN_REPLY, provider=provider
        )

    assert rewrite is not None
    assert rewrite.text == ENGLISH_REPLY
    assert rewrite.cost_usd > 0
    (call,) = provider.calls
    assert call.system == load_prompt(reply_language_gate.PROMPT_NAME)
    assert call.tools == []
    content = call.messages[0].content
    assert f"<guest_message>\n{ENGLISH_GUEST}\n</guest_message>" in content
    assert f"<reply>\n{RUSSIAN_REPLY}\n</reply>" in content
    assert _rewrites(demo_tenant, "rewritten") == before + 1


async def test_spanish_reply_to_english_guest_is_rewritten(demo_tenant: uuid.UUID) -> None:
    """Алфавит совпал, язык нет (#1284 п. 2) — тот же вызов рубежа, гостю перевод."""
    english = "Sorry, I can't arrange that myself, but reception will clean room 305 for you."
    provider = MockLlmProvider(text=english)
    with tenant_context(demo_tenant):
        rewrite = await reply_language_gate.in_guest_language(
            "Please clean my room, 305.", SPANISH_REPLY, provider=provider
        )
    assert rewrite is not None
    assert rewrite.text == english
    assert len(provider.calls) == 1


async def test_reply_in_guest_alphabet_costs_no_call(demo_tenant: uuid.UUID) -> None:
    provider = MockLlmProvider(text="unused")
    with tenant_context(demo_tenant):
        rewrite = await reply_language_gate.in_guest_language(
            ENGLISH_GUEST, ENGLISH_REPLY, provider=provider
        )
    assert rewrite is None
    assert provider.calls == []


async def test_same_text_back_is_counted_as_unchanged(demo_tenant: uuid.UUID) -> None:
    """Ложная тревога (транслит, имена латиницей у китайского гостя) — та же реплика."""
    provider = MockLlmProvider(text=f"{RUSSIAN_REPLY}\n")
    before = _rewrites(demo_tenant, "unchanged")
    with tenant_context(demo_tenant):
        rewrite = await reply_language_gate.in_guest_language(
            "Kakoi parol ot wifi?", RUSSIAN_REPLY, provider=provider
        )
    assert rewrite is not None
    assert rewrite.text == RUSSIAN_REPLY
    assert _rewrites(demo_tenant, "unchanged") == before + 1


async def test_echoed_reply_tags_do_not_reach_the_guest(demo_tenant: uuid.UUID) -> None:
    provider = MockLlmProvider(text=f"<reply>\n{ENGLISH_REPLY}\n</reply>")
    with tenant_context(demo_tenant):
        rewrite = await reply_language_gate.in_guest_language(
            ENGLISH_GUEST, RUSSIAN_REPLY, provider=provider
        )
    assert rewrite is not None
    assert rewrite.text == ENGLISH_REPLY


async def test_empty_answer_keeps_the_original_reply(demo_tenant: uuid.UUID) -> None:
    provider = MockLlmProvider(text="  ")
    before = _rewrites(demo_tenant, "failed")
    with tenant_context(demo_tenant):
        rewrite = await reply_language_gate.in_guest_language(
            ENGLISH_GUEST, RUSSIAN_REPLY, provider=provider
        )
    assert rewrite is not None
    assert rewrite.text == RUSSIAN_REPLY
    assert _rewrites(demo_tenant, "failed") == before + 1


async def test_spent_turn_deadline_keeps_the_original_reply(demo_tenant: uuid.UUID) -> None:
    """Потолок хода исчерпан (spec 0055) — шлюз отказывает, гость получает исходную."""
    provider = MockLlmProvider(text=ENGLISH_REPLY)
    before = _rewrites(demo_tenant, "failed")
    with tenant_context(demo_tenant):
        rewrite = await reply_language_gate.in_guest_language(
            ENGLISH_GUEST,
            RUSSIAN_REPLY,
            provider=provider,
            deadline=Deadline(at=time.monotonic() - 1),
        )
    assert rewrite is not None
    assert rewrite.text == RUSSIAN_REPLY
    assert _rewrites(demo_tenant, "failed") == before + 1


async def test_unexpected_failure_keeps_the_turn(
    demo_tenant: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Дефект рубежа не превращает ход в деградацию: реплика уже собрана."""

    def broken(guest_text: str, reply_text: str) -> LlmRequest:
        raise RuntimeError("boom")

    monkeypatch.setattr(reply_language_gate, "build_request", broken)
    before = _rewrites(demo_tenant, "failed")
    provider = ScriptedLlmProvider([MockTurn(text=RUSSIAN_REPLY)])
    with tenant_context(demo_tenant):
        turn = await orchestrator.handle_message(message=ENGLISH_GUEST, provider=provider)
    assert turn.kind is TurnKind.REPLY
    assert turn.reply_text == RUSSIAN_REPLY
    assert _rewrites(demo_tenant, "failed") == before + 1


async def test_turn_reply_is_rewritten_and_both_calls_are_paid(demo_tenant: uuid.UUID) -> None:
    with tenant_context(demo_tenant):
        single = await orchestrator.handle_message(
            message=ENGLISH_GUEST, provider=MockLlmProvider(text=ENGLISH_REPLY)
        )
        provider = ScriptedLlmProvider([MockTurn(text=RUSSIAN_REPLY), MockTurn(text=ENGLISH_REPLY)])
        turn = await orchestrator.handle_message(message=ENGLISH_GUEST, provider=provider)

    assert turn.kind is TurnKind.REPLY
    assert turn.reply_text == ENGLISH_REPLY
    # Денежная ступень лимита чата видит и вызов рубежа (spec 0023 §5).
    assert turn.llm_cost_usd == 2 * single.llm_cost_usd
    assert provider.calls[1].system == load_prompt(reply_language_gate.PROMPT_NAME)


async def test_cyrillic_guest_turn_makes_one_call(demo_tenant: uuid.UUID) -> None:
    provider = MockLlmProvider(text=ENGLISH_REPLY)
    with tenant_context(demo_tenant):
        turn = await orchestrator.handle_message(message="Во сколько завтрак?", provider=provider)
    assert turn.reply_text == ENGLISH_REPLY
    assert len(provider.calls) == 1


def _towels_call() -> ToolCall:
    return ToolCall(
        id="toolu_towels",
        name="create_service_request",
        arguments={
            "category_key": "housekeeping",
            "summary": "towels to room 305",
            "room_number": "305",
            "confirmation_question": "Принести полотенца в номер 305?",
        },
    )


@pytest.mark.usefixtures("service_requests_enabled")
async def test_gate_question_is_rewritten_but_the_stored_action_is_not(
    demo_tenant: uuid.UUID,
) -> None:
    """Гость видит вопрос гейта P-9 на своём языке; на «да» исполнится сохранённое."""
    question = "Shall I bring towels to room 305?"
    provider = ScriptedLlmProvider([MockTurn(tool_calls=[_towels_call()]), MockTurn(text=question)])
    with tenant_context(demo_tenant):
        turn = await orchestrator.handle_message(
            message="Please bring towels to room 305", provider=provider
        )
        assert (await requests_api.list_requests(limit=1, offset=0)).total == 0

    assert turn.kind is TurnKind.AWAITING_CONFIRMATION
    assert turn.reply_text == question
    assert turn.pending_action == PendingAction(
        tool_name="create_service_request", arguments=_towels_call().arguments
    )


@pytest.mark.usefixtures("service_requests_enabled")
async def test_executed_action_is_not_repeated_by_the_rewrite(demo_tenant: uuid.UUID) -> None:
    verdict = ToolCall(
        id="toolu_verdict",
        name="resolve_confirmation",
        arguments={"decision": "confirm", "reply": "Готово, передаю в службу."},
    )
    done_text = "Done, I have passed it to housekeeping."
    provider = ScriptedLlmProvider([MockTurn(tool_calls=[verdict]), MockTurn(text=done_text)])
    pending = PendingAction(tool_name="create_service_request", arguments=_towels_call().arguments)
    with tenant_context(demo_tenant):
        turn = await orchestrator.handle_message(
            message="Yes, please go ahead with it.", pending_action=pending, provider=provider
        )
        total = (await requests_api.list_requests(limit=1, offset=0)).total

    assert turn.kind is TurnKind.ACTION_DONE
    assert turn.reply_text == done_text
    assert total == 1
    assert len(provider.calls) == 2
