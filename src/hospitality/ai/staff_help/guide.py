"""Справка «Помощника» — статьи `guide/*.md` (spec 0094 §2).

Статья — файл с шапкой из строк `ключ: значение` между `---` и текстом после неё:

    ---
    key: memo_sign
    title: Как подписать записку
    section: memos
    pages: memos_waiting, memo_signature_sample
    ---
    Текст статьи…

`section` — когда статья видна модели: `memos` — у отеля включены служебные записки
(`TenantConfig.memos_enabled`), `memo_routes` — ещё и порядок денежной записки
(`memo_routes_enabled`, spec 0117), `memo_payouts` — записки о выплатах
(`memo_payout_routes_enabled`), `memo_banquets` — записки банкета (тот же флаг и заданные порядки
банкета), `memo_revisions` — доработка любой записки (`memo_revisions_enabled`, spec 0095 §5.2),
`welcome` — Welcome-тренинг (`mentor_welcome_enabled`, spec 0118), `complaints` —
жалобы гостей (`complaints.enabled`, spec 0119), `push` — на деплойменте настроен пуш (иначе
пункта «Уведомления» нет), `always` — всегда. Справку о выключенном разделе модель не видит.
`pages` — ключи каталога, которые статья предлагает показать; каждый обязан быть в
каталоге (тест). Справка версионируется с кодом: новая статья — новый файл.
"""

from __future__ import annotations

import enum
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Final

from hospitality.platform.config import TenantConfig
from hospitality.platform.memo_routes_config import BANQUET_KINDS
from hospitality.shared.ports.web_push import web_push_or_none

GUIDE_DIR: Final = Path(__file__).parent / "guide"
_FENCE: Final = "---"


class GuideSection(enum.StrEnum):
    """Когда статья видна модели."""

    ALWAYS = "always"
    MEMOS = "memos"
    MEMO_ROUTES = "memo_routes"
    MEMO_PAYOUTS = "memo_payouts"
    MEMO_BANQUETS = "memo_banquets"
    MEMO_REVISIONS = "memo_revisions"
    PUSH = "push"
    WELCOME = "welcome"
    COMPLAINTS = "complaints"


@dataclass(frozen=True)
class GuideArticle:
    key: str
    title: str
    section: GuideSection
    pages: tuple[str, ...]
    body: str


def parse_article(text: str, *, source: str) -> GuideArticle:
    """Файл статьи → статья; кривая шапка — `ValueError` с именем файла."""
    lines = text.strip().splitlines()
    if not lines or lines[0].strip() != _FENCE or _FENCE not in (s.strip() for s in lines[1:]):
        raise ValueError(f"{source}: no header between '---' lines")
    end = next(i for i, line in enumerate(lines[1:], start=1) if line.strip() == _FENCE)
    fields: dict[str, str] = {}
    for line in lines[1:end]:
        name, sep, value = line.partition(":")
        if not sep:
            raise ValueError(f"{source}: header line without ':': {line!r}")
        fields[name.strip()] = value.strip()
    body = "\n".join(lines[end + 1 :]).strip()
    missing = {"key", "title", "section"} - fields.keys()
    if missing or not body:
        raise ValueError(f"{source}: missing {sorted(missing) or 'body'}")
    pages = tuple(page.strip() for page in fields.get("pages", "").split(",") if page.strip())
    return GuideArticle(
        key=fields["key"],
        title=fields["title"],
        section=GuideSection(fields["section"]),
        pages=pages,
        body=body,
    )


@cache
def load_guide() -> tuple[GuideArticle, ...]:
    """Вся справка по порядку имён файлов; повтор ключа — `ValueError`."""
    articles = tuple(
        parse_article(path.read_text(encoding="utf-8"), source=path.name)
        for path in sorted(GUIDE_DIR.glob("*.md"))
    )
    keys = [article.key for article in articles]
    if len(keys) != len(set(keys)):
        raise ValueError(f"guide: duplicate article keys in {keys}")
    return articles


def section_on(section: GuideSection, config: TenantConfig) -> bool:
    """Видна ли статья раздела модели у этого отеля."""
    match section:
        case GuideSection.ALWAYS:
            return True
        case GuideSection.MEMOS:
            return config.memos_enabled
        case GuideSection.MEMO_ROUTES:
            return config.memos_enabled and config.memo_routes_enabled
        case GuideSection.MEMO_PAYOUTS:
            return config.memos_enabled and config.memo_payout_routes_enabled
        case GuideSection.MEMO_BANQUETS:
            return (
                config.memos_enabled
                and config.memo_payout_routes_enabled
                and any(route.kind in BANQUET_KINDS for route in config.memo_routes)
            )
        case GuideSection.MEMO_REVISIONS:
            return config.memos_enabled and config.memo_revisions_enabled
        case GuideSection.PUSH:
            return web_push_or_none() is not None
        case GuideSection.WELCOME:
            return config.mentor_welcome_enabled
        case GuideSection.COMPLAINTS:
            return config.complaints.enabled


def articles_for(config: TenantConfig) -> list[GuideArticle]:
    """Статьи, которые модель видит у этого отеля."""
    return [article for article in load_guide() if section_on(article.section, config)]


def render_guide(articles: Sequence[GuideArticle]) -> str:
    """Справка в промпте: ключ статьи, её страницы каталога, заголовок, текст."""
    blocks = []
    for article in articles:
        pages = ", ".join(article.pages) or "—"
        blocks.append(
            f'<article key="{article.key}" pages="{pages}">\n'
            f"# {article.title}\n\n{article.body}\n</article>"
        )
    return "\n\n".join(blocks)
