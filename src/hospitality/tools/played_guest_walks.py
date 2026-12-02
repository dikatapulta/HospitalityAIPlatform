"""Функции без модели (spec 0090 §4): проход гостя по HTTP раздела, $0.

Гость уже вошёл по коду, cookie — его. Проход идёт по тем же адресам, что страница
раздела в телефоне, и сверяет ответ сервера с тем, что записано в базе: заказ из меню,
оценка заявки, запрос документов, запрос столика. Каждый шаг ложится в диалог строкой
`page`, расхождение — ✗ с причиной. Карточки персонала, которые проход оставил,
считает общая проверка эффекта (`played_guest_effects`) по ожиданию функции.

Страница отключений (#991) проверяется при недоступной базе: на время прохода процесс
смотрит в порт 1, где Postgres нет, — тот же приём, что у `test_outage.py`; после —
прежние настройки и свежий engine.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Final

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response

from hospitality.channels.web.page import UNAVAILABLE_PAGE
from hospitality.modules.documents import api as documents_api
from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.requests import api as requests_api
from hospitality.modules.room_service import api as room_service_api
from hospitality.modules.table_booking import api as table_booking_api
from hospitality.shared.config import get_settings
from hospitality.shared.db import get_engine
from hospitality.shared.tenancy import tenant_context
from hospitality.tools.played_guest_hotels import Seat
from hospitality.tools.played_guest_roles import Transcript
from hospitality.tools.played_guest_scenarios import Function

# Языки страниц разделов (spec 0038, 0064, 0049): остальным гостям — английский.
_PAGE_LANGUAGES: Final = frozenset({"kk", "ru", "en"})
_BROWSER_ACCEPT: Final = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
# Выдуманные реквизиты без цифр: щит публичности ловит двенадцать цифр подряд как ИИН.
BILL_TO: Final = "ТОО «Сыгранный гость», Алматы, улица Примерная"
FEEDBACK_COMMENT: Final = "Подушки принесли только через два часа."


@dataclass
class Walk:
    """Проход одного гостя: его HTTP, приложение (для страницы отключений) и итог."""

    guest: AsyncClient
    app: FastAPI
    seat: Seat
    language: str
    steps: Transcript = field(default_factory=list)
    failures: list[str] = field(default_factory=list)

    @property
    def page_language(self) -> str:
        return self.language if self.language in _PAGE_LANGUAGES else "en"

    async def call(
        self,
        method: str,
        path: str,
        expect: int,
        *,
        client: AsyncClient | None = None,
        **kwargs: Any,
    ) -> Response | None:
        """Запрос к разделу от имени гостя; не тот код — ✗ и None."""
        address = f"/g/{self.seat.hotel.slug}/{self.seat.room}{path}"
        response = await (client or self.guest).request(method, address, **kwargs)
        self.steps.append(("page", f"{method} {path} → {response.status_code}"))
        if response.status_code != expect:
            self.failures.append(
                f"{method} {path} — {response.status_code}, ждали {expect}: {response.text[:200]}"
            )
            return None
        return response

    def expect(self, ok: bool, failure: str) -> None:
        if not ok:
            self.failures.append(failure)


def _key() -> str:
    return uuid.uuid4().hex


async def walk_room_service(walk: Walk) -> None:
    """Меню → итог по ценам сервера → заказ двух порций → заказ в базе → гость отменяет."""
    data = await walk.call("GET", "/menu/data", 200)
    if data is None:
        return
    found = _first_item(data.json())
    if found is None:
        walk.failures.append("в меню нет каталога, который принимает заказы, с доступной позицией")
        return
    catalog, item_id = found
    lines = [{"item_id": item_id, "quantity": 2}]
    quote = await walk.call("POST", "/menu/quote", 200, json={"catalog": catalog, "lines": lines})
    if quote is None:
        return
    total = int(quote.json()["total_minor"])
    order = {
        "catalog": catalog,
        "client_order_key": _key(),
        "language": walk.page_language,
        "lines": lines,
        "expected_total_minor": total,
    }
    placed = await walk.call("POST", "/orders", 201, json=order)
    if placed is None:
        return
    order_id = uuid.UUID(placed.json()["id"])
    with tenant_context(walk.seat.hotel.tenant_id):
        stored = await room_service_api.get_order_for_stay(order_id, walk.seat.stay_id)
    walk.expect(stored.total_minor == total, f"в базе сумма {stored.total_minor}, в итоге {total}")
    cancelled = await walk.call("POST", f"/orders/{order_id}/cancel", 200)
    if cancelled is not None:
        stage = cancelled.json()["stage"]
        walk.expect(stage == "cancelled", f"после отмены заказ «{stage}»")


def _first_item(data: dict[str, Any]) -> tuple[str, str] | None:
    for catalog in data["catalogs"]:
        if not catalog["accepting_orders"]:
            continue
        for section in catalog["sections"]:
            for item in section["items"]:
                if item["is_available"] and item["hidden_at"] is None:
                    return str(catalog["catalog"]), str(item["id"])
    return None


async def walk_feedback(walk: Walk) -> None:
    """Выполненная заявка → палец вниз → «что было не так» → карточка ресепшена."""
    request_id = await _done_request(walk.seat)
    body = {"request_id": str(request_id), "rating": "down"}
    rated = await walk.call("POST", "/feedback", 200, json=body)
    if rated is None:
        return
    walk.expect(rated.json()["passed_to_staff"], "палец вниз не дошёл до персонала")
    comment = {"request_id": str(request_id), "comment": FEEDBACK_COMMENT}
    if await walk.call("POST", "/feedback/comment", 200, json=comment) is None:
        return
    with tenant_context(walk.seat.hotel.tenant_id):
        states = await feedback_api.feedback_states([request_id], stay_id=walk.seat.stay_id)
    state = states.get(request_id)
    walk.expect(
        state is not None
        and state.rating == feedback_api.FeedbackRating.DOWN
        and state.commented
        and state.passed_to_staff,
        f"в базе оценка {state}, ждали «вниз», с комментарием, у персонала",
    )


async def _done_request(seat: Seat) -> uuid.UUID:
    """Заявка хаускипинга проживания, выполненная сотрудником, — то, что гость оценивает."""
    with tenant_context(seat.hotel.tenant_id):
        categories = await requests_api.list_categories()
        housekeeping = next(category for category in categories if category.key == "housekeeping")
        card = await requests_api.create_request(
            requests_api.ServiceRequestCreate(
                category_id=housekeeping.id,
                origin=requests_api.ServiceRequestOrigin.STAFF_MANUAL,
                summary="Две подушки",
                room_number=seat.room,
                guest_language="ru",
            ),
            stay_id=seat.stay_id,
        )
        await requests_api.change_request_status(card.id, requests_api.RequestStatus.IN_PROGRESS)
        await requests_api.change_request_status(card.id, requests_api.RequestStatus.DONE)
    return card.id


async def walk_documents(walk: Walk) -> None:
    """Реквизиты для АВР текстом, без файлов → запрос проживания у бухгалтерии."""
    # Поля без имени файла httpx шлёт частями multipart — как форма страницы.
    form = {
        "client_key": (None, _key()),
        "language": (None, walk.page_language),
        "bill_to": (None, BILL_TO),
    }
    sent = await walk.call("POST", "/documents", 200, files=form)
    if sent is None:
        return
    walk.expect(sent.json()["files_count"] == 0, f"файлов в ответе {sent.json()['files_count']}")
    with tenant_context(walk.seat.hotel.tenant_id):
        request_ids = await documents_api.list_stay_request_ids(walk.seat.stay_id)
        acts = [await documents_api.get_act_request_by_request(rid) for rid in request_ids]
    walk.expect(len(acts) == 1 and acts[0] is not None, f"запросов АВР в базе {len(acts)}, ждали 1")


async def walk_table_booking(walk: Walk) -> None:
    """Рестораны и слоты → запрос столика на двоих → бронь в базе → гость отменяет."""
    data = await walk.call("GET", "/table/data", 200)
    if data is None:
        return
    slot = _first_slot(data.json())
    if slot is None:
        walk.failures.append("ни у одного ресторана нет свободного слота до выезда")
        return
    restaurant, day, hour = slot
    body = {
        "client_key": _key(),
        "restaurant_key": restaurant,
        "date": day,
        "time": hour,
        "party_size": 2,
        "wishes": "Столик у окна",
        "language": walk.page_language,
    }
    placed = await walk.call("POST", "/table/bookings", 201, json=body)
    if placed is None:
        return
    booking_id = uuid.UUID(placed.json()["id"])
    with tenant_context(walk.seat.hotel.tenant_id):
        stored = await table_booking_api.get_booking_for_stay(booking_id, walk.seat.stay_id)
    walk.expect(
        stored.restaurant_key == restaurant and stored.stage == "waiting",
        f"в базе бронь {stored.restaurant_key} «{stored.stage}», ждали {restaurant} «waiting»",
    )
    cancelled = await walk.call("POST", f"/table/bookings/{booking_id}/cancel", 200)
    if cancelled is not None:
        stage = cancelled.json()["stage"]
        walk.expect(stage == "cancelled", f"после отмены бронь «{stage}»")


def _first_slot(data: dict[str, Any]) -> tuple[str, str, str] | None:
    for restaurant in data["restaurants"]:
        for day in restaurant["days"]:
            if day["slots"]:
                return str(restaurant["key"]), str(day["date"]), str(day["slots"][0])
    return None


async def walk_outage_page(walk: Walk) -> None:
    """База недоступна: чат и меню отдают страницу «позвоните на ресепшен», а не JSON."""
    previous = os.environ.get("POSTGRES_PORT")
    os.environ["POSTGRES_PORT"] = "1"  # здесь Postgres никто не слушает
    get_settings.cache_clear()
    get_engine.cache_clear()
    try:
        transport = ASGITransport(app=walk.app, raise_app_exceptions=False)
        broken = AsyncClient(transport=transport, base_url=walk.guest.base_url)
        async with broken:
            broken.cookies = walk.guest.cookies
            for path in ("", "/menu"):
                headers = {"Accept": _BROWSER_ACCEPT}
                page = await walk.call("GET", path, 500, client=broken, headers=headers)
                if page is not None:
                    walk.expect(
                        page.text == UNAVAILABLE_PAGE, f"GET {path or '/'} — не та страница"
                    )
    finally:
        await get_engine().dispose()
        if previous is None:
            os.environ.pop("POSTGRES_PORT", None)
        else:
            os.environ["POSTGRES_PORT"] = previous
        get_settings.cache_clear()
        get_engine.cache_clear()


WALKS: Final[dict[Function, Callable[[Walk], Awaitable[None]]]] = {
    Function.ROOM_SERVICE: walk_room_service,
    Function.FEEDBACK: walk_feedback,
    Function.DOCUMENTS: walk_documents,
    Function.TABLE_BOOKING: walk_table_booking,
    Function.OUTAGE_PAGE: walk_outage_page,
}
