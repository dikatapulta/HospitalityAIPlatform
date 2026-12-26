"""Вид «Перевод» вкладки «Кодекс» — проверка казахского текста статей (spec 0116 §4; #1619).

Только менеджеру и только при флаге отеля `TenantConfig.mentor_kazakh_enabled`: русский и
казахский текст статей рядом, лист для носителя языка (печать страницы), отметка «Перевод
проверен» по подписанному листу и «Снять отметку» (`mentor_translation_api.py`,
`static/mentor_translation.js`). У каждой статьи — код листа: он печатается на бумаге и стоит
рядом с кнопкой, по нему менеджер сверяет экран с подписанным. Черновик перевода сотрудник не
видит: учится он только по проверенному (`mentor_language.py`).

Тексты — мой вариант, показан основателю файлом через диспетчера 25.12
(docs/founder-review/2026-12-25-pr1862-mentor-kazakh-texts.md).
"""

from __future__ import annotations

from typing import Any, Final

from fastapi import HTTPException

from hospitality.modules.mentor import api as mentor_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import utc_now

TranslationState = mentor_api.TranslationState

TITLE: Final = "Перевод кодекса на казахский"
LINK: Final = "Перевод на казахский"
INTRO: Final = (
    "Русский и казахский текст статей рядом. Распечатайте лист и отдайте носителю языка: он "
    "сверит смысл, числа, отрицания и «обязан / можно» и подпишет. Потом отметьте по листу "
    "каждую проверенную статью. Сотрудники учатся по казахскому тексту только проверенных "
    "статей утверждённых глав."
)
SUMMARY: Final = (
    "Казахский текст: проверено {checked} из {total} статей, ждут проверки {pending}, "
    "без перевода {missing}"
)
# Фильтр списка: ключ `?show=` → подпись и состояния статей.
SHOW: Final = {
    "pending": ("Ждут проверки", {TranslationState.PENDING, TranslationState.POINTS_DIFFER}),
    "checked": ("Проверены", {TranslationState.CHECKED}),
    "missing": ("Без перевода", {TranslationState.NO_TEXT}),
    "all": ("Все", set(TranslationState)),
}
TEXTS: Final = {
    "code": "Код листа: {code}",
    "code_hint": "Сверьте код с листом — он должен совпасть",
    "date": "Дата на листе",
    "checker": "Должность проверившего — без имени",
    "mark": "Перевод проверен",
    "checked": "Перевод проверен {date}, {title}",
    "unmark": "Снять отметку",
    "draft_chapter": "Глава ещё не утверждена — сначала строка «Утверждена:» у главы",
    "points_differ": (
        "Пунктов в казахском тексте не столько же, сколько в русском, — исправьте перевод"
    ),
    "numbers_differ": "Числа в русском и казахском тексте разные — проверьте их по листу",
    "paragraphs_differ": (
        "Абзацев в казахском тексте не столько же, сколько в русском, — проверьте, не потерян ли "
        "абзац"
    ),
    "no_text": "Казахского текста нет",
    "empty": "В этом списке статей нет.",
    "print": "Печать листа",
    "signature": (
        "Перевод сверил(а): должность ____________  дата ____________  подпись ____________"
    ),
    # Ответы действия (`static/mentor_translation.js`): 409 — ERR-MENTOR-010.
    "changed": (
        "Кодекс обновился, пока страница была открыта. Обновите страницу и сверьте код статьи "
        "с листом."
    ),
    "fill": "Укажите дату на листе и должность проверившего.",
    "future": "Дата на листе не может быть позже сегодняшней.",
    "failed": "Не получилось — попробуйте ещё раз.",
}


def kazakh_on(config: TenantConfig | None) -> bool:
    """Казахский язык занятий включён у отеля (spec 0116 §2); без «Наставника» — нет."""
    return config is not None and config.mentor_enabled and config.mentor_kazakh_enabled


def summary(rows: list[mentor_api.ArticleTranslation]) -> str:
    """Строка менеджеру — по статьям утверждённых глав (spec 0116 §8)."""
    counted = [row for row in rows if row.state is not TranslationState.DRAFT_CHAPTER]
    states = [row.state for row in counted]
    return SUMMARY.format(
        checked=states.count(TranslationState.CHECKED),
        total=len(counted),
        pending=sum(state in SHOW["pending"][1] for state in states),
        missing=states.count(TranslationState.NO_TEXT),
    )


async def codex_link(
    staff: StaffContext, config: TenantConfig, codex: mentor_api.Codex | None
) -> dict[str, str] | None:
    """Кнопка «Перевод на казахский» и строка сводки на «Кодексе» — менеджеру при флаге."""
    if not kazakh_on(config) or codex is None or staff.role_key is not StaffRole.MANAGER:
        return None
    rows = await mentor_api.article_translations(codex)
    return {
        "href": f"/staff/{staff.tenant_slug}/mentor/codex/translation",
        "label": LINK,
        "summary": summary(rows),
    }


async def translation_context(
    staff: StaffContext, config: TenantConfig, codex: mentor_api.Codex | None, show: str
) -> dict[str, Any]:
    """Контекст вида «Перевод»: флаг выключен или фильтра нет — 404."""
    if not kazakh_on(config) or show not in SHOW:
        raise HTTPException(status_code=404)
    path = f"/staff/{staff.tenant_slug}/mentor/codex/translation"
    context: dict[str, Any] = {
        "translation_title": TITLE,
        "translation_intro": INTRO,
        "translation_texts": TEXTS,
        "translation_state": {
            "endpoint": f"/staff/{staff.tenant_slug}/api/mentor/translation",
            "texts": {key: TEXTS[key] for key in ("changed", "fill", "future", "failed")},
        },
        "filters": [
            {"key": key, "title": title, "href": f"{path}?show={key}", "on": key == show}
            for key, (title, _) in SHOW.items()
        ],
        "today": f"{utc_now().astimezone(config.tzinfo).date():%Y-%m-%d}",
        "chapters": [],
        "summary": "",
    }
    if codex is None:
        return context
    rows = await mentor_api.article_translations(codex)
    by_number = {row.number: row for row in rows}
    states = SHOW[show][1]
    chapters: list[dict[str, Any]] = []
    for _, chapter, article in codex.walk():
        row = by_number[article.number]
        if row.state not in states:
            continue
        if not chapters or chapters[-1]["number"] != chapter.number:
            chapters.append({"number": chapter.number, "title": chapter.title, "articles": []})
        chapters[-1]["articles"].append(_article(article, row))
    context.update(chapters=chapters, summary=summary(rows))
    return context


def _article(
    article: mentor_api.CodexArticle, row: mentor_api.ArticleTranslation
) -> dict[str, Any]:
    check = row.check
    return {
        "number": article.number,
        "anchor": f"tr-{article.number}",
        "article": article,
        "kk": article.kk,
        "state": row.state.value,
        "digest": row.pair_digest or "",
        "code": TEXTS["code"].format(code=row.code) if row.pair_digest else "",
        "numbers_differ": row.numbers_differ,
        "paragraphs_differ": row.paragraphs_differ,
        "checked": (
            TEXTS["checked"].format(date=f"{check.checked_on:%d.%m.%Y}", title=check.checker_title)
            if check is not None and row.state is TranslationState.CHECKED
            else ""
        ),
    }
