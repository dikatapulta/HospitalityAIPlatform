"""«Наставник»: что уходит в OpenAI (spec 0048 §9; ревью PR #512, Н-15).

Номер карты в тексте сотрудника маскируется на входе кабинета — до модели и до записи
диалога (NG-3). Имя, логин и `user_id` сотрудника не попадают ни в один запрос к модели:
ни в поток ответа, ни в резюме, ни в эмбеддинги. Провайдеры — Fake-адаптеры (ADR-007).
"""

# ruff: noqa: F811

from __future__ import annotations

import json
from datetime import timedelta

from hospitality.ai.gateway.api import MockEmbeddingProvider, MockLlmProvider
from hospitality.ai.mentor.common import MentorProviders
from hospitality.ai.mentor.tests.conftest import providers
from hospitality.modules.mentor import api as mentor_api
from hospitality.platform.models import StaffRole
from hospitality.shared.db import utc_now
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal.tests.conftest import PortalHotel, submit_login
from hospitality.staff_portal.tests.test_mentor import (  # noqa: F401  (фикстура-реимпорт)
    Portal,
    _events,
    _hotel,
    _mentor_models,
    _post,
    portal,
)
from tests.test_staff_auth import create_staff_user, unique_login

CARD = "4111 1111 1111 1111"
MASKED = "[card ****1111]"
NAME = "Жанар Сагындыкова"
DAY = timedelta(days=1)


def _sent(fakes: MentorProviders) -> str:
    """Всё, что получили Fake-адаптеры: запросы чата и потока целиком, тексты эмбеддингов."""
    assert isinstance(fakes.chat, MockLlmProvider)
    assert isinstance(fakes.streaming, MockLlmProvider)
    assert isinstance(fakes.embeddings, MockEmbeddingProvider)
    requests = [*fakes.chat.calls, *fakes.streaming.calls]
    texts = [json.dumps(r.model_dump(), ensure_ascii=False, default=str) for r in requests]
    return "\n".join([*texts, *(text for call in fakes.embeddings.calls for text in call)])


async def _every_turn(portal: Portal, text: str) -> None:
    """«Спросить» дважды, тема и ответ «Тренировки», вопрос и ответ экзамена — с `text`."""
    for path, body in [
        ("/ask", {"message": f"Гость сказал: {text}. Что делать?"}),
        ("/ask", {"message": f"А если гость повторит {text}?"}),
        ("/quiz/new", {"text": f"тема {text}"}),
        ("/quiz/answer", {"message": f"Запишу {text} в журнал"}),
    ]:
        assert (await _post(portal.client, path, body)).status_code == 200
    started = await _post(portal.client, "/exam/start", {"chapter_number": None})
    attempt_id = started.json()["attempt_id"]
    asked = _events((await _post(portal.client, "/exam/next", {"attempt_id": attempt_id})).text)
    assert asked[-1][0] == "done"
    answer = {"message": f"Попрошу {text}", "attempt_id": attempt_id, "turn": 1}
    checked = _events((await _post(portal.client, "/exam/answer", answer)).text)
    assert checked[-1][0] == "done"


async def test_card_number_is_masked_before_model_and_dialog(
    portal: Portal, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    staff_login = unique_login()
    user_id = await create_staff_user(
        staff_login, tenant_id=portal_hotel.tenant_id, role=StaffRole.STAFF
    )
    await submit_login(portal.client, staff_login)
    fakes = providers(answer="Оценка: верно\nНомер карты не записывают.")
    portal.answer_with(fakes)

    await _every_turn(portal, CARD)

    sent = _sent(fakes)
    assert MASKED in sent
    assert CARD not in sent and CARD.replace(" ", "") not in sent
    with tenant_context(portal_hotel.tenant_id):
        stored = [
            message.text
            for mode in (mentor_api.ConversationMode.ASK, mentor_api.ConversationMode.QUIZ)
            if (dialog := await mentor_api.get_conversation(user_id, mode)) is not None
            for message in dialog.messages
        ]
    assert sum(MASKED in text for text in stored) == 3  # два вопроса и ответ «Тренировки»
    assert not any(CARD in text for text in stored)
    # Ответ без статьи — оба вопроса «Спросить» легли в «Без ответа» уже маскированными.
    with tenant_context(portal_hotel.tenant_id):
        unanswered = await mentor_api.list_unanswered(created_after=utc_now() - DAY, limit=10)
    assert len(unanswered) == 2 and all(MASKED in row.question for row in unanswered)


async def test_name_login_and_user_id_never_reach_the_model(
    portal: Portal, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    staff_login = unique_login()
    user_id = await create_staff_user(
        staff_login, tenant_id=portal_hotel.tenant_id, role=StaffRole.STAFF, display_name=NAME
    )
    await submit_login(portal.client, staff_login)
    # Длинный ответ: на втором вопросе история больше бюджета — идёт и вызов резюме. Ссылка
    # на статью — иначе «Спросить» покажет и запишет постоянный текст (spec 0110 §4).
    fakes = providers(answer="Оценка: верно\n[Статья 2] " + "Поздоровайтесь с гостем. " * 400)
    portal.answer_with(fakes)

    await _every_turn(portal, "бронь")

    assert isinstance(fakes.chat, MockLlmProvider) and fakes.chat.calls  # резюме было
    sent = _sent(fakes)
    for secret in (NAME, "Жанар", "Сагындыкова", staff_login, str(user_id), user_id.hex):
        assert secret not in sent, secret
