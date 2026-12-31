"""Справка и инструмент «Помощника» без БД и модели (spec 0094 §11 «Справка»)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest

from hospitality.ai.staff_help import ask, catalog, guide
from hospitality.ai.staff_help.guide import GuideSection, parse_article
from hospitality.ai.staff_help.tests.conftest import MEMOS_CONFIG
from hospitality.ai.tools import staff_help_reply
from hospitality.ai.tools.base import ConfirmationClass
from hospitality.platform.complaints_config import ComplaintsConfig
from hospitality.platform.config import TenantConfig
from hospitality.platform.memo_routes_config import MemoRoute, MemoRouteKind, MemoRouteStep
from hospitality.shared.ports.web_push import set_web_push, web_push_or_none


@pytest.fixture
def push_on() -> Iterator[None]:
    """Пуш настроен на деплойменте: адаптер — любой объект порта, тут он не шлёт."""
    previous = web_push_or_none()
    set_web_push(object())  # type: ignore[arg-type]
    yield
    set_web_push(previous)


def test_article_keys_are_unique_and_pages_are_in_the_catalog() -> None:
    articles = guide.load_guide()
    assert len({article.key for article in articles}) == len(articles)
    for article in articles:
        assert set(article.pages) <= catalog.PAGES.keys(), article.key


def test_catalog_keys_and_hints_are_unique() -> None:
    assert len(catalog.PAGES) == len(catalog.CATALOG)
    hints = {(page.path, page.hint) for page in catalog.CATALOG}
    assert len(hints) == len(catalog.CATALOG)


def test_article_of_a_switched_off_section_is_not_shown() -> None:
    previous = web_push_or_none()
    set_web_push(None)
    try:
        off = {
            a.key
            for a in guide.articles_for(MEMOS_CONFIG.model_copy(update={"memos_enabled": False}))
        }
    finally:
        set_web_push(previous)
    sections = {a.key: a.section for a in guide.load_guide()}
    assert off == {key for key, section in sections.items() if section is GuideSection.ALWAYS}
    assert {key for key, s in sections.items() if s is GuideSection.MEMOS} >= {"memo_sign"}


@pytest.mark.parametrize(
    ("flag", "article"),
    [
        ("memo_routes_enabled", "memo_execution"),
        ("memo_payout_routes_enabled", "memo_payouts"),
        ("memo_revisions_enabled", "memo_revisions"),
    ],
)
def test_memo_route_articles_need_their_own_flags(flag: str, article: str) -> None:
    """Порядок денежной записки или выплат у отеля выключен — справка о нём молчит."""

    def keys(*, on: bool) -> set[str]:
        config = MEMOS_CONFIG.model_copy(update={flag: on})
        return {found.key for found in guide.articles_for(config)}

    assert keys(on=True) - keys(on=False) == {article}


def test_banquet_article_needs_the_banquet_routes() -> None:
    """Флаг у банкетов общий с выплатами: отелю, который банкетов не завёл, о них не говорят."""
    step = MemoRouteStep(title="Шаг", people_ids=(uuid.uuid4(),))
    route = MemoRoute(
        key="r1", kind=MemoRouteKind.BANQUET_SUPPLY, title="Банкет", body="Прошу…", steps=(step,)
    )

    def keys(**fields: object) -> set[str]:
        config = MEMOS_CONFIG.model_copy(update=fields)
        return {found.key for found in guide.articles_for(config)}

    payouts = keys(memo_payout_routes_enabled=True)
    both = keys(memo_payout_routes_enabled=True, memo_routes=(route,))
    assert both - payouts == {"memo_banquets"}
    assert "memo_banquets" not in keys(memo_routes=(route,))


def test_training_articles_and_pages_need_the_training() -> None:
    """Welcome-тренинг у отеля выключен — ни статей, ни страниц о нём модель не видит."""
    on = MEMOS_CONFIG.model_copy(update={"mentor_welcome_enabled": True})

    def seen(config: TenantConfig) -> tuple[set[str], set[str]]:
        articles = {article.key for article in guide.articles_for(config)}
        return articles, {p.key for p in catalog.CATALOG if catalog.hotel_allows(p, config)}

    articles, pages = (more - less for more, less in zip(seen(on), seen(MEMOS_CONFIG), strict=True))
    assert articles == {"welcome", "welcome_week", "welcome_manage"}
    assert pages == {key for key in catalog.PAGES if key.startswith("welcome")}


def test_complaint_articles_and_pages_need_complaints() -> None:
    """Жалобы выключены — записать нельзя, и справка о них молчит; открытые дела ведут дальше."""
    block = ComplaintsConfig(enabled=True, service_key="guest-relations")
    on = MEMOS_CONFIG.model_copy(update={"complaints": block})
    off = MEMOS_CONFIG.model_copy(
        update={"complaints": block.model_copy(update={"enabled": False})}
    )

    def seen(config: TenantConfig) -> tuple[set[str], set[str]]:
        articles = {article.key for article in guide.articles_for(config)}
        return articles, {p.key for p in catalog.CATALOG if catalog.hotel_allows(p, config)}

    before = seen(MEMOS_CONFIG)
    assert [more - less for more, less in zip(seen(on), before, strict=True)] == [
        {"complaint_record", "complaints"},
        {"complaint_new", "complaints"},
    ]
    assert [more - less for more, less in zip(seen(off), before, strict=True)] == [
        set(),
        {"complaints"},
    ]


@pytest.mark.usefixtures("push_on")
def test_prompt_holds_the_hotel_guide_and_pages_only() -> None:
    system = ask.build_system(MEMOS_CONFIG)
    assert "{guide}" not in system and "{pages}" not in system
    assert '<article key="memo_sign"' in system and "- push:" in system
    off = ask.build_system(MEMOS_CONFIG.model_copy(update={"memos_enabled": False}))
    assert '<article key="memo_sign"' not in off and "- memos_waiting:" not in off
    assert '<article key="push"' in off


@pytest.mark.parametrize(
    "text",
    [
        "no header",
        "---\nkey: a\ntitle: A\n---\n",
        "---\nkey: a\nsection: always\n---\nТекст",
        "---\nkey a\ntitle: A\nsection: always\n---\nТекст",
    ],
)
def test_broken_article_is_named(text: str) -> None:
    with pytest.raises(ValueError, match="x.md"):
        parse_article(text, source="x.md")


def test_tool_is_auto_and_lists_the_hotel_keys() -> None:
    assert staff_help_reply.CONFIRMATION_CLASS is ConfirmationClass.AUTO
    spec = staff_help_reply.build_spec(["memo_sign"], ["push"], ["memo_write"])
    properties = spec.input_schema["properties"]
    assert list(properties) == ["language", "article", "reply", "page", "tour"]
    assert properties["article"]["enum"] == ["memo_sign", None]
    assert properties["page"]["enum"] == ["push", None]
    assert properties["tour"]["enum"] == ["memo_write", None]
    assert spec.input_schema["required"] == list(properties)


@pytest.mark.parametrize(
    ("arguments", "valid"),
    [
        ({"language": "kk", "article": "push", "reply": " Ашыңыз ", "page": "push"}, True),
        ({"language": "ru", "article": None, "reply": "", "page": None}, True),
        ({"language": "en", "article": "push", "reply": "Open", "page": None}, False),
        ({"language": "ru", "article": "push", "reply": "х" * 601, "page": None}, False),
        ({"language": "ru", "reply": "Да"}, False),
    ],
)
def test_tool_arguments_are_checked(arguments: dict[str, object], valid: bool) -> None:
    parsed = staff_help_reply.parse(arguments)
    assert (parsed is not None) is valid
    if parsed is not None and parsed.reply:
        assert parsed.reply == parsed.reply.strip()
