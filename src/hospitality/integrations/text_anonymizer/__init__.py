"""Адаптеры порта обезличивания текста (spec 0100 §10, ADR-030 п. 6) и выбор адаптера."""

from __future__ import annotations

from typing import Final

from hospitality.integrations.text_anonymizer.fake import FakeTextAnonymizerAdapter
from hospitality.shared.config import Settings
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.text_anonymizer import (
    ERR_LETTER_NOT_ANONYMIZED,
    TextAnonymizerPort,
)
from hospitality.shared.staging_features import staging_contour_refusals

__all__ = ["FakeTextAnonymizerAdapter", "build_text_anonymizer"]

logger = get_logger(module=__name__)

DEV_ENVIRONMENT: Final = "dev"


def build_text_anonymizer(settings: Settings) -> TextAnonymizerPort | None:
    """Адаптер процесса — зовёт только composition root.

    `None` — обезличивателя на контуре нет, и письма клиентов модели не уходят: режим
    `ENABLE_SALES_DRAFT_FROM_LETTER` снят или это контур с живыми письмами, а адаптер — Fake,
    который пропускает незнакомые имена. Fake — только dev (и CI) и staging по всем трём его
    признакам. Настоящий обезличиватель (#1530) добавится сюда выбором по
    `TEXT_ANONYMIZER_BACKEND`.
    """
    if not settings.enable_sales_draft_from_letter:
        return None
    if settings.sentry_environment != DEV_ENVIRONMENT and (
        refusals := staging_contour_refusals(settings)
    ):
        logger.error(
            "text_anonymizer_fake_refused",
            error_code=ERR_LETTER_NOT_ANONYMIZED,
            reasons=refusals,
        )
        return None
    return FakeTextAnonymizerAdapter()
