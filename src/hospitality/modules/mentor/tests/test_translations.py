"""Казахский текст статьи и проверка перевода (spec 0116 §3–4, §10 PR 1; issue #1619).

Разбор блока «##### Қазақша.», хранение в индексе, состояние перевода, отметка за пару
текстов: правка любого из двух снимает отметку только у своей статьи, перенумерация — нет;
отметка не встаёт на устаревшую страницу, неутверждённую главу и несовпавшие пункты; RLS.
"""

from __future__ import annotations

import uuid
from datetime import date

import pytest

from hospitality.modules.mentor.api import (
    ERR_MENTOR_TRANSLATION_UNAVAILABLE,
    ArticleTranslation,
    TranslationState,
    article_translations,
    get_articles,
    load_codex_document,
    mark_translation_checked,
    replace_codex,
    short_code,
    unmark_translation,
)
from hospitality.modules.mentor.codex import CodexMarkupError, parse_codex
from hospitality.modules.mentor.tests.conftest import BODY, codex_files, make_user
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

HEAD = "Название: Кодекс\n"
# Глава 1 утверждена: статьи 1 и 2 ждут проверки, у статьи 3 пунктов в переводе меньше,
# у статьи 4 перевода нет. Глава 2 — проект. Пример статьи 1 — из spec 0116 §3.
KK = """# Общая часть
## Раздел 1. Служба
### Глава 1. Ресторан
Утверждена: 01.12.2026, руководитель отдела тренингов
#### Статья 1. Встреча гостя
1. Гость подошёл, а вы говорите по телефону — посмотрите на него и кивните.
Источник: Стандарт ресторана, п. 2.1, ред. 01.03.2026.
##### Қазақша. Қонақты қарсы алу
1. Қонақ келгенде телефонмен сөйлесіп тұрсаңыз, оған қарап, басыңызды изеңіз.
Дереккөз: мейрамхана стандарты, 2.1-т., 01.03.2026 ред.
#### Статья 2. Счёт
1. Принесите счёт за 5 минут.
1) в папке;
Источник: Стандарт ресторана, п. 5.
##### Қазақша. Шот
1. Шотты 5 минутта әкеліңіз.
1) папкада;
Дереккөз: мейрамхана стандарты, 5-т.
#### Статья 3. Аллергия
1. Назовите состав блюда.
2. Уточните у повара.
Источник: Стандарт ресторана, п. 4.2.
##### Қазақша. Аллергия
1. Тағамның құрамын айтыңыз.
Дереккөз: мейрамхана стандарты, 4.2-т.
#### Статья 4. Скатерть
1. Скатерть меняют после каждого гостя.
Источник: Стандарт ресторана, п. 6.
### Глава 2. Портье
#### Статья 5. Багаж
1. Донесите багаж.
Источник: стандарт портье.
##### Қазақша. Жүк
1. Жүкті жеткізіңіз.
Дереккөз: портье стандарты.
"""
DAY = date(2026, 12, 24)
INSERTED = KK.replace(
    "#### Статья 1. Встреча гостя",
    "#### Статья 1. Новая\n1. Новое правило.\nИсточник: проба.\n#### Статья 2. Встреча гостя",
).replace("#### Статья 2. Счёт", "#### Статья 3. Счёт", 1)
INSERTED = (
    INSERTED.replace("#### Статья 3. Аллергия", "#### Статья 4. Аллергия")
    .replace("#### Статья 4. Скатерть", "#### Статья 5. Скатерть")
    .replace("#### Статья 5. Багаж", "#### Статья 6. Багаж")
)


def _broken(old: str, new: str) -> CodexMarkupError:
    with pytest.raises(CodexMarkupError) as raised:
        parse_codex([("10.md", KK.replace(old, new, 1)), ("00.md", HEAD)])
    return raised.value


def test_kazakh_block_is_parsed_after_source() -> None:
    first, second, *_ = parse_codex([("10.md", KK), ("00.md", HEAD)]).articles
    assert first.kk is not None and first.kk.title == "Қонақты қарсы алу"
    assert first.kk.body.startswith("1. Қонақ келгенде")
    assert first.kk.source == "мейрамхана стандарты, 2.1-т., 01.03.2026 ред."
    assert first.body.startswith("1. Гость подошёл")  # русский текст блок не тронул
    assert second.kk is not None and second.kk.points[0].subpoints == [("1", "папкада;")]


def test_codex_without_blocks_is_read_as_before() -> None:
    articles = parse_codex([("10.md", BODY), ("00.md", HEAD)]).articles
    assert [a.kk for a in articles] == [None] * 4
    # До «Источник:» такая строка — абзац статьи, как в кодексах, загруженных раньше.
    early = KK.replace(
        "1. Принесите счёт за 5 минут.\n", "##### Қазақша. Абзац\n1. Принесите счёт за 5 минут.\n"
    )
    article = parse_codex([("10.md", early), ("00.md", HEAD)]).articles[1]
    assert article.points[0].text == "##### Қазақша. Абзац" and article.kk is not None


@pytest.mark.parametrize(
    ("old", "new", "line", "problem"),
    [
        (
            "Дереккөз: мейрамхана стандарты, 5-т.\n",
            "Дереккөз: мейрамхана стандарты, 5-т.\n##### Қазақша. Ещё\n",
            19,
            "второй блок",
        ),
        ("Дереккөз: мейрамхана стандарты, 5-т.\n", "", 15, "без строки «Дереккөз"),
        (
            "Дереккөз: мейрамхана стандарты, 5-т.\n",
            "Дереккөз: мейрамхана стандарты, 5-т.\nХвост.\n",
            19,
            "последняя строка казахского блока",
        ),
        ("Дереккөз: мейрамхана стандарты, 5-т.", "Источник: стандарт.", 18, "«Дереккөз: …»"),
        ("1) папкада;", "2) папкада;", 17, "подпункт 2) вместо 1)"),
        (
            "1. Тағамның құрамын айтыңыз.\nДереккөз: мейрамхана стандарты, 4.2-т.\n",
            "",
            23,
            "без текста",
        ),
    ],
)
def test_kazakh_block_errors_name_file_and_line(
    old: str, new: str, line: int, problem: str
) -> None:
    error = _broken(old, new)
    assert (error.file_name, error.line) == ("10.md", line), str(error)
    assert problem in str(error)


async def _upload(body: str = KK) -> None:
    await replace_codex(
        codex_files(body, HEAD), embeddings=None, embedding_model=None, uploaded_by_user_id=None
    )


async def _rows() -> dict[str, ArticleTranslation]:
    codex = await load_codex_document()
    assert codex is not None
    return {row.number: row for row in await article_translations(codex)}


async def _mark(number: str, digest: str | None, user: uuid.UUID) -> None:
    assert digest is not None
    await mark_translation_checked(
        number, digest=digest, checked_on=DAY, checker_title="повар", marked_by_user_id=user
    )


async def test_states_and_index_columns(two_tenants: tuple[uuid.UUID, uuid.UUID]) -> None:
    tenant_a, _ = two_tenants
    with tenant_context(tenant_a):
        await _upload()
        stored = (await get_articles(["1", "4"]))["1"]
        assert stored.title_kk == "Қонақты қарсы алу" and stored.source_kk is not None
        assert (await get_articles(["4"]))["4"].body_kk is None
        rows = await _rows()
    assert {n: r.state for n, r in rows.items()} == {
        "1": TranslationState.PENDING,
        "2": TranslationState.PENDING,
        "3": TranslationState.POINTS_DIFFER,
        "4": TranslationState.NO_TEXT,
        "5": TranslationState.DRAFT_CHAPTER,
    }
    first = rows["1"]
    assert first.pair_digest is not None and first.code == short_code(first.pair_digest)
    assert len(first.code) == 9 and first.code[4] == "-"
    assert rows["4"].pair_digest is None and rows["4"].code == ""
    assert not any(row.numbers_differ or row.paragraphs_differ for row in rows.values())


async def test_mark_holds_to_text_not_number(two_tenants: tuple[uuid.UUID, uuid.UUID]) -> None:
    tenant_a, tenant_b = two_tenants
    manager = await make_user("Менеджер")
    with tenant_context(tenant_a):
        await _upload()
        rows = await _rows()
        await _mark("1", rows["1"].pair_digest, manager)
        await _mark("2", rows["2"].pair_digest, manager)
        await _mark("2", rows["2"].pair_digest, manager)  # повтор — без второй строки
        checked = await _rows()
        assert checked["1"].state is TranslationState.CHECKED
        assert checked["1"].check is not None and checked["1"].check.checker_title == "повар"

        await _upload(INSERTED)  # перенумерация: тексты те же — отметки остались
        moved = await _rows()
        assert moved["2"].state is moved["3"].state is TranslationState.CHECKED
        assert moved["1"].state is TranslationState.NO_TEXT

        await _upload(KK.replace("басыңызды изеңіз", "басыңызды изеп, күліңіз"))
        edited = await _rows()  # правка казахского текста статьи 1 — отметка только у неё
        assert edited["1"].state is TranslationState.PENDING
        assert edited["2"].state is TranslationState.CHECKED
        await _upload(KK.replace("Принесите счёт", "Подайте счёт"))  # русская правка
        assert (await _rows())["2"].state is TranslationState.PENDING

    with tenant_context(tenant_b):  # чужой отель отметки не видит
        await _upload()
        assert (await _rows())["1"].state is TranslationState.PENDING


async def test_mark_refuses_stale_page_draft_and_points(
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    tenant_a, _ = two_tenants
    manager = await make_user("Менеджер")
    with tenant_context(tenant_a):
        await _upload()
        rows = await _rows()
        stale = rows["1"].pair_digest
        await _upload(KK.replace("оған қарап", "оған қарап тұрып"))  # кодекс сменился
        for number, digest in (
            ("1", stale),
            ("1", rows["2"].pair_digest),  # отпечаток чужой статьи
            ("3", rows["3"].pair_digest),
            ("5", rows["5"].pair_digest),
            ("99", stale),
        ):
            with pytest.raises(AppError) as refused:
                await _mark(number, digest, manager)
            assert refused.value.code == ERR_MENTOR_TRANSLATION_UNAVAILABLE
            assert refused.value.status_code == 409
        assert all(row.check is None for row in (await _rows()).values())


async def test_unmark_and_numbers_warning(two_tenants: tuple[uuid.UUID, uuid.UUID]) -> None:
    tenant_a, _ = two_tenants
    manager = await make_user("Менеджер")
    with tenant_context(tenant_a):
        await _upload(KK.replace("Шотты 5 минутта", "Шотты 15 минутта"))
        rows = await _rows()
        assert rows["2"].numbers_differ and rows["2"].state is TranslationState.PENDING
        await _mark("2", rows["2"].pair_digest, manager)  # предупреждение — не запрет
        digest = rows["2"].pair_digest
        assert digest is not None
        assert await unmark_translation(digest) is True
        assert await unmark_translation(digest) is False
        assert (await _rows())["2"].state is TranslationState.PENDING


async def test_lost_paragraph_is_a_warning_too(two_tenants: tuple[uuid.UUID, uuid.UUID]) -> None:
    """Абзац без номера `point_shape` не считает: потерянный в переводе виден предупреждением."""
    tenant_a, _ = two_tenants
    with tenant_context(tenant_a):
        await _upload(KK.replace("1) в папке;\n", "1) в папке;\nСдачу принесите сразу.\n"))
        rows = await _rows()
    assert {number for number, row in rows.items() if row.paragraphs_differ} == {"2"}
    assert rows["2"].state is TranslationState.PENDING and not rows["2"].numbers_differ
