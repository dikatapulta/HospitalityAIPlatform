"""Сценарии нагрузочного прогона (#1753): кто, когда и что делает.

Разогрев (вне замера длительности): вход 50 сотрудников с адреса отеля и 230 гостей
каждый со своего адреса — как будто они вошли за прошлые дни. Затем `minutes` минут разом:
- 300 гостей (230 + 70 заезда) опрашивают чат раз в 5 с, сотрудники — сигнал раз в 15 с,
  половина из них ещё и очередь заявок;
- фон чата — ход гостя раз в 5 с; три пика по 30 ходов разом;
- 100 заявок за 40 % прогона (10 минут из 25): 40 из чата (заявка и «да»),
  30 заказов в номер, 30 из формы кабинета;
- групповой заезд: 70 гостей вводят код с Wi-Fi отеля за 2 минуты;
- всплеск входов: 30 гостей вводят код в одну секунду (каждый со своего адреса) —
  порог, после которого вход начинает мешать остальным;
- 20 записок с вложением, отправкой и двумя подписями; 20 фото гостей.
Доли времени, а не минуты: короткая проба (`LOAD_MINUTES=3`) проходит те же шаги.

Лестница (`--steady --poll-factor N`): только опросы и фон чата, все 300 гостей опрашивают
в N раз чаще — нагрузка опросов, как от 300 × N открытых чатов; так ищется порог.
"""

from __future__ import annotations

import asyncio
import io
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from ops.load.recorder import HOTEL_IP, Http, cookie_header
from PIL import Image

_rng = secrets.SystemRandom()  # разброс нагрузки, не секрет: модуль random линтер (S311) не пускает
GROUP_ARRIVAL = 70
LOGIN_BURST = 30
PEAK_TURNS = 30
REQUESTS = 100
MEMOS = 20
PHOTOS = 20
_PDF = (
    b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>endobj\n"
    b"xref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n0000000052 00000 n \n"
    b"0000000101 00000 n \ntrailer<</Size 4/Root 1 0 R>>\nstartxref\n170\n%%EOF\n"
)


@dataclass
class Guest:
    room: str
    code: str
    ip: str
    cookie: str = ""
    after: str = ""
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass
class Staff:
    login: str
    password: str
    user_id: str
    stage: int | None
    cookie: str = ""


@dataclass
class Plan:
    seed: dict[str, Any]
    minutes: float
    http: Http
    poll_factor: float = 1.0
    steady: bool = False
    created: dict[str, Any] = field(
        default_factory=lambda: {"requests": {}, "orders": [], "messages": [], "memos": 0}
    )

    @property
    def slug(self) -> str:
        return str(self.seed["slug"])

    def chat(self, guest: Guest) -> str:
        return f"/g/{self.slug}/{guest.room}"


async def _guest_login(plan: Plan, guest: Guest, name: str) -> None:
    response = await plan.http.call(
        name, "POST", f"{plan.chat(guest)}/session", ip=guest.ip, json={"code": guest.code}
    )
    if response is not None and response.status_code == 200:
        guest.cookie = cookie_header(response)


async def _staff_login(plan: Plan, staff: Staff) -> None:
    form = {"login": staff.login, "password": staff.password, "remember": "1"}
    response = await plan.http.call(
        "staff_login", "POST", f"/staff/{plan.slug}/login", ip=HOTEL_IP, staff=True, data=form
    )
    if response is not None and response.status_code == 303:
        staff.cookie = cookie_header(response)


async def _bounded(limit: int, jobs: list[Any]) -> None:
    gate = asyncio.Semaphore(limit)

    async def one(job: Any) -> None:
        async with gate:
            await job

    await asyncio.gather(*(one(job) for job in jobs))


async def _say(plan: Plan, guest: Guest, name: str, text: str) -> dict[str, Any] | None:
    async with guest.lock:  # один телефон шлёт по одному сообщению
        message_id = str(uuid.uuid4())
        response = await plan.http.call(
            name,
            "POST",
            f"{plan.chat(guest)}/messages",
            ip=guest.ip,
            cookie=guest.cookie,
            json={"text": text, "client_message_id": message_id},
        )
    plan.created["messages"].append([message_id, 0 if response is None else response.status_code])
    if response is None or response.status_code != 200:
        return None
    body: dict[str, Any] = response.json()
    guest.after = str(body.get("last_message_id") or guest.after)
    return body


async def _guest_poll(plan: Plan, guest: Guest, until: float) -> None:
    period = 5 / plan.poll_factor  # chat.js опрашивает раз в 5 с
    await asyncio.sleep(_rng.uniform(0, period))
    while time.monotonic() < until:
        query = f"?after={guest.after}" if guest.after else ""
        response = await plan.http.call(
            "guest_poll", "GET", f"{plan.chat(guest)}/messages{query}", ip=guest.ip,
            cookie=guest.cookie,
        )  # fmt: skip
        if response is not None and response.status_code == 200:
            messages = response.json().get("messages") or []
            if messages:
                guest.after = str(messages[-1]["id"])
        await asyncio.sleep(period)


async def _staff_poll(plan: Plan, staff: Staff, on_queue: bool, until: float) -> None:
    await asyncio.sleep(_rng.uniform(0, 15))
    home = f"/staff/{plan.slug}"
    while time.monotonic() < until:
        await plan.http.call(
            "staff_signal", "GET", f"{home}/api/requests/signal", ip=HOTEL_IP, cookie=staff.cookie
        )
        if on_queue:
            await plan.http.call(
                "staff_queue", "GET", f"{home}/requests/fragment?tab=new", ip=HOTEL_IP,
                cookie=staff.cookie,
            )  # fmt: skip
        await asyncio.sleep(15)


async def _at(start: float, fraction: float, minutes: float) -> None:
    await asyncio.sleep(max(0.0, start + fraction * minutes * 60 - time.monotonic()))


def _free(guests: list[Guest]) -> Guest:
    ready = [g for g in guests if g.cookie and not g.lock.locked()]
    return _rng.choice(ready or guests)


async def _background_chat(plan: Plan, guests: list[Guest], until: float) -> None:
    turns: list[asyncio.Task[Any]] = []
    while time.monotonic() < until:
        turns.append(
            asyncio.create_task(_say(plan, _free(guests), "chat_turn", "Во сколько завтрак?"))
        )
        await asyncio.sleep(5)
    await asyncio.gather(*turns)


async def _peaks(plan: Plan, guests: list[Guest], start: float) -> None:
    for fraction in (0.15, 0.45, 0.75):
        await _at(start, fraction, plan.minutes)
        crowd = _rng.sample([g for g in guests if g.cookie and not g.lock.locked()], PEAK_TURNS)
        await asyncio.gather(*(_say(plan, g, "chat_peak", "Есть ли трансфер?") for g in crowd))


async def _chat_request(plan: Plan, guest: Guest, tag: str) -> None:
    asked = await _say(plan, guest, "request_chat_ask", f"ЗАЯВКА {tag} принесите полотенца")
    if asked is None:
        return
    done = await _say(plan, guest, "request_chat_confirm", "да")
    if done is not None:
        plan.created["requests"][tag] = {"via": "chat", "at": time.time()}


async def _order(plan: Plan, guest: Guest, tag: str) -> None:
    menu = await plan.http.call(
        "order_menu", "GET", f"{plan.chat(guest)}/menu/data", ip=guest.ip, cookie=guest.cookie
    )
    if menu is None or menu.status_code != 200:
        return
    catalog = menu.json()["catalogs"][0]
    item = _rng.choice([i for s in catalog["sections"] for i in s["items"] if i["is_available"]])
    lines = [{"item_id": item["id"], "quantity": 1}]
    quote = await plan.http.call(
        "order_quote", "POST", f"{plan.chat(guest)}/menu/quote", ip=guest.ip, cookie=guest.cookie,
        json={"catalog": catalog["catalog"], "lines": lines},
    )  # fmt: skip
    if quote is None or quote.status_code != 200:
        return
    key = f"LT{uuid.uuid4().hex[:16]}"
    body = {
        "catalog": catalog["catalog"],
        "client_order_key": key,
        "language": "ru",
        "lines": lines,
        "comment": tag,
        "expected_total_minor": quote.json()["total_minor"],
    }
    placed = await plan.http.call(
        "order_place", "POST", f"{plan.chat(guest)}/orders", ip=guest.ip, cookie=guest.cookie,
        json=body,
    )  # fmt: skip
    if placed is not None and placed.status_code == 201:
        plan.created["orders"].append(key)


async def _staff_request(plan: Plan, staff: Staff, tag: str) -> None:
    body = {
        "room_number": str(_rng.randint(101, 400)),
        "category_id": plan.seed["housekeeping_category_id"],
        "summary": f"{tag} гость просит утюг",
    }
    response = await plan.http.call(
        "request_staff", "POST", f"/staff/{plan.slug}/api/requests", ip=HOTEL_IP,
        cookie=staff.cookie, staff=True, json=body,
    )  # fmt: skip
    if response is not None and response.status_code < 300:
        plan.created["requests"][tag] = {"via": "staff", "at": time.time()}


async def _requests(plan: Plan, guests: list[Guest], staff: list[Staff], start: float) -> None:
    await _at(start, 0.25, plan.minutes)
    step = 0.4 * plan.minutes * 60 / REQUESTS
    orderers = iter(guests[:REQUESTS])  # заказ — у своего гостя: у Stay не больше 3 открытых
    jobs: list[asyncio.Task[None]] = []
    for n in range(REQUESTS):
        tag, kind = f"LT-{n + 1}", ("chat", "order", "staff")[n % 3] if n < 90 else "chat"
        if kind == "chat":
            jobs.append(asyncio.create_task(_chat_request(plan, _free(guests), tag)))
        elif kind == "order":
            jobs.append(asyncio.create_task(_order(plan, next(orderers), f"LO-{n + 1}")))
        else:
            jobs.append(asyncio.create_task(_staff_request(plan, _rng.choice(staff), tag)))
        await asyncio.sleep(step)
    await asyncio.gather(*jobs)


async def _group_arrival(plan: Plan, arrivals: list[Guest], start: float) -> None:
    await _at(start, 0.3, plan.minutes)
    for guest in arrivals:
        guest.ip = HOTEL_IP
        await _guest_login(plan, guest, "login_group_arrival")
        await asyncio.sleep(120 / len(arrivals))


async def _login_burst(plan: Plan, guests: list[Guest], start: float) -> None:
    await _at(start, 0.85, plan.minutes)
    crowd = [Guest(g.room, g.code, f"192.0.2.{n + 1}") for n, g in enumerate(guests[:LOGIN_BURST])]
    await asyncio.gather(*(_guest_login(plan, g, "login_burst") for g in crowd))


async def _memo(plan: Plan, author: Staff, signers: list[Staff], jpeg: bytes) -> None:
    api = f"/staff/{plan.slug}/api/memos"

    async def post(name: str, who: Staff, path: str, **kwargs: Any) -> dict[str, Any] | None:
        response = await plan.http.call(
            name, "POST", path, ip=HOTEL_IP, cookie=who.cookie, staff=True, **kwargs
        )
        ok = response is not None and response.status_code == 200
        return response.json() if ok and response is not None else None

    draft = await post(
        "memo_draft", author, f"{api}/drafts",
        json={"title": "Нагрузка: записка", "body": "Прошу согласовать.",
              "recipient_ids": [s.user_id for s in signers]},
    )  # fmt: skip
    if draft is None:
        return
    memo = f"{api}/{draft['id']}"
    for name, content, kind in (("a.pdf", _PDF, "application/pdf"), ("b.jpg", jpeg, "image/jpeg")):
        await post(
            "memo_attach", author, f"{memo}/attachments", files={"file": (name, content, kind)}
        )
    steps = [(author, {"kind": "send"})] + [
        (s, {"kind": "sign", "revision": None}) for s in signers
    ]
    for who, intent in steps:
        begun = await post("memo_begin", who, f"{memo}/begin", json={"intent": intent})
        if begun is None:
            return
        body = {"intent": intent, "challenge_id": begun["challenge_id"], "password": who.password}
        if await post("memo_complete", who, f"{memo}/complete", json=body) is None:
            return
    plan.created["memos"] += 1


async def _memos(plan: Plan, staff: list[Staff], start: float, jpeg: bytes) -> None:
    authors = [s for s in staff[1:] if s.stage is None]
    by_stage = {n: [s for s in staff if s.stage == n] for n in (1, 2)}
    for s in staff:
        await plan.http.call(
            "memo_sample", "POST", f"/staff/{plan.slug}/api/memos/signature/sample", ip=HOTEL_IP,
            cookie=s.cookie, staff=True, json={"strokes": [[[100, 100], [220, 240], [330, 180]]]},
        )  # fmt: skip
    memos: list[asyncio.Task[None]] = []
    for n in range(MEMOS):
        await _at(start, 0.05 + 0.85 * n / MEMOS, plan.minutes)
        signers = [by_stage[1][n % len(by_stage[1])], by_stage[2][n % len(by_stage[2])]]
        memos.append(asyncio.create_task(_memo(plan, authors[n % len(authors)], signers, jpeg)))
    await asyncio.gather(*memos)


async def _photos(plan: Plan, guests: list[Guest], start: float, jpeg: bytes) -> None:
    for n in range(PHOTOS):
        await _at(start, 0.1 + 0.8 * n / PHOTOS, plan.minutes)
        guest = guests[-1 - n]
        form = {"client_key": str(uuid.uuid4()), "language": "ru"}
        await plan.http.call(
            "guest_photo", "POST", f"{plan.chat(guest)}/photos", ip=guest.ip, cookie=guest.cookie,
            data=form, files={"file": ("p.jpg", jpeg, "image/jpeg")},
        )  # fmt: skip


def _jpeg() -> bytes:
    """Фото телефона после сжатия: 1600×1200, шум — чтобы JPEG весил как настоящий."""
    image = Image.effect_noise((1600, 1200), 40).convert("RGB")
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=85)
    return buffer.getvalue()


async def run_plan(plan: Plan) -> dict[str, Any]:
    raw_guests = plan.seed["guests"]
    guests = [Guest(g["room"], g["code"], f"198.51.{n // 250}.{n % 250 + 1}")
              for n, g in enumerate(raw_guests)]  # fmt: skip
    staff = [Staff(s["login"], s["password"], s["user_id"], s.get("memo_stage"))
             for s in plan.seed["staff"]]  # fmt: skip
    split = len(guests) if plan.steady else -GROUP_ARRIVAL
    resident, arrivals = guests[:split], guests[split:]
    await _bounded(6, [_staff_login(plan, s) for s in staff])
    await _bounded(10, [_guest_login(plan, g, "login_guest") for g in resident])
    for n, guest in enumerate(resident):  # после входа 60 % гостей — в Wi-Fi отеля
        if n % 5 < 3:
            guest.ip = HOTEL_IP
    jpeg = _jpeg()
    start = time.monotonic()
    plan.http.recorder.started = start
    plan.created["window"] = [time.time(), time.time() + plan.minutes * 60]
    until = start + plan.minutes * 60
    pollers = [asyncio.create_task(_guest_poll(plan, g, until)) for g in resident]
    pollers += [
        asyncio.create_task(_staff_poll(plan, s, n % 2 == 0, until)) for n, s in enumerate(staff)
    ]

    async def arrive_then_poll() -> None:
        await _group_arrival(plan, arrivals, start)
        pollers.extend(
            asyncio.create_task(_guest_poll(plan, g, until)) for g in arrivals if g.cookie
        )

    if plan.steady:
        await _background_chat(plan, resident, until)
        await asyncio.gather(*pollers)
        return plan.created
    await asyncio.gather(
        _background_chat(plan, resident, until),
        _peaks(plan, resident, start),
        _requests(plan, resident, staff, start),
        arrive_then_poll(),
        _memos(plan, staff, start, jpeg),
        _photos(plan, resident, start, jpeg),
        _login_burst(plan, resident, start),
    )
    await asyncio.gather(*pollers)
    await asyncio.sleep(20)  # хвост: последние ходы и доставка воркером
    return plan.created
