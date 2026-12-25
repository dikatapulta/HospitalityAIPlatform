"""Адаптеры порта обезличивания текста (spec 0100 §10, ADR-030 п. 6) и выбор адаптера."""

from __future__ import annotations

from hospitality.integrations.text_anonymizer.fake import FakeTextAnonymizerAdapter
from hospitality.shared.ports.text_anonymizer import TextAnonymizerPort

__all__ = ["FakeTextAnonymizerAdapter", "build_text_anonymizer"]


def build_text_anonymizer() -> TextAnonymizerPort:
    """Адаптер процесса — зовёт только composition root.

    Пока адаптер один — Fake. Настоящий обезличиватель на сервере отеля (#1530) добавит
    переменную `TEXT_ANONYMIZER_BACKEND` и выбор по ней.
    """
    return FakeTextAnonymizerAdapter()
