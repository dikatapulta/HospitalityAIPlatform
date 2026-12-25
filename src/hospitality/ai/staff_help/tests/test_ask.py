"""Ход вопроса «Помощнику» (spec 0094 §3, §11 «ask()»).

Fake-адаптер шлюза вместо модели (ADR-007): что ответит настоящая модель, мерят evals
`ai/evals/staff_help.py` с согласия основателя. Здесь — что ход отдаёт модели и что делает
с её ответом.
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select, update
from structlog.testing import capture_logs

from hospitality.ai.gateway.api import (
    ERR_AI_PROVIDER_ERROR,
    LlmRequest,
    MockLlmProvider,
    ToolCall,
)
from hospitality.ai.gateway.provider import LlmProviderError
from hospitality.ai.staff_help import ask as ask_module
from hospitality.ai.staff_help import catalog, tours
from hospitality.ai.staff_help.ask import UNAVAILABLE_TEXT, UNKNOWN_TEXT, HistoryTurn, ask
from hospitality.ai.staff_help.models import StaffHelpUnanswered
from hospitality.ai.staff_help.tests.conftest import (
    HOTEL_NAME,
    MEMOS_CONFIG,
    STAFF_NAME,
    hotel,  # noqa: F401
    member,
    staff_help_model,  # noqa: F401
)
from hospitality.ai.tools import staff_help_reply
from hospitality.channels.common import retention_steps
from hospitality.modules.memos import api as memos_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

pytestmark = pytest.mark.usefixtures("staff_help_model")


def _model(**arguments: Any) -> MockLlmProvider:
    return MockLlmProvider(
        text="",
        tool_calls=[ToolCall(id="call-1", name=staff_help_reply.NAME, arguments=arguments)],
    )


def _reply(article: str | None, reply: str, page: str | None) -> MockLlmProvider:
    return _model(language="ru", article=article, reply=reply, page=page)


async def _ask(
    staff: StaffContext, provider: MockLlmProvider, question: str = "как подписать?", **kw: Any
) -> ask_module.HelpAnswer:
    with tenant_context(staff.tenant_id):
        return await ask(staff, MEMOS_CONFIG, question=question, provider=provider, **kw)


async def _unanswered(tenant_id: uuid.UUID) -> list[str]:
    with tenant_context(tenant_id):
        async with session_scope() as session:
            return list(await session.scalars(select(StaffHelpUnanswered.question)))


def _request(provider: MockLlmProvider) -> LlmRequest:
    assert len(provider.calls) == 1
    return provider.calls[0]


async def test_answer_with_an_available_page_gets_a_link(hotel: uuid.UUID) -> None:
    staff = await member(hotel)
    provider = _reply("memo_sign", "Откройте «Ждут меня».", "memos_waiting")

    with capture_logs() as logs:
        answer = await _ask(staff, provider)

    assert answer.reply == "Откройте «Ждут меня»." and not answer.unanswered
    assert answer.link is not None
    assert answer.link.href == "/staff/help-hotel/memos/waiting#hint=memos-tab-waiting"
    request = _request(provider)
    assert request.purpose == "staff_help" and request.forced_tool == staff_help_reply.NAME
    assert request.max_tokens == ask_module.MAX_TOKENS
    account = request.messages[-1].content
    assert "level: staff" in account and "signature sample set: no" in account
    assert "memos and demands waiting for this employee: 0" in account
    assert "team_invite" not in account.split("</account>")[0]
    done = [log for log in logs if log["event"] == "staff_help.answered"]
    assert done == [
        {
            "event": "staff_help.answered",
            "log_level": "info",
            "module": "hospitality.ai.staff_help.ask",
            "article": "memo_sign",
            "page": "memos_waiting",
            "page_dropped": False,
            "unanswered": False,
        }
    ]
    assert await _unanswered(hotel) == []


async def test_no_article_means_unknown_text_and_one_unanswered_row(hotel: uuid.UUID) -> None:
    staff = await member(hotel)
    provider = _reply(None, "Наверное, у ресепшена", "memos_waiting")

    answer = await _ask(staff, provider, question="  как отменить бронь гостя?  ")

    assert answer.reply == UNKNOWN_TEXT and answer.unanswered and answer.link is None
    assert await _unanswered(hotel) == ["как отменить бронь гостя?"]
    columns = {column.name for column in StaffHelpUnanswered.__table__.columns}
    assert columns == {"id", "tenant_id", "question", "created_at"}


async def test_page_closed_to_the_employee_is_dropped(hotel: uuid.UUID) -> None:
    staff = await member(hotel)
    provider = _reply("invite", "Нажмите «Пригласить».", "team_invite")

    with capture_logs() as logs:
        answer = await _ask(staff, provider, question="как пригласить коллегу?")

    assert answer.reply == "Нажмите «Пригласить»." and answer.link is None
    assert any(log["event"] == "staff_help.page_dropped" for log in logs)
    manager = await member(hotel, StaffRole.MANAGER)
    answer = await _ask(manager, _reply("invite", "Нажмите «Пригласить».", "team_invite"))
    assert answer.link is not None and answer.link.href.endswith("/team#hint=team-invite")


@pytest.mark.parametrize(
    "provider",
    [
        _model(language="en", article="memo_sign", reply="Open it", page=None),
        _model(language="ru", article="no_such_article", reply="Откройте", page=None),
        _model(language="ru", article="memo_sign", reply="  ", page=None),
        MockLlmProvider(text="Откройте «Ждут меня»."),
        MockLlmProvider(
            text="",
            stop_reason="refusal",
            tool_calls=[ToolCall(id="c", name=staff_help_reply.NAME, arguments={})],
        ),
    ],
    ids=["language", "unknown_article", "empty", "no_tool_call", "refusal"],
)
async def test_reply_outside_the_schema_is_unavailable(
    hotel: uuid.UUID, provider: MockLlmProvider
) -> None:
    staff = await member(hotel)

    with capture_logs() as logs:
        answer = await _ask(staff, provider)

    assert answer.reply == UNAVAILABLE_TEXT and answer.link is None and not answer.unanswered
    assert any(log["event"] == "staff_help.bad_reply" for log in logs)
    assert await _unanswered(hotel) == []


async def test_gateway_error_goes_to_the_caller(hotel: uuid.UUID) -> None:
    staff = await member(hotel)
    provider = MockLlmProvider(errors_before_success=[LlmProviderError("invalid key")])

    with pytest.raises(AppError) as raised:
        await _ask(staff, provider)

    assert raised.value.code == ERR_AI_PROVIDER_ERROR


async def test_request_holds_no_name_login_or_hotel_name(hotel: uuid.UUID) -> None:
    staff = await member(hotel)
    provider = _reply("memo_sign", "Откройте «Ждут меня».", None)

    await _ask(
        staff,
        provider,
        history=[HistoryTurn(question="где записки?", answer="Во вкладке «Мои».")],
        page_path="/staff/help-hotel/memos/signature?x=1",
    )

    dump = _request(provider).model_dump_json()
    for secret in (STAFF_NAME, staff.login or "", HOTEL_NAME, str(staff.user_id)):
        assert secret not in dump
    assert "<current_page>memo_signature_sample</current_page>" in dump


async def test_cache_prefix_is_the_same_for_two_employees_of_a_hotel(hotel: uuid.UUID) -> None:
    staff = await member(hotel)
    manager = await member(hotel, StaffRole.MANAGER, name="Аружан")
    first, second = _reply(None, "", None), _reply(None, "", None)

    await _ask(staff, first)
    await _ask(manager, second)

    one, two = _request(first), _request(second)
    assert one.system_cache_prefix == one.system == two.system_cache_prefix
    assert one.tools == two.tools
    assert one.messages[-1].content != two.messages[-1].content


async def test_history_is_cut_to_the_last_six_turns(hotel: uuid.UUID) -> None:
    staff = await member(hotel)
    provider = _reply("memo_sign", "Да.", None)
    history = [HistoryTurn(question=f"q{n}", answer="а" * 1500) for n in range(8)]

    await _ask(staff, provider, history=history)

    messages = _request(provider).messages
    assert len(messages) == 2 * ask_module.HISTORY_MAX_TURNS + 1
    assert "q2" in messages[0].content and "q1" not in messages[0].content
    assert len(messages[1].content) == ask_module.ANSWER_MAX_CHARS


async def test_snapshot_sees_the_signature_sample(hotel: uuid.UUID) -> None:
    """Снимок читает образец подписи через модуль записок, как «Моя подпись»."""
    staff = await member(hotel)
    with tenant_context(hotel):
        await memos_api.set_signature_sample(
            staff, memos_api.SignatureStrokes(strokes=(((10, 20), (300, 200)),))
        )
    provider = _reply("memo_sign", "Да.", None)

    await _ask(staff, provider)

    assert "signature sample set: yes" in _request(provider).messages[-1].content


async def test_retention_deletes_unanswered_older_than_the_cutoff(hotel: uuid.UUID) -> None:
    staff = await member(hotel)
    await _ask(staff, _reply(None, "", None), question="старый вопрос")
    await _ask(staff, _reply(None, "", None), question="новый вопрос")
    with tenant_context(hotel):
        async with session_scope() as session:
            await session.execute(
                update(StaffHelpUnanswered)
                .where(StaffHelpUnanswered.question == "старый вопрос")
                .values(created_at=utc_now() - timedelta(days=91))
            )

    stats = await retention_steps.enforce_tenant(hotel, utc_now() - timedelta(days=90))

    assert stats.staff_help_unanswered_deleted == 1 and stats.steps_failed == 0
    assert await _unanswered(hotel) == ["новый вопрос"]


async def test_tour_named_by_the_model_comes_with_server_built_steps(hotel: uuid.UUID) -> None:
    """Маршрут (§12): модель называет ключ, шаги и ссылки — из каталога для отеля сотрудника;
    перечень маршрутов отеля — в инструменте и в промпте, общих для всех его сотрудников."""
    staff = await member(hotel)
    provider = _model(
        language="ru", article="memo_write", reply="Нажмите «Новая записка».",
        page="memo_new", tour="memo_write",
    )  # fmt: skip

    with capture_logs() as logs:
        answer = await _ask(staff, provider, question="как написать записку?")

    assert [step.href for step in answer.tour] == [
        "/staff/help-hotel/memos",
        *["/staff/help-hotel/memos/new"] * 5,
    ]
    assert answer.tour == tours.steps_view(tours.TOURS_BY_KEY["memo_write"], "help-hotel")
    assert any(log["event"] == "staff_help.tour_offered" for log in logs)
    request = _request(provider)
    assert request.tools[0].input_schema["properties"]["tour"]["enum"] == ["memo_write", None]
    assert "- memo_write (page memo_new):" in (request.system or "")


@pytest.mark.parametrize(
    ("article", "tour", "config"),
    [
        ("memo_write", "no_such_tour", MEMOS_CONFIG),
        (None, "memo_write", MEMOS_CONFIG),
        ("login", "memo_write", MEMOS_CONFIG.model_copy(update={"memos_enabled": False})),
    ],
    ids=["unknown", "unanswered", "memos_off"],
)
async def test_tour_is_dropped_when_it_is_not_open(
    hotel: uuid.UUID, article: str | None, tour: str, config: TenantConfig
) -> None:
    staff = await member(hotel)
    provider = _model(language="ru", article=article, reply="Да.", page=None, tour=tour)

    with tenant_context(staff.tenant_id):
        answer = await ask(staff, config, question="как написать записку?", provider=provider)

    assert answer.tour == ()
    if config is not MEMOS_CONFIG:
        tool = _request(provider).tools[0].input_schema["properties"]["tour"]
        assert tool["enum"] == [None]


def test_hotel_home_is_no_catalog_page() -> None:
    """Главная отеля — не «Уведомления» (#1378): у кнопки пуша путь "", но сотрудник,
    стоящий на главной, не на её странице — `current_page` пуст, «здесь» не о пуше."""
    pages = list(catalog.CATALOG)

    assert catalog.current_page_key("/staff/demo/", "demo", pages) is None
    assert catalog.current_page_key("/staff/demo", "demo", pages) is None
    assert catalog.current_page_key("/staff/demo/memos", "demo", pages) == "memos_waiting"
