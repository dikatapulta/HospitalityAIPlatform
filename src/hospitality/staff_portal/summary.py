"""Данные страницы «Сводка дня» (spec 0035 §6–§7, PR D серии — issue #300).

Складывает числа, каждое из которых посчитал владелец своих данных (§6, P-5):
заявки — `modules/requests.day_summary`, эскалации — `channels/common`.
Отдельного «модуля отчётов» здесь нет и не заводится: страница только
раскладывает готовые числа по плиткам.

Расхода на модель на этой странице нет намеренно (§7/§8): себестоимость
платформы — не число отеля, оно уходит копией сводки в платформенный
алерт-чат (PR E серии, #301).

Старший службы видит числа своих служб (spec 0045 §3): срез — в SQL у
владельца чисел (`day_summary(category_ids=…)`), граница — `scope`, та же,
что у очереди. Эскалаций у него нет: их число — про весь отель, по службам
его не разрезать, и считается оно только для менеджера.

Плитка «Оценки гостей» (spec 0076 §6) — числа модуля `feedback` за то же окно
суток и с тем же срезом служб; оценки у отеля выключены — плитки нет.

Плитка «Жалобы» (spec 0119 §7) — дела, а не карточки: жалоба, ставшая серьёзной, получает
вторую карточку, и «Создано» считает обе. Видят её те, кто читает дела.

Один день на экран, переключатель «Сегодня / Вчера» — оба дня локальные,
по часовому поясу отеля. Окно суток для эскалаций берётся не из своего
расчёта, а из ответа `day_summary`: у обоих чисел обязано быть ровно одно окно.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, timedelta
from typing import Any, Final

from hospitality.channels.common.events import count_escalations
from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform.cabinet_sections import CabinetSection, is_open
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import utc_now
from hospitality.shared.humanize import duration_label_ru, month_day_ru
from hospitality.staff_portal import complaint_rights, queue, scope

SUMMARY_DAY_TODAY: Final = "today"
SUMMARY_DAY_YESTERDAY: Final = "yesterday"

# Подпись каждого источника на плитке «Создано» (§9) в порядке показа: `api`
# последним, как до spec 0039. Словарь обязан покрывать весь enum — источник
# без подписи `_created_note` не пропускает, а роняет страницу (issue #327).
_ORIGIN_NOTES: Final[Mapping[requests_api.ServiceRequestOrigin, str]] = {
    requests_api.ServiceRequestOrigin.GUEST_CHAT: "через бота",
    requests_api.ServiceRequestOrigin.STAFF_MANUAL: "вручную",
    requests_api.ServiceRequestOrigin.ESCALATION: "бот позвал сотрудника",
    requests_api.ServiceRequestOrigin.GUEST_FORM: "с формы гостя",
    requests_api.ServiceRequestOrigin.SHOWROOM_FORM: "из 3D-витрины",
    requests_api.ServiceRequestOrigin.FEEDBACK: "плохая оценка гостя",
    requests_api.ServiceRequestOrigin.COMPLAINT: "жалоба гостя",
    requests_api.ServiceRequestOrigin.REMAINDER: "остаток частичной",
    requests_api.ServiceRequestOrigin.API: "из внешней системы",
}
# Эти два печатаются и нулём; остальные — только ненулевыми (issue #313):
# заявок из эскалаций у отеля без службы эскалаций (spec 0039 §2.4), с формы
# гостя до включения room service (spec 0038) и через публичную дверь до первой
# интеграции (#122) не будет, и «0» каждый день объясняло бы менеджеру то, чего
# в его отеле нет.
_ORIGINS_SHOWN_AT_ZERO: Final = frozenset(
    {requests_api.ServiceRequestOrigin.GUEST_CHAT, requests_api.ServiceRequestOrigin.STAFF_MANUAL}
)


def parse_summary_day(raw: str | None) -> str:
    """День из query-параметра; всё непонятное — «сегодня».

    Не 422: ссылку с опечаткой мог прислать коллега, страница обязана
    открыться (канон `queue_filters.parse_queue_tab`).
    """
    return SUMMARY_DAY_YESTERDAY if raw == SUMMARY_DAY_YESTERDAY else SUMMARY_DAY_TODAY


def summary_path(tenant_slug: str, *, day: str) -> str:
    """URL страницы сводки — переключатель «Сегодня / Вчера» ссылками."""
    query = f"?day={SUMMARY_DAY_YESTERDAY}" if day == SUMMARY_DAY_YESTERDAY else ""
    return f"/staff/{tenant_slug}/summary{query}"


async def build_summary_context(staff: StaffContext, *, day: str) -> dict[str, Any]:
    """Контекст шаблона `summary.html`: плитки, таблица «По службам», дата.

    Вызывается внутри контекста тенанта запроса (его ставит звено
    `TenantResolver` кабинета) — владельцы чисел читают под RLS текущего
    тенанта, поэтому чужих чисел на странице не окажется.

    Конфиг отеля читается один раз: из него часовой пояс дня и выключатель
    оценок. Тенант без конфига — UTC и без плитки оценок, а не отказ страницы.
    """
    config = await queue.tenant_config(staff)
    zone = config.tzinfo if config is not None else UTC
    today = utc_now().astimezone(zone).date()
    service_day = today if day == SUMMARY_DAY_TODAY else today - timedelta(days=1)

    categories = await requests_api.list_categories()
    category_names = {category.id: category.name for category in categories}
    allowed = scope.allowed_category_ids(staff, categories)
    summary = await requests_api.day_summary(service_day, category_ids=allowed)
    escalations = (
        await count_escalations(created_after=summary.day_start, created_before=summary.day_end)
        if staff.role_key is StaffRole.MANAGER
        else None
    )
    # Окно суток — из ответа `day_summary`, как у эскалаций: одно окно на странице.
    feedback = (
        await feedback_api.count_feedback(
            start=summary.day_start, end=summary.day_end, category_ids=allowed
        )
        if config is not None and config.guest_feedback_enabled
        else None
    )
    complaint_count = (
        await feedback_api.count_complaints(start=summary.day_start, end=summary.day_end)
        if complaint_rights.can_read(staff, config)
        else None
    )

    return {
        "display_name": staff.display_name,
        "tenant_name": staff.tenant_name,
        "tenant_slug": staff.tenant_slug,
        "day_label": month_day_ru(service_day),
        "own_services": scope.own_services_label(staff, categories),
        "tabs": [
            {
                "label": "Сегодня",
                "href": summary_path(staff.tenant_slug, day=SUMMARY_DAY_TODAY),
                "active": day == SUMMARY_DAY_TODAY,
            },
            {
                "label": "Вчера",
                "href": summary_path(staff.tenant_slug, day=SUMMARY_DAY_YESTERDAY),
                "active": day == SUMMARY_DAY_YESTERDAY,
            },
        ],
        "is_empty": _is_empty(
            summary,
            escalations,
            rated=bool(feedback),
            complained=complaint_count is not None and not complaint_count.is_empty,
        ),
        "tiles": _tiles(summary, escalations),
        "feedback_tile": None if feedback is None else _feedback_tile(feedback, category_names),
        "complaints_tile": (
            None
            if complaint_count is None
            else {
                "value": _complaints_label(complaint_count),
                "href": complaint_rights.list_path(staff.tenant_slug),
            }
        ),
        "service_rows": [
            {
                "name": category_names.get(row.category_id, "—"),
                "created": row.created,
                "closed": row.closed,
            }
            for row in summary.by_service
        ],
        # Вне набора отеля (spec 0087) — без ссылки.
        "queue_path": (
            f"/staff/{staff.tenant_slug}/requests"
            if is_open(config, CabinetSection.REQUESTS)
            else None
        ),
    }


def _is_empty(
    summary: requests_api.RequestsDaySummary,
    escalations: int | None,
    *,
    rated: bool,
    complained: bool,
) -> bool:
    """Пустой день — ВСЕ числа сводки нули (§9), а не только «создано».

    Свои три числа считает их владелец (`has_no_requests`), эскалации —
    четвёртое, и его добавляет страница: тем же предикатом пользуется утреннее
    сообщение (§8), и разойтись им нельзя. У старшего эскалаций нет (None).
    Оценки гостя (`rated`, spec 0076 §6) — число только страницы: в утреннем
    сообщении его нет. Гость мог оценить вчерашнюю заявку в день без новых —
    такой день не пуст, иначе фраза «заявок не было» спрятала бы оценку. Так же и дело
    о жалобе (`complained`): без карточки (сбой) оно в числах заявок не видно.
    """
    return summary.has_no_requests() and not escalations and not rated and not complained


def _tiles(
    summary: requests_api.RequestsDaySummary, escalations: int | None
) -> list[dict[str, Any]]:
    """Плитки страницы — надписи дословно из §9 спеки; плитки эскалаций у
    старшего нет (`escalations` None, spec 0045 §3).

    Два числа показываются прочерком, а не нулём: медиана, когда в этот день не
    взяли ни одной заявки, и просрочка, когда у отеля выключены напоминания.
    Ноль на их месте читался бы как «брали мгновенно» и «сроки соблюдены».
    """
    tiles: list[dict[str, Any]] = [
        {
            "label": "Создано",
            "value": str(summary.created_total),
            "note": _created_note(summary.created_by_origin) if summary.created_total else None,
        },
        {
            "label": "Закрыто",
            "value": str(summary.closed_total),
            "note": f"выполнено {summary.closed_done} · отменено {summary.closed_cancelled}"
            if summary.closed_total
            else None,
        },
        {"label": "Открыто сейчас", "value": str(summary.open_now), "note": None},
        {
            "label": "Берут в работу",
            "value": _median_label(summary.claim_median_seconds),
            "note": "половину взятых брали быстрее"
            if summary.claim_median_seconds is not None
            else "в этот день не брали",
        },
        {
            "label": "Просрочено за день",
            "value": "—" if summary.overdue is None else str(summary.overdue),
            "note": "напоминания выключены" if summary.overdue is None else None,
        },
    ]
    if escalations is not None:
        tiles.append({"label": "Бот звал сотрудника", "value": str(escalations), "note": None})
    return tiles


def _created_note(origin: Mapping[requests_api.ServiceRequestOrigin, int]) -> str:
    """Подпись плитки «Создано»: «через бота 39 · вручную 8 · …».

    Сумма подписи обязана сходиться с «Создано» (§9), а `created_by_origin`
    исчерпывающий — поэтому источник без подписи здесь падает, а не
    пропускается: молча пропущенный, он увёл бы свои заявки из суммы, и никто
    бы этого не заметил (issue #327, тот же дефект, что #313, слоем выше).
    """
    unlabelled = sorted(set(origin) - _ORIGIN_NOTES.keys())
    if unlabelled:
        raise KeyError(f"нет подписи источника заявки для сводки: {unlabelled}")
    return " · ".join(
        f"{label} {origin[kind]}"
        for kind, label in _ORIGIN_NOTES.items()
        if kind in _ORIGINS_SHOWN_AT_ZERO or origin[kind]
    )


def _feedback_tile(
    counts: Sequence[feedback_api.FeedbackCount], category_names: Mapping[uuid.UUID, str]
) -> dict[str, Any]:
    """Плитка «Оценки гостей» — надписи дословно из spec 0076 §8.

    Итог за окно и строка на службу; порядок служб — как у «По службам»: больше
    оценок — выше, при равенстве — по имени. Оценок нет — «Пока нет», а не
    «хорошо 0 · плохо 0»: ноль читался бы как оценка.
    """
    if not counts:
        return {"value": "Пока нет", "lines": []}
    rows = sorted(
        ((category_names.get(count.category_id, "—"), count) for count in counts),
        key=lambda row: (-(row[1].up + row[1].down), row[0]),
    )
    return {
        "value": _ratings_label(
            sum(count.up for count in counts), sum(count.down for count in counts)
        ),
        "lines": [f"{name} — {_ratings_label(count.up, count.down)}" for name, count in rows],
    }


def _complaints_label(count: feedback_api.ComplaintDayCount) -> str:
    """«новых 3 · не закрыто 1» — надпись spec 0119 §7; второе число — на сейчас."""
    if count.is_empty:
        return "Пока нет"
    return f"новых {count.opened} · не закрыто {count.open_now}"


def _ratings_label(up: int, down: int) -> str:
    return f"хорошо {up} · плохо {down}"


def _median_label(seconds: int | None) -> str:
    """Медиана взятия словами; прочерк — если в этот день не брали.

    Саму формулировку («6 мин») даёт `shared/humanize`: те же числа теми же
    словами печатает утреннее сообщение (spec 0035 §8), а импортировать кабинет
    каналу нельзя — контракт 7 import-linter.
    """
    if seconds is None:
        return "—"
    return duration_label_ru(seconds)
