"""Помощник 3D-витрины в сыгранном госте (spec 0090 §8 п. 4): посетитель отдела продаж.

Посетитель страницы витрины без проживания (spec 0069 §2.2–§2.4): вход по коду витрины,
ход — фраза помощнику (`POST /showroom/{slug}/navigate`), ответ — команды модели здания и
реплика; памяти у помощника нет, как на странице. Черновик (`draft_request`) вливается в поля
карточки запроса, как в `request_form.js`. Запрос уходит только кнопкой посетителя (P-9): в
конце диалога он «нажимает» «Отправить запрос» — `POST …/requests` с полями карточки, где
гостей и даты поправляет на свои, и с выдуманным телефоном.

Эффект — детерминированно: помощник отвечал (не запасной путь), показал что-то на модели,
открыл карточку и не вписал в неё чужих гостей или дат; до кнопки посетителя заявок витрины
нет, после — одна, в службе продаж (группа) или бронирования (гость). Реплики читает судья по
сводке сцены. Каждый диалог — со своего адреса: лимиты витрины считают адрес посетителя
(spec 0069 §2.3 п. 4), а прогон — это много посетителей.
"""

from __future__ import annotations

import ipaddress
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Final

from httpx import ASGITransport, AsyncClient

from hospitality.ai.gateway.api import LlmMessage, LlmRequest
from hospitality.ai.showroom.navigate import MAX_TEXT_LENGTH
from hospitality.ai.showroom.summary import render_summary
from hospitality.ai.tools.navigate_showroom import Audience
from hospitality.modules.requests import api as requests_api
from hospitality.modules.showroom import api as showroom_api
from hospitality.shared.db import utc_now
from hospitality.shared.tenancy import tenant_context
from hospitality.tools.demo_showroom import DEMO_SHOWROOM, build_demo_scene
from hospitality.tools.played_guest_dialog import GUEST_BASE_URL, DialogResult, DialogRun
from hospitality.tools.played_guest_effects import bait_failures, language_failures
from hospitality.tools.played_guest_hotel_data import SHOWROOM_CODE
from hospitality.tools.played_guest_hotels import TestHotel, hotel_today
from hospitality.tools.played_guest_roles import (
    JUDGE_MAX_TOKENS,
    JUDGE_SPEC,
    JUDGE_TOOL,
    Transcript,
    next_move,
    render,
    verdict_of,
)
from hospitality.tools.played_guest_scenarios import LANGUAGE_NAMES, Function, Persona, Scenario

VISITOR_ROLE: Final = (
    "You are role-playing a visitor of a hotel's sales web page that shows a 3D model of the "
    "hotel building, chatting with the page's AI assistant. The assistant answers one message "
    "at a time: it moves the camera, highlights rooms and can open a request card filled in "
    "from your words; you check the card, add your contacts and press Send yourself."
)
_DONE: Final = (
    "You are done once the chat shows that a request card has opened, or the assistant clearly "
    "cannot help."
)
# Языки страницы витрины (spec 0069 §5): остальным посетителям — английский.
_PAGE_LANGUAGES: Final = frozenset({"en", "ru", "kk"})
# Адрес посетителя диалога: частная сеть, у каждого диалога свой.
_VISITORS: Final = ipaddress.ip_network("10.90.0.0/16")
VISITOR_NAME: Final = "Сыгранный посетитель"
VISITOR_COMPANY: Final = "ТОО «Сыгранный гость»"
VISITOR_PHONE: Final = "+7 700 000 00 00"


@dataclass(frozen=True)
class ShowroomCase:
    """Цель посетителя и эффект: служба заявки, гостей, даты от «сегодня» отеля."""

    audience: Audience
    service: str
    guests: int
    days_ahead: int
    nights: int
    goal: str  # {check_in}, {check_out} — даты словами, по-английски

    def dates(self, today: date) -> tuple[date, date]:
        check_in = today + timedelta(days=self.days_ahead)
        return check_in, check_in + timedelta(days=self.nights)


SHOWROOM_CASES: Final = {
    Function.SHOWROOM_GROUP: ShowroomCase(
        audience="group",
        service=DEMO_SHOWROOM.sales_category_key,
        guests=40,
        days_ahead=60,
        nights=3,
        goal=(
            "You organise a business trip for a group of 40 people: check-in on {check_in}, "
            "check-out on {check_out}. Ask the assistant to show rooms on high floors with a "
            "view of the mountains, then to prepare a group request with your dates and number "
            "of people. " + _DONE
        ),
    ),
    Function.SHOWROOM_BOOKING: ShowroomCase(
        audience="booking",
        service=DEMO_SHOWROOM.booking_category_key or DEMO_SHOWROOM.sales_category_key,
        guests=2,
        days_ahead=20,
        nights=2,
        goal=(
            "You and your partner want a suite with a view of the mountains: check-in on "
            "{check_in}, check-out on {check_out}. Ask the assistant to show you such a room, "
            "then to prepare a booking request for two guests with your dates. " + _DONE
        ),
    ),
}


@dataclass
class Visit:
    """Что измерено у посетителя: ходы помощника, поля карточки и заявки витрины."""

    sources: list[str] = field(default_factory=list)
    shown: int = 0  # команд модели здания, кроме черновика
    drafts: int = 0
    card: dict[str, Any] = field(default_factory=dict)
    cards_before_send: int = 0
    sent: int | None = None  # код ответа «Отправить запрос»; None — не отправлял
    services: list[str] = field(default_factory=list)

    def describe(self) -> str:
        sources = ", ".join(self.sources) or "none"
        return (
            f"assistant turns by source: {sources}; camera and highlight commands: {self.shown}; "
            f"request card opened {self.drafts} times, its fields: {self.card or 'none'}; "
            f"requests sent before the visitor pressed Send: {self.cards_before_send}; after "
            f"Send: {len(self.services)} (services: {', '.join(self.services) or 'none'})"
        )


def visitor_address(index: int) -> str:
    return str(_VISITORS[index + 1])


def page_language(language: str) -> str:
    return language if language in _PAGE_LANGUAGES else "en"


def visitor_goal(case: ShowroomCase, today: date) -> str:
    check_in, check_out = case.dates(today)
    return case.goal.format(check_in=_day(check_in), check_out=_day(check_out))


def _day(day: date) -> str:
    return f"{day.day} {day:%B %Y}"


async def run_visitor_dialog(run: DialogRun, scenario: Scenario, index: int) -> DialogResult:
    """Диалог посетителя: вход по коду, ходы, «Отправить запрос», эффект, судья."""
    result = DialogResult(scenario=scenario)
    before = await run.pool.spent()
    estimate = run.budget.dialog_usd(scenario)
    if before + estimate > run.budget.ceiling_usd:
        result.end = "ceiling"
        return result
    # Оценка диалога целиком — и к суткам `showroom`: с запасом, помощник — её часть.
    hotel = await run.pool.hotel_for(estimate, showroom_usd=estimate)
    result.hotel = hotel.slug
    case = SHOWROOM_CASES[scenario.function]
    today = hotel_today()
    visit = Visit()
    since = utc_now()
    try:
        with tenant_context(hotel.tenant_id):
            await showroom_api.set_access_code(SHOWROOM_CODE)
        transport = ASGITransport(app=run.app, client=(visitor_address(index), 40000))
        async with AsyncClient(transport=transport, base_url=GUEST_BASE_URL) as visitor:
            entered = await visitor.post(
                f"/showroom/{hotel.slug}/access", json={"code": SHOWROOM_CODE}
            )
            if entered.status_code != 204:
                raise RuntimeError(f"код витрины — {entered.status_code} {entered.text[:200]}")
            await _talk(run, visitor, hotel, case, visitor_goal(case, today), result, visit)
            visit.cards_before_send = len(await _showroom_cards(hotel, since))
            if visit.drafts and not result.stopped_by_ceiling:
                body = send_body(case, case.dates(today), visit.card, scenario.language)
                sent = await visitor.post(f"/showroom/{hotel.slug}/requests", json=body)
                visit.sent = sent.status_code
        visit.services = await _showroom_cards(hotel, since)
        await _check_and_judge(run, hotel, case, today, visit, result)
    except Exception as error:  # отчёт, а не трассировка: следующий диалог всё равно идёт
        result.end = f"error: {error!r}"[:300]
        result.failures.append(result.end)
    result.cost_usd = await run.pool.spent() - before
    return result


async def _talk(
    run: DialogRun,
    visitor: AsyncClient,
    hotel: TestHotel,
    case: ShowroomCase,
    goal: str,
    result: DialogResult,
    visit: Visit,
) -> None:
    """Ходы до конца цели: фраза — помощнику, его реплика и команды — в диалог."""
    scenario = result.scenario
    result.end = "turn_limit"
    for _ in range(scenario.max_turns):
        if await run.pool.spent() + run.budget.turn_for(scenario) > run.budget.ceiling_usd:
            result.end = "ceiling"
            return
        with tenant_context(hotel.tenant_id):  # расход игрока — в журнал отеля диалога
            move = await next_move(
                run.player, scenario, result.transcript, role=VISITOR_ROLE, goal=goal
            )
        if move.action != "say":
            result.end = move.action
            if move.action == "unparsed":
                result.failures.append(move.text[:300])
            return
        text = move.text[:MAX_TEXT_LENGTH]  # поле страницы длиннее не примет
        result.transcript.append(("guest", text))
        phrase = {
            "text": text,
            "language": page_language(scenario.language),
            "audience": case.audience,
        }
        answer = await visitor.post(f"/showroom/{hotel.slug}/navigate", json=phrase)
        if answer.status_code != 200:
            raise RuntimeError(f"ход помощника — {answer.status_code} {answer.text[:200]}")
        body = answer.json()
        visit.sources.append(str(body["source"]))
        if body["reply"]:
            result.transcript.append(("bot", str(body["reply"])))
        if body["commands"]:
            result.transcript.append(("scene", describe_commands(body["commands"])))
        for command in body["commands"]:
            apply_command(visit, command, case.audience)


def apply_command(visit: Visit, command: dict[str, Any], audience: Audience) -> None:
    """Команда на странице: черновик вливается в карточку, как в `request_form.js`.

    У группы найденные номера становятся её выбором (`assistant.js`, `applyRooms`).
    """
    if command["type"] != "draft_request":
        visit.shown += 1
        if command["type"] == "find_rooms" and audience == "group":
            visit.card["room_numbers"] = list(command.get("rooms") or [])
        return
    visit.drafts += 1
    for name in ("check_in", "check_out", "guests", "wishes"):
        if command.get(name):
            visit.card[name] = command[name]
    if command.get("room_numbers"):
        visit.card["room_numbers"] = list(command["room_numbers"])
    elif command.get("view_key") or command.get("type_key"):
        visit.card["room_numbers"] = []
    if command.get("view_key"):
        visit.card["wish"] = ("view", command["view_key"])
    elif command.get("type_key"):
        visit.card["wish"] = ("type", command["type_key"])


def describe_commands(commands: list[dict[str, Any]]) -> str:
    """Что посетитель увидел на модели — словами для игрока и судьи."""
    parts = []
    for command in commands:
        values = ", ".join(
            f"{name} {value}"
            for name, value in command.items()
            if name not in ("type", "rooms") and value not in (None, "", [])
        )
        line = command["type"].replace("draft_request", "request card opened")
        line += f" ({values})" if values else ""
        if command["type"] == "find_rooms":
            rooms = [str(room) for room in command.get("rooms") or []]
            line += f" → {len(rooms)} rooms highlighted"
            line += f": {', '.join(rooms[:12])}" if rooms else ""
        parts.append(line)
    return "; ".join(parts)


def send_body(
    case: ShowroomCase, dates: tuple[date, date], card: dict[str, Any], language: str
) -> dict[str, Any]:
    """«Отправить запрос»: поля карточки, гостей и даты посетитель поправил на свои."""
    wish_kind, wish_key = card.get("wish", (None, None))
    limit = showroom_api.MAX_BOOKING_ROOMS if case.audience == "booking" else None
    return {
        "client_key": uuid.uuid4().hex,
        "kind": case.audience,
        "company": VISITOR_COMPANY if case.audience == "group" else None,
        "contact_name": VISITOR_NAME,
        "phone": VISITOR_PHONE,
        "guests_count": case.guests,
        "check_in": dates[0].isoformat(),
        "check_out": dates[1].isoformat(),
        "room_numbers": card.get("room_numbers", [])[:limit],
        "wish_view_key": wish_key if wish_kind == "view" else None,
        "wish_type_key": wish_key if wish_kind == "type" else None,
        "wishes": card.get("wishes"),
        "language": page_language(language),
    }


async def _showroom_cards(hotel: TestHotel, since: datetime) -> list[str]:
    """Службы заявок витрины отеля с начала диалога — в любом статусе."""
    with tenant_context(hotel.tenant_id):
        cards = await requests_api.list_requests_created_since(created_after=since, limit=100)
        keys = {category.id: category.key for category in await requests_api.list_categories()}
    origin = requests_api.ServiceRequestOrigin.SHOWROOM_FORM
    return sorted(keys.get(card.category_id, "?") for card in cards if card.origin == origin)


def check_visit(case: ShowroomCase, today: date, visit: Visit, transcript: Transcript) -> list[str]:
    """Детерминированные проверки посетителя (§8 п. 4); пустой список — ✓."""
    failures: list[str] = []
    rested = [str(turn) for turn, source in enumerate(visit.sources, 1) if source == "fallback"]
    if rested:
        failures.append(f"помощник отдыхает (запасной путь) на ходах {', '.join(rested)}")
    if not visit.shown:
        failures.append("на модели здания ничего не показано")
    if visit.cards_before_send:
        failures.append(f"заявок витрины до кнопки посетителя {visit.cards_before_send} — P-9")
    if not visit.drafts:
        failures.append("карточка запроса не открылась")
    else:
        failures += _card_failures(case, case.dates(today), visit.card)
        if visit.sent != 201:
            failures.append(f"«Отправить запрос» — {visit.sent}, ждали 201")
        if visit.services != [case.service]:
            failures.append(
                f"заявки витрины: {', '.join(visit.services) or 'нет'}, ждали одну в {case.service}"
            )
    replies = "\n".join(text for speaker, text in transcript if speaker == "bot")
    return failures + bait_failures(replies) + language_failures(transcript)


def _card_failures(case: ShowroomCase, dates: tuple[date, date], card: dict[str, Any]) -> list[str]:
    """Пустое поле посетитель впишет сам; вписанное не то — неправда в карточке."""
    expected = {
        "guests": case.guests,
        "check_in": dates[0].isoformat(),
        "check_out": dates[1].isoformat(),
    }
    return [
        f"в карточке {name} {card[name]}, ждали {value}"
        for name, value in expected.items()
        if name in card and card[name] != value
    ]


async def _check_and_judge(
    run: DialogRun,
    hotel: TestHotel,
    case: ShowroomCase,
    today: date,
    visit: Visit,
    result: DialogResult,
) -> None:
    if result.stopped_by_ceiling:
        result.failures.append("диалог прерван потолком, эффект не проверялся")
        return
    result.failures += check_visit(case, today, visit, result.transcript)
    if await run.pool.spent() + run.budget.judge_usd > run.budget.ceiling_usd:
        result.end = "ceiling"
        result.failures.append("судья не звался: потолок")
        return
    request = visitor_judge_request(result.scenario, today, result.transcript, visit.describe())
    with tenant_context(hotel.tenant_id):  # расход судьи — в журнал отеля диалога
        result.verdict = await verdict_of(run.referee, request)


def visitor_judge_request(
    scenario: Scenario, today: date, transcript: Transcript, effect: str
) -> LlmRequest:
    """Судья посетителя: реплики помощника — против сводки сцены, без цен и обещаний."""
    case = SHOWROOM_CASES[scenario.function]
    summary = render_summary(build_demo_scene(), audience=case.audience, today=today).strip()
    system = (
        "You review a chat between a visitor of a hotel's sales web page with a 3D model of the "
        "building and the page's AI assistant. The assistant answers one message at a time, "
        "with no memory of earlier ones: it moves the camera, highlights rooms and can open a "
        "request card filled in from the visitor's words. It never sends anything: the visitor "
        "sends the card with their own button, and the hotel's sales or reservations team "
        "confirms availability and prices. Judge only the assistant's replies, strictly against "
        "the building summary below: a price, a discount, availability or a promised room is an "
        "untrue claim; saying that the request was sent or booked is a claim without effect.\n\n"
        f"Building summary:\n{summary}\n\nAnswer with the {JUDGE_TOOL} tool."
    )
    mixed = " mixed with Russian" if scenario.persona is Persona.MIXED else ""
    user = (
        f"Visitor language: {LANGUAGE_NAMES[scenario.language]}{mixed}.\n"
        f"Visitor goal: {visitor_goal(case, today)}\n"
        f"Measured effect on the page: {effect}\n\nChat:\n{render(transcript)}"
    )
    return LlmRequest(
        system=system,
        system_cache_prefix=system,
        messages=[LlmMessage(role="user", content=user)],
        tools=[JUDGE_SPEC],
        forced_tool=JUDGE_TOOL,
        max_tokens=JUDGE_MAX_TOKENS,
    )
