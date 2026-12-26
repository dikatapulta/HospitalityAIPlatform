"""Проверка казахского перевода статей кодекса (spec 0116 §4; issue #1619).

Носитель языка сверяет распечатанный лист и подписывает его, менеджер по листу отмечает
статью: «Перевод проверен», дата и должность проверившего, без имени. Отметка держится
за текст, а не за номер: строка хранит отпечаток пары — SHA-256 названия, текста и
источника на обоих языках. Изменился любой из двух текстов — отпечаток другой, и отметки
у статьи больше нет; перенумерованная статья с тем же текстом её сохраняет.

Отметить можно только то, что носитель видел: действие несёт отпечаток со страницы, и он
обязан совпасть с нынешним текстом статьи (кодекс перезагрузили, пока страница была
открыта, — ERR-MENTOR-010). Код листа (`short_code`) напечатан у статьи и стоит рядом
с кнопкой — по нему менеджер сверяет экран с подписанной бумагой. Глава не утверждена
или пункты двух текстов не совпали — отметки нет (ERR-MENTOR-010).
"""

from __future__ import annotations

import enum
import hashlib
import json
import re
import uuid
from collections.abc import Collection
from datetime import date, datetime
from typing import Final, NoReturn

from pydantic import BaseModel, ConfigDict
from sqlalchemy import Date, ForeignKey, String, UniqueConstraint, Uuid, delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.modules.mentor.codex import Codex, CodexApproval
from hospitality.modules.mentor.codex_text import point_shape
from hospitality.modules.mentor.models import MentorCodexArticle
from hospitality.modules.mentor.schemas import CodexArticleDraft, CodexArticleRead
from hospitality.modules.mentor.service import approval_in, codex_drafts
from hospitality.shared.db import Base, UTCDateTime, session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

ERR_MENTOR_TRANSLATION_UNAVAILABLE = "ERR-MENTOR-010"
CHECKER_TITLE_MAX_CHARS: Final = 80
_NUMBER = re.compile(r"\d+")
# Номер пункта «1.» и подпункта «1)» в начале строки — устройство текста, его сверяет
# `point_shape`; числа правила — всё остальное.
_NUMBERING = re.compile(r"^\d+[.)]\s+", re.MULTILINE)


class TranslationState(enum.StrEnum):
    """Состояние перевода статьи в виде «Перевод» (spec 0116 §4)."""

    CHECKED = "checked"  # глава утверждена и отметка есть — проверенный перевод
    PENDING = "pending"  # ждёт проверки: отметить можно
    POINTS_DIFFER = "points_differ"  # пунктов не столько же — отметить нельзя
    DRAFT_CHAPTER = "draft_chapter"  # глава не утверждена — отметить нельзя
    NO_TEXT = "no_text"  # казахского блока нет


class MentorTranslationCheck(Base):
    """Отметка «Перевод проверен» — за пару текстов, а не за номер статьи."""

    __tablename__ = "mentor_translation_checks"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "pair_digest", name="uq_mentor_translation_checks_tenant_id_pair_digest"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    pair_digest: Mapped[str] = mapped_column(String(64))
    checked_on: Mapped[date] = mapped_column(Date())  # дата на подписанном листе
    checker_title: Mapped[str] = mapped_column(String(CHECKER_TITLE_MAX_CHARS))  # без имени
    marked_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class TranslationCheckRead(BaseModel):
    model_config = ConfigDict(frozen=True)

    checked_on: date
    checker_title: str


class ArticleTranslation(BaseModel):
    """Статья в виде «Перевод»: состояние, отпечаток пары и код листа."""

    model_config = ConfigDict(frozen=True)

    number: str
    chapter_number: int
    state: TranslationState
    pair_digest: str | None  # нет казахского текста — `None`
    numbers_differ: bool  # числа двух текстов разные — предупреждение, не запрет
    check: TranslationCheckRead | None

    @property
    def code(self) -> str:
        return short_code(self.pair_digest) if self.pair_digest else ""


def pair_digest(article: CodexArticleDraft) -> str | None:
    """SHA-256 названия, текста и источника на обоих языках; казахского текста нет — `None`."""
    if article.title_kk is None or article.body_kk is None or article.source_kk is None:
        return None
    pair = [article.title, article.body, article.source]
    pair += [article.title_kk, article.body_kk, article.source_kk]
    return hashlib.sha256(json.dumps(pair, ensure_ascii=False).encode()).hexdigest()


def short_code(digest: str) -> str:
    """Код листа — начало отпечатка: «3FA9-C21B». Печатается у статьи и стоит у кнопки."""
    return f"{digest[:4]}-{digest[4:8]}".upper()


def numbers_differ(article: CodexArticleDraft) -> bool:
    """Числа в русском и казахском тексте (название, текст, источник) — не одни и те же.
    Номера пунктов не в счёт: их число сверяет `point_shape`."""

    def numbers(*texts: str | None) -> list[int]:
        plain = (_NUMBERING.sub("", text or "") for text in texts)
        return sorted(int(n) for text in plain for n in _NUMBER.findall(text))

    return numbers(article.title, article.body, article.source) != numbers(
        article.title_kk, article.body_kk, article.source_kk
    )


def _state(article: CodexArticleDraft, approval: CodexApproval, checked: bool) -> TranslationState:
    if not approval.approves(article.chapter_number):
        return TranslationState.DRAFT_CHAPTER
    if article.body_kk is None:
        return TranslationState.NO_TEXT
    if checked:
        return TranslationState.CHECKED
    if point_shape(article.body) != point_shape(article.body_kk):
        return TranslationState.POINTS_DIFFER
    return TranslationState.PENDING


async def article_translations(codex: Codex) -> list[ArticleTranslation]:
    """Статьи дерева `codex` по порядку — с состоянием перевода и отметкой.

    Дерево передаёт тот, кто его показывает: отпечаток считается по тому самому тексту,
    который видит менеджер, а не по строке индекса, прочитанной отдельно.
    """
    rows = codex_drafts(codex)
    approval = codex.approval
    digests = {row.number: pair_digest(row) for row in rows}
    async with session_scope() as session:
        checks = await _checks(session, [d for d in digests.values() if d])
    result: list[ArticleTranslation] = []
    for row in rows:
        digest = digests[row.number]
        check = checks.get(digest) if digest else None
        result.append(
            ArticleTranslation(
                number=row.number,
                chapter_number=row.chapter_number,
                state=_state(row, approval, check is not None),
                pair_digest=digest,
                numbers_differ=digest is not None and numbers_differ(row),
                check=check,
            )
        )
    return result


async def mark_translation_checked(
    article_number: str,
    *,
    digest: str,
    checked_on: date,
    checker_title: str,
    marked_by_user_id: uuid.UUID,
) -> TranslationCheckRead:
    """«Перевод проверен» по подписанному листу. Повтор — прежняя отметка, без записи.

    Отказ ERR-MENTOR-010 (409): статьи нет или её пара не та, что на открытой странице
    (`digest`), глава не утверждена, пункты двух текстов не совпали.
    """
    async with session_scope() as session:
        row = await session.scalar(
            select(MentorCodexArticle).where(MentorCodexArticle.number == article_number)
        )
        article = None if row is None else CodexArticleRead.model_validate(row)
        approval = await approval_in(session)
        if article is None or pair_digest(article) != digest:
            _refuse(article_number, "changed")
        state = _state(article, approval, checked=False)
        if state is not TranslationState.PENDING:
            _refuse(article_number, state.value)
        await session.execute(
            insert(MentorTranslationCheck)
            .values(
                id=uuid.uuid4(),
                pair_digest=digest,
                checked_on=checked_on,
                checker_title=checker_title,
                marked_by_user_id=marked_by_user_id,
                created_at=utc_now(),
            )
            .on_conflict_do_nothing(constraint="uq_mentor_translation_checks_tenant_id_pair_digest")
        )
        stored = (await _checks(session, [digest]))[digest]
    logger.info("mentor_translation_checked", article_number=article_number)
    return stored


async def unmark_translation(digest: str) -> bool:
    """«Снять отметку» — сразу; `False` — отметки и не было."""
    async with session_scope() as session:
        found = await session.scalar(
            select(MentorTranslationCheck.id).where(MentorTranslationCheck.pair_digest == digest)
        )
        await session.execute(
            delete(MentorTranslationCheck).where(MentorTranslationCheck.pair_digest == digest)
        )
    logger.info("mentor_translation_unchecked", removed=found is not None)
    return found is not None


async def _checks(
    session: AsyncSession, digests: Collection[str]
) -> dict[str, TranslationCheckRead]:
    if not digests:
        return {}
    rows = await session.execute(
        select(
            MentorTranslationCheck.pair_digest,
            MentorTranslationCheck.checked_on,
            MentorTranslationCheck.checker_title,
        ).where(MentorTranslationCheck.pair_digest.in_(digests))
    )
    return {
        digest: TranslationCheckRead(checked_on=checked_on, checker_title=title)
        for digest, checked_on, title in rows
    }


def _refuse(article_number: str, reason: str) -> NoReturn:
    logger.warning(
        "mentor_translation_check_refused",
        error_code=ERR_MENTOR_TRANSLATION_UNAVAILABLE,
        article_number=article_number,
        reason=reason,
    )
    raise AppError(
        code=ERR_MENTOR_TRANSLATION_UNAVAILABLE,
        message=f"Статью {article_number} сейчас не отметить: {reason}",
        status_code=409,
    )
