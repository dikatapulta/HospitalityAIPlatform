"""Маршруты «Провести по шагам» «Помощника» (spec 0094 §12, #1780).

Маршрут — фиксированный список шагов: страница отеля, элемент `data-hint="…"` на ней и подпись
шага. Модель называет только ключ маршрута (`staff_help_reply.tour`), шаги не сочиняет; ссылки
шагов собирает сервер для отеля сотрудника, как ссылку «Показать, где это». Доступ — как у
страницы каталога `page`: маршрут открыт сотруднику ровно тогда, когда открыта она.

Помощник ничего не нажимает сам (P-9): шаг с `click` идёт дальше, когда человек нажал элемент
(или закрыл окно, в котором элемент стоит), остальные — по «Далее». `optional` — элемента у
отеля может не быть (выключено ознакомление): такой шаг браузер пропускает. Ведёт шаги
`static/staff_help_tour.js`. Новый маршрут — строка здесь, элементы `data-hint` в шаблонах
и строка в `staff_portal/tests/test_staff_help_tours.py`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from hospitality.ai.staff_help import catalog
from hospitality.ai.staff_help.catalog import CatalogPage
from hospitality.platform.config import TenantConfig


@dataclass(frozen=True)
class TourStep:
    # Путь внутри отеля, без ведущей «/», как у страницы каталога.
    path: str
    hint: str
    text: str
    click: bool = False
    optional: bool = False


@dataclass(frozen=True)
class Tour:
    key: str
    # Что за маршрут — для модели.
    about: str
    # Ключ страницы каталога, чьё правило доступа у маршрута.
    page: str
    steps: tuple[TourStep, ...]


@dataclass(frozen=True)
class TourStepView:
    href: str
    hint: str
    text: str
    click: bool
    optional: bool


_LIST: Final = "memos"
_DRAFT: Final = "memos/new"
TOURS: Final[tuple[Tour, ...]] = (
    Tour(
        "memo_write",
        "Writing a new memo step by step: «Новая записка», title and text, choosing who signs "
        "it («Кто подписывает»), optionally «На ознакомление», then sending it for signature.",
        "memo_new",
        (
            TourStep(_LIST, "memo-new", "Нажмите «Новая записка».", click=True),
            TourStep(
                _DRAFT, "memo-title",
                "Напишите заголовок и текст. Готовый текст можно взять из «Шаблона». "
                "Потом нажмите «Далее».",
            ),
            TourStep(
                _DRAFT, "memo-signers", "Нажмите «Кто подписывает» — откроется список людей.",
                click=True,
            ),
            TourStep(
                _DRAFT, "memo-signers-done",
                "Отметьте, кто подписывает: найти человека можно поиском. Обязательные уже "
                "отмечены. Потом нажмите «Готово».",
                click=True,
            ),
            TourStep(
                _DRAFT, "memo-acks",
                "Если записку должны прочитать другие службы, нажмите «Добавить на "
                "ознакомление» и отметьте их. Не нужно — нажмите «Далее».",
                optional=True,
            ),
            TourStep(
                _DRAFT, "memo-send",
                "Проверьте записку и нажмите «Отправить на подпись» — кабинет попросит "
                "подтвердить, что это вы. Не готовы — «Сохранить черновик».",
                click=True,
            ),
        ),
    ),
)  # fmt: skip
TOURS_BY_KEY: Final[dict[str, Tour]] = {tour.key: tour for tour in TOURS}


def hotel_tours(config: TenantConfig) -> list[Tour]:
    """Маршруты, которые у отеля бывают хоть у кого-то: одинаковы для всех его сотрудников —
    перечень входит в префикс кэша, как страницы каталога."""
    return [t for t in TOURS if catalog.hotel_allows(catalog.PAGES[t.page], config)]


def open_tour(key: str | None, available: Sequence[CatalogPage]) -> Tour | None:
    """Маршрут по ключу модели, если его страница открыта сотруднику; иначе None."""
    tour = TOURS_BY_KEY.get(key) if key is not None else None
    if tour is None or tour.page not in {page.key for page in available}:
        return None
    return tour


def steps_view(tour: Tour, tenant_slug: str) -> tuple[TourStepView, ...]:
    """Шаги со ссылками для отеля сотрудника."""
    base = f"/staff/{tenant_slug}"
    return tuple(
        TourStepView(
            href=f"{base}/{step.path}" if step.path else base,
            hint=step.hint,
            text=step.text,
            click=step.click,
            optional=step.optional,
        )
        for step in tour.steps
    )
