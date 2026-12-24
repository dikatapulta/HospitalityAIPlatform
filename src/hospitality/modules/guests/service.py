"""Бизнес-логика модуля guests (spec 0027, ADR-008 §3–§4).

Каждая функция — одна транзакция по канону P-4/P-12: вызывается внутри
`tenant_context`, открывает `session_scope()`; события публикуются в той же
транзакции, что бизнес-запись (P-6). Ожидаемые ошибки персонала — `AppError`
с кодами каталога (R-8); отказ привязки и невалидная сессия — НЕ ошибки,
а `None`: для гостя это штатный путь строгого auth-only (Q7/Q8).

Криптографика (обоснование — spec 0027 §1.2–1.3; формат кода — spec 0033 Ф-2):
- код заселения: 6 цифр (10⁶), в БД — bcrypt; проверка не ищет по хэшу —
  тройка тенант+комната+код ведёт к единственному активному коду Stay и
  одному bcrypt-verify; малое пространство держат rate-limit по (tenant, room)
  и ссылка привязки с листка как основной путь вовсе без ввода;
- токен сессии: `secrets.token_urlsafe(32)` (256 бит), в БД — SHA-256.
bcrypt блокирует поток (~сотни мс) — hashpw/checkpw идут через `shared/hash_slots.run_hash`:
поток, чтобы не останавливать event loop, и не больше двух разом на процесс (#1765);
не дождался места — ERR-PLATFORM-015. Ни bcrypt, ни ожидание места не идут внутри
транзакции: соединение пула базы нужно и остальным запросам отеля.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import datetime
from typing import Final

import bcrypt
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.guests.consent_records import stay_consent_record
from hospitality.modules.guests.events import StayCheckedIn, StayCheckedOut
from hospitality.modules.guests.models import (
    Guest,
    GuestIdentity,
    GuestIdentityKind,
    GuestSession,
    Stay,
    StayAccessCode,
    StayBindLink,
    StaySource,
    StayStatus,
)
from hospitality.modules.guests.schemas import (
    ActiveGuestSession,
    GuestSessionGrant,
    GuestSessionStart,
    StayCheckIn,
    StayCheckInResult,
    StayRead,
)
from hospitality.platform.staff_actions import (
    StaffAction,
    StaffActionRecord,
    StaffActor,
    record_staff_action,
)
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.events import publish
from hospitality.shared.hash_slots import HashKind, run_hash
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

# Коды каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_GUESTS_STAY_NOT_FOUND = "ERR-GUESTS-001"
ERR_GUESTS_ROOM_OCCUPIED = "ERR-GUESTS-002"
ERR_GUESTS_CODE_REISSUE_CONFLICT = "ERR-GUESTS-003"
ERR_GUESTS_CHECK_OUT_IN_PAST = "ERR-GUESTS-004"

# Алфавит кода заселения — только цифры (spec 0033 Ф-2, решение 30.07.2026):
# надёжнее рукописно и по телефону, чем буквенно-цифровой формат spec 0027.
ACCESS_CODE_ALPHABET: Final = "0123456789"
ACCESS_CODE_LENGTH: Final = 6

# Имя partial unique индекса активного Stay комнаты (models.Stay) — опознаётся
# в тексте IntegrityError: гонка двух одновременных заселений одной комнаты.
_ACTIVE_STAY_CONSTRAINT: Final = "uq_stays_tenant_room_checked_in"

# last_used_at обновляется не чаще раза в этот интервал (не писать на каждый
# poll веб-чата; наблюдаемость мёртвых сессий не требует точности до секунды).
_LAST_USED_REFRESH_SECONDS: Final = 300

# bcrypt-хэш заведомо несуществующего кода — для выравнивания времени ответа
# (ревью PR #112): без него отказ «нет активного Stay / нет кода» отвечал бы
# заметно быстрее отказа «код не подошёл», выдавая занятость комнаты по времени
# ответа. Значение — хэш строки вне алфавита кодов, verify всегда False.
_TIMING_EQUALIZER_HASH: Final = "$2b$12$/KYwo08e1wAjlr4JXJaugeW4cLdBLjeZBqno/Hj/dYsDBe9In/2UG"


def normalize_access_code(raw: str) -> str:
    """Терпимая нормализация ввода гостя: регистр, пробелы, дефисы.

    `482 913` == `482-913` == `482913` (spec 0027 §1.2; регистр — наследие
    буквенного формата, цифрам безвреден). Валидацию по алфавиту не делаем:
    неверный код и так не пройдёт bcrypt-verify, а «почти угадал» гостю
    не сообщается.
    """
    return raw.upper().replace("-", "").replace(" ", "")


def format_access_code(code: str) -> str:
    """Код для показа человеку: `482913` → `482-913` (читабельность)."""
    return f"{code[:3]}-{code[3:]}"


def _generate_access_code() -> str:
    return "".join(secrets.choice(ACCESS_CODE_ALPHABET) for _ in range(ACCESS_CODE_LENGTH))


def _hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def new_access_code_hash() -> str:
    """bcrypt-хэш нового кода, plaintext которого никто не увидит: Stay из снимка PMS
    (spec 0058 §2.2) — листок печатают выпуском QR, код — перевыпуском."""
    return await _bcrypt_hash(_generate_access_code())


async def _bcrypt_hash(code: str) -> str:
    return (
        await run_hash(HashKind.BCRYPT, bcrypt.hashpw, code.encode(), bcrypt.gensalt())
    ).decode()


async def _bcrypt_verify(code: str, code_hash: str) -> bool:
    return await run_hash(HashKind.BCRYPT, bcrypt.checkpw, code.encode(), code_hash.encode())


async def check_in(
    data: StayCheckIn, *, acting_user: StaffActor | None = None
) -> StayCheckInResult:
    """Заселить гостя: Guest + Stay(`checked_in`) + код заселения одной транзакцией.

    Код возвращается в открытом виде РОВНО ОДИН РАЗ (в БД — bcrypt-хэш);
    выдача неотделима от заселения — «шаг нельзя забыть» (ADR-008 §3,
    уточнение spec 0027 §1.2). Комната с активным Stay — ERR-GUESTS-002:
    второе параллельное заселение отвергает partial unique индекс, а не
    гонка проверок.

    `acting_user` здесь и в остальных действиях персонала над Stay —
    сотрудник кабинета: строка журнала изменений той же транзакцией
    (spec 0041 §2.2). None — путь без личности (CLI): журнал не пишется.
    """
    code = _generate_access_code()
    code_hash = await _bcrypt_hash(code)
    try:
        async with session_scope() as session:
            stay = await open_stay(session, data, code_hash=code_hash)
            _record_stay_action(session, acting_user, stay, StaffAction.STAY_CHECKED_IN)
    except IntegrityError as error:
        if _ACTIVE_STAY_CONSTRAINT not in str(error):
            raise
        raise AppError(
            code=ERR_GUESTS_ROOM_OCCUPIED,
            message=f"Room {data.room_number!r} already has an active stay",
            status_code=409,
        ) from None
    logger.info("stay_checked_in", stay_id=str(stay.id), room_number=stay.room_number)
    return StayCheckInResult(stay=StayRead.model_validate(stay), access_code=code)


async def open_stay(
    session: AsyncSession,
    data: StayCheckIn,
    *,
    code_hash: str,
    source: StaySource = StaySource.MANUAL,
    booking_ref: str | None = None,
) -> Stay:
    """Guest + Stay(`checked_in`) + код + `stay.checked_in` в сессии вызывающего —
    единый путь заселения из кабинета, CLI и сверки со снимком PMS (spec 0058 §2.2,
    P-12). Журнал — забота вызывающего, как у `close_stay`.
    """
    guest = Guest(display_name=data.guest_display_name)
    session.add(guest)
    await session.flush()
    stay = Stay(
        guest_id=guest.id,
        room_number=data.room_number,
        status=StayStatus.CHECKED_IN,
        guests_count=data.guests_count,
        check_in_at=utc_now(),
        check_out_at=data.check_out_at,
        source=source,
        pms_booking_ref=booking_ref,
    )
    session.add(stay)
    await session.flush()
    session.add(StayAccessCode(stay_id=stay.id, code_hash=code_hash))
    await publish(session, StayCheckedIn(stay_id=stay.id, room_number=stay.room_number))
    return stay


async def reissue_access_code(stay_id: uuid.UUID, *, acting_user: StaffActor | None = None) -> str:
    """Перевыпустить код заселения: новый гасит старый, сессии живут (ADR-008 §3).

    Гаснут и все ссылки привязки Stay: код и QR напечатаны на одном листке, и
    перевыпуск — ответ на «гость потерял листок». Живой QR на потерянной бумаге
    обессмыслил бы перевыпуск (#354); новый QR кабинет выпускает следом.
    """
    code = _generate_access_code()
    code_hash = await _bcrypt_hash(code)
    try:
        async with session_scope() as session:
            stay = await _get_active_stay_or_raise(session, stay_id)
            now = utc_now()
            for active_code in await session.scalars(
                select(StayAccessCode).where(
                    StayAccessCode.stay_id == stay.id, StayAccessCode.revoked_at.is_(None)
                )
            ):
                active_code.revoked_at = now
            await _revoke_bind_links(session, stay.id, now)
            await session.flush()
            session.add(StayAccessCode(stay_id=stay.id, code_hash=code_hash))
            _record_stay_action(session, acting_user, stay, StaffAction.STAY_CODE_REISSUED)
    except IntegrityError as error:
        # Гонка двух одновременных перевыпусков (ревью PR #112): проигравший
        # налетает на partial unique активного кода. Повтор операции штатен —
        # выигравший код уже показан тому, кто успел первым.
        if "uq_stay_access_codes_active_stay" not in str(error):
            raise
        raise AppError(
            code=ERR_GUESTS_CODE_REISSUE_CONFLICT,
            message="Access code was reissued concurrently — retry to get a fresh code",
            status_code=409,
        ) from None
    logger.info("stay_code_reissued", stay_id=str(stay.id), room_number=stay.room_number)
    return code


async def check_out(stay_id: uuid.UUID, *, acting_user: StaffActor | None = None) -> StayRead:
    """Выезд: Stay → `checked_out`, код, ссылки привязки и все сессии гаснут
    (Q8, ADR-008 §4).

    Ранний выезд правит сам Stay — доступ следует автоматически; после выезда
    канал деградирует до неавторизованного, grace-периода нет.
    """
    async with session_scope() as session:
        stay = await _get_active_stay_or_raise(session, stay_id, for_update=True)
        await close_stay(session, stay, utc_now())
        _record_stay_action(session, acting_user, stay, StaffAction.STAY_CHECKED_OUT)
    logger.info("stay_checked_out", stay_id=str(stay.id), room_number=stay.room_number)
    return StayRead.model_validate(stay)


async def close_stay(session: AsyncSession, stay: Stay, now: datetime) -> None:
    """Закрыть Stay в сессии вызывающего: единый путь ручного выезда и автовыезда
    (spec 0043 §2.2, P-12). Строка уже захвачена `FOR UPDATE` вызывающим.

    Статус `checked_out`, срок не позже `now`, код, ссылки привязки и сессии
    гаснут, `stay.checked_out` — той же транзакцией (P-6). Журнал — забота
    вызывающего: у ручного выезда личность сотрудника, у автовыезда её нет.
    """
    stay.status = StayStatus.CHECKED_OUT
    stay.check_out_at = min(stay.check_out_at, now)
    for active_code in await session.scalars(
        select(StayAccessCode).where(
            StayAccessCode.stay_id == stay.id, StayAccessCode.revoked_at.is_(None)
        )
    ):
        active_code.revoked_at = now
    await _revoke_bind_links(session, stay.id, now)
    for active_session in await session.scalars(
        select(GuestSession).where(
            GuestSession.stay_id == stay.id, GuestSession.revoked_at.is_(None)
        )
    ):
        active_session.revoked_at = now
    await publish(session, StayCheckedOut(stay_id=stay.id, room_number=stay.room_number))


async def move_stay(
    stay_id: uuid.UUID, new_room_number: str, *, acting_user: StaffActor | None = None
) -> StayRead:
    """Переселение: Stay получает новую комнату, доступ гостя следует сам (spec 0033 §6).

    Код заселения и сессии продолжают жить — комната читается из Stay на каждом
    действии (`resolve_session`), отдельной операции с токенами нет (ADR-008 §3).
    Занятая комната — ERR-GUESTS-002: конфликт отвергает partial unique индекс
    активного Stay, а не гонка проверок (тот же приём, что в `check_in`).
    """
    try:
        async with session_scope() as session:
            stay = await _get_active_stay_or_raise(session, stay_id, for_update=True)
            old_room = stay.room_number
            stay.room_number = new_room_number
            await session.flush()
            _record_stay_action(
                session,
                acting_user,
                stay,
                StaffAction.STAY_MOVED,
                room_number=old_room,
                room_number_to=new_room_number,
            )
    except IntegrityError as error:
        if _ACTIVE_STAY_CONSTRAINT not in str(error):
            raise
        raise AppError(
            code=ERR_GUESTS_ROOM_OCCUPIED,
            message=f"Room {new_room_number!r} already has an active stay",
            status_code=409,
        ) from None
    logger.info("stay_moved", stay_id=str(stay.id), old_room=old_room, new_room=stay.room_number)
    return StayRead.model_validate(stay)


async def extend_stay(
    stay_id: uuid.UUID,
    check_out_at: datetime,
    *,
    nights: int | None = None,
    acting_user: StaffActor | None = None,
) -> StayRead:
    """Правка `check_out_at` (продление): доступ гостя следует автоматически.

    Просроченный, но не выписанный Stay продлевается так же — сессии и код
    оживают вместе с новым сроком (валидность производна от Stay, ADR-008 §3).
    Срок в прошлом — ERR-GUESTS-004: «продление в прошлое» — это выезд, для
    него есть `check_out`.

    `nights` — на сколько ночей продлили, для строки журнала; передаётся
    явно, а не вычисляется из разницы сроков: у просроченного Stay новый срок
    считается от сегодня, и разница врала бы (ревью PR #445).
    """
    stay = await _move_check_out(
        stay_id, check_out_at, StaffAction.STAY_EXTENDED, nights=nights, acting_user=acting_user
    )
    logger.info(
        "stay_extended",
        stay_id=str(stay.id),
        room_number=stay.room_number,
        check_out_at=stay.check_out_at.isoformat(),
    )
    return stay


async def set_checkout_time(
    stay_id: uuid.UUID, check_out_at: datetime, *, acting_user: StaffActor | None = None
) -> StayRead:
    """Поздний выезд и «Вернуть выезд в 12:00» — час в день выезда (spec 0060 §3).

    Тот же путь, что продление: блокировка против автовыезда, прошлое —
    ERR-GUESTS-004, нет активного Stay — ERR-GUESTS-001; отличается только
    строка журнала. Час и день считает кабинет — модулю пояс отеля не нужен.
    """
    stay = await _move_check_out(
        stay_id, check_out_at, StaffAction.STAY_CHECKOUT_TIME_CHANGED, acting_user=acting_user
    )
    logger.info(
        "stay_checkout_time_changed",
        stay_id=str(stay.id),
        room_number=stay.room_number,
        check_out_at=stay.check_out_at.isoformat(),
    )
    return stay


async def _move_check_out(
    stay_id: uuid.UUID,
    check_out_at: datetime,
    action: StaffAction,
    *,
    nights: int | None = None,
    acting_user: StaffActor | None,
) -> StayRead:
    """Новый срок активного Stay со строкой журнала `action` (P-12: один путь
    у продления и позднего выезда)."""
    if check_out_at <= utc_now():
        raise AppError(
            code=ERR_GUESTS_CHECK_OUT_IN_PAST,
            message="New check-out must be in the future — use check_out to close the stay",
            status_code=422,
        )
    async with session_scope() as session:
        stay = await _get_active_stay_or_raise(session, stay_id, for_update=True)
        if action is StaffAction.STAY_EXTENDED:
            extend_check_out(stay, check_out_at, utc_now())
        else:
            stay.check_out_at = check_out_at
        _record_stay_action(session, acting_user, stay, action, nights=nights)
    return StayRead.model_validate(stay)


def extend_check_out(stay: Stay, check_out_at: datetime, now: datetime) -> None:
    """Новый срок продления — общий у кабинета и сверки Opera (spec 0062 §3, P-12).

    Срок вырос — `extended_at`/`extended_from` запоминают, когда и с какого срока:
    по ним доска выездов узнаёт о продлении. Ранний выезд из Opera их не трогает;
    поздний выезд в тот же день (`set_checkout_time`) сюда не приходит вовсе.
    """
    if check_out_at > stay.check_out_at:
        stay.extended_at = now
        stay.extended_from = stay.check_out_at
    stay.check_out_at = check_out_at


async def get_active_stay(stay_id: uuid.UUID) -> StayRead | None:
    """Активный Stay по id — взгляд ПЕРСОНАЛА (карточка кабинета); None — нет.

    Как `find_active_stay`: без фильтра по сроку — просроченный Stay занимает
    комнату и обязан быть видимым для продления/выезда.
    """
    async with session_scope() as session:
        stay: Stay | None = await session.scalar(
            select(Stay).where(Stay.id == stay_id, Stay.status == StayStatus.CHECKED_IN)
        )
        return None if stay is None else StayRead.model_validate(stay)


async def find_active_stay(room_number: str) -> StayRead | None:
    """Stay комнаты в `checked_in` — ВЗГЛЯД ПЕРСОНАЛА (CLI/кабинет); None — нет.

    Намеренно БЕЗ фильтра по `check_out_at` (ревью PR #112): просроченный, но
    не выписанный Stay всё ещё занимает комнату (partial unique) — персонал
    обязан его видеть, чтобы оформить выезд или перевыпустить код. Гостевая
    привязка, наоборот, срок проверяет (`_find_bindable_stay`).
    """
    async with session_scope() as session:
        stay: Stay | None = await session.scalar(
            select(Stay).where(
                Stay.room_number == room_number, Stay.status == StayStatus.CHECKED_IN
            )
        )
        return None if stay is None else StayRead.model_validate(stay)


async def list_active_stays() -> list[StayRead]:
    """Все Stay тенанта в `checked_in` (CLI `--list`), по номеру комнаты.

    Просроченные не скрываются (см. `find_active_stay`): они занимают комнаты,
    CLI помечает их и подсказывает выезд.
    """
    async with session_scope() as session:
        stays = await session.scalars(
            select(Stay).where(Stay.status == StayStatus.CHECKED_IN).order_by(Stay.room_number)
        )
        return [StayRead.model_validate(stay) for stay in stays]


async def start_guest_session(data: GuestSessionStart) -> GuestSessionGrant | None:
    """Привязка канала к Stay тройкой тенант+комната+код (ADR-008 §3).

    Тенант — из контекста (P-4: чужой Stay недостижим на уровне СУБД). Любой
    невалидный исход (нет активного Stay, код не подошёл/погашен) — `None`
    без уточнения причины: гостю не сообщается, «почти угадал» ли он, а
    перечисление занятых комнат по разнице ответов невозможно. Rate-limit
    ввода кода — забота канала (spec 0027 §3.3), не домена.

    Код многоразовый в пределах Stay: каждая успешная привязка (второе
    устройство, повторный ввод) — своя `GuestIdentity` и своя сессия.

    bcrypt — между двумя транзакциями (#1765): первая читает Stay и хэш кода, проверка
    идёт без соединения базы, вторая пишет привязку, сверив, что Stay комнаты тот же
    и проверенный код не погашен (перевыпуск или выезд во время bcrypt — отказ
    `code_changed`). Отказы «нет Stay» и «код не тот» по-прежнему стоят одну
    транзакцию и один bcrypt — по времени не различаются.
    """
    code = normalize_access_code(data.code)
    token = secrets.token_urlsafe(32)
    async with session_scope() as session:
        stay = await _find_bindable_stay(session, data.room_number)
        active_code = None if stay is None else await _active_access_code(session, stay.id)
    # Выравнивание времени ответа: отказ без Stay не должен быть быстрее
    # отказа по неверному коду (см. _TIMING_EQUALIZER_HASH).
    code_hash = active_code.code_hash if active_code is not None else _TIMING_EQUALIZER_HASH
    matched = await _bcrypt_verify(code, code_hash)
    if stay is None:
        logger.warning("guest_code_rejected", room_number=data.room_number, reason="no_stay")
        return None
    if not matched or active_code is None:
        logger.warning("guest_code_rejected", room_number=data.room_number, reason="code_mismatch")
        return None
    async with session_scope() as session:
        # Код принадлежит одному Stay: тот же код — значит, и Stay комнаты тот же.
        current = await _find_bindable_stay(session, data.room_number)
        live_code = None if current is None else await _active_access_code(session, current.id)
        if current is None or live_code is None or live_code.id != active_code.id:
            logger.warning(
                "guest_code_rejected", room_number=data.room_number, reason="code_changed"
            )
            return None
        stay = current
        identity, guest_session = await _bind_identity_and_session(
            session,
            stay,
            identity_kind=data.identity_kind,
            identity_external_id=data.identity_external_id,
            consent_version=data.consent_version,
            token=token,
        )
    logger.info(
        "guest_session_started",
        stay_id=str(stay.id),
        guest_identity_id=str(identity.id),
        session_id=str(guest_session.id),
    )
    return GuestSessionGrant(
        session_token=token,
        stay_id=stay.id,
        guest_identity_id=identity.id,
        room_number=stay.room_number,
    )


async def count_stay_sessions(stay_id: uuid.UUID) -> int:
    """Число живых привязок Stay — индикатор «гость подключился» (spec 0033 §6).

    Считаются неотозванные сессии: карточка заселения поллит счётчик и красит
    индикатор, когда после показа QR появилась новая привязка.
    """
    async with session_scope() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(GuestSession)
            .where(GuestSession.stay_id == stay_id, GuestSession.revoked_at.is_(None))
        )
        return int(count or 0)


async def resolve_session(token: str) -> ActiveGuestSession | None:
    """Валидность сессии НА КАЖДОМ действии (ADR-008 §3): None — auth-only ответ.

    Проверяется всё разом: хэш найден, сессия не отозвана, её Stay в
    `checked_in` и срок не вышел. «Истёкшая сессия не может действовать»
    (DoD #79) выполняется конструктивно — иного пути к данным гостя нет.
    """
    async with session_scope() as session:
        row = (
            await session.execute(
                select(GuestSession, Stay)
                .join(Stay, GuestSession.stay_id == Stay.id)
                .where(GuestSession.token_hash == _hash_session_token(token))
            )
        ).one_or_none()
        if row is None:
            return None
        guest_session, stay = row
        now = utc_now()
        if (
            guest_session.revoked_at is not None
            or stay.status is not StayStatus.CHECKED_IN
            or now >= stay.check_out_at
        ):
            return None
        return _active_session(guest_session, stay, now)


async def resolve_identity_session(
    kind: GuestIdentityKind, external_id: str
) -> ActiveGuestSession | None:
    """Живая привязка идентичности канала, у которого нет токена (spec 0074 §2).

    Telegram опознаёт гостя по чату, а не по cookie: привязан чат, если у его
    идентичности есть сессия, живая по тем же правилам, что у `resolve_session`
    (не отозвана, Stay в `checked_in`, срок не вышел). Несколько живых (гость
    ввёл код дважды) — самая свежая. None — auth-only ответ.
    """
    async with session_scope() as session:
        now = utc_now()
        row = (
            await session.execute(
                select(GuestSession, Stay)
                .join(Stay, GuestSession.stay_id == Stay.id)
                .join(GuestIdentity, GuestSession.guest_identity_id == GuestIdentity.id)
                .where(
                    GuestIdentity.kind == kind,
                    GuestIdentity.external_id == external_id,
                    GuestSession.revoked_at.is_(None),
                    Stay.status == StayStatus.CHECKED_IN,
                    Stay.check_out_at > now,
                )
                .order_by(GuestSession.created_at.desc())
                .limit(1)
            )
        ).one_or_none()
        if row is None:
            return None
        guest_session, stay = row
        return _active_session(guest_session, stay, now)


def _active_session(guest_session: GuestSession, stay: Stay, now: datetime) -> ActiveGuestSession:
    """Живая сессия наружу; `last_used_at` — не чаще раза в несколько минут."""
    if (now - guest_session.last_used_at).total_seconds() > _LAST_USED_REFRESH_SECONDS:
        guest_session.last_used_at = now
    return ActiveGuestSession(
        session_id=guest_session.id,
        stay_id=stay.id,
        guest_identity_id=guest_session.guest_identity_id,
        room_number=stay.room_number,
        check_out_at=stay.check_out_at,
    )


async def _bind_identity_and_session(
    session: AsyncSession,
    stay: Stay,
    *,
    identity_kind: GuestIdentityKind,
    identity_external_id: str,
    consent_version: str,
    token: str,
) -> tuple[GuestIdentity, GuestSession]:
    """Единый путь создания идентичности и сессии для ОБОИХ способов привязки
    (код заселения и bind-ссылка, P-12): проверка права на Stay — забота
    вызывающего, здесь только рождение записей.

    Повторная привязка того же `external_id` (device уже привязывался) находит
    существующую идентичность; `guest_id` при этом не перевешивается — слияние
    и перенос идентичностей между гостями — отдельная задача (ADR-008 §3,
    «модель поддерживает, автоматика — не сейчас»).
    """
    identity = await session.scalar(
        select(GuestIdentity).where(
            GuestIdentity.kind == identity_kind,
            GuestIdentity.external_id == identity_external_id,
        )
    )
    if identity is None:
        identity = GuestIdentity(
            guest_id=stay.guest_id,
            kind=identity_kind,
            external_id=identity_external_id,
        )
        session.add(identity)
        await session.flush()
    consent_at = utc_now()
    guest_session = GuestSession(
        stay_id=stay.id,
        guest_identity_id=identity.id,
        token_hash=_hash_session_token(token),
        consent_at=consent_at,
        consent_version=consent_version,
    )
    session.add(guest_session)
    # Доказательство согласия переживает сессию и Stay (spec 0032 §6) — той же
    # транзакцией: привязки без записи о согласии не бывает.
    session.add(
        stay_consent_record(
            stay,
            channel=identity_kind.value,
            consent_version=consent_version,
            consent_at=consent_at,
        )
    )
    await session.flush()
    return identity, guest_session


async def _revoke_bind_links(session: AsyncSession, stay_id: uuid.UUID, now: datetime) -> None:
    """Погасить все живые ссылки привязки Stay (перевыпуск кода, выезд)."""
    for link in await session.scalars(
        select(StayBindLink).where(
            StayBindLink.stay_id == stay_id, StayBindLink.revoked_at.is_(None)
        )
    ):
        link.revoked_at = now


async def _active_access_code(session: AsyncSession, stay_id: uuid.UUID) -> StayAccessCode | None:
    """Непогашенный код заселения Stay (partial unique — не больше одного)."""
    code: StayAccessCode | None = await session.scalar(
        select(StayAccessCode).where(
            StayAccessCode.stay_id == stay_id, StayAccessCode.revoked_at.is_(None)
        )
    )
    return code


async def _find_bindable_stay(session: AsyncSession, room_number: str) -> Stay | None:
    """Stay, к которому МОЖНО привязаться (гостевой путь): срок не вышел."""
    stay: Stay | None = await session.scalar(
        select(Stay).where(
            Stay.room_number == room_number,
            Stay.status == StayStatus.CHECKED_IN,
            Stay.check_out_at > utc_now(),
        )
    )
    return stay


def _record_stay_action(
    session: AsyncSession,
    actor: StaffActor | None,
    stay: Stay,
    action: StaffAction,
    *,
    room_number: str | None = None,
    room_number_to: str | None = None,
    nights: int | None = None,
) -> None:
    """Строка журнала изменений о Stay — только с личностью (spec 0041 §2.2).

    Снапшот — комната (у переселения — откуда и куда) и ночи продления; имени
    гостя в журнале нет по построению (§2.1)."""
    if actor is None:
        return
    record_staff_action(
        session,
        actor,
        StaffActionRecord(
            action=action,
            stay_id=stay.id,
            room_number=room_number or stay.room_number,
            room_number_to=room_number_to,
            nights=nights,
        ),
    )


async def _get_active_stay_or_raise(
    session: AsyncSession, stay_id: uuid.UUID, *, for_update: bool = False
) -> Stay:
    """Активный Stay для действия персонала; ERR-GUESTS-001, если его нет.

    `for_update` — у выезда, продления и переселения: против гонки с
    автовыездом (spec 0043 §2.2). Без блокировки «Продлить» в секунду
    автовыезда прочитало бы `checked_in`, дождалось бы коммита джобы и записало
    бы новый срок закрытому Stay, ответив сотруднику «продлено»; с ней второй
    ждёт первого и перечитывает строку — проигравший сотрудник получает честный
    ERR-GUESTS-001. Перевыпуск кода блокировку не берёт: гонку двух перевыпусков
    разводит partial unique активного кода (ERR-GUESTS-003), а под блокировкой
    второй молча погасил бы код, уже показанный первому.
    """
    query = select(Stay).where(Stay.id == stay_id, Stay.status == StayStatus.CHECKED_IN)
    stay = await session.scalar(query.with_for_update() if for_update else query)
    if stay is None:
        raise AppError(
            code=ERR_GUESTS_STAY_NOT_FOUND,
            message=f"Active stay {stay_id} does not exist",
            status_code=404,
        )
    return stay


# Публичный тип для канала (spec 0027): web создаёт идентичности этого kind.
WEB_IDENTITY_KIND: Final = GuestIdentityKind.WEB
