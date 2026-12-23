"""Адаптер `imap_smtp` порта почтового ящика отдела (spec 0100 §3, ADR-030 п. 3, #1523).

Годится любой почтовой системе с IMAP и SMTP. Сервер, логин и пароль ящика — строка
`mailbox_accounts` отеля (`accounts.py`); ящика там нет — `not_configured`: чтение падает
`MailboxUnavailableError`, отправка — `failed`, и через `mailbox_silence_minutes` раздел
показывает плашку «Почта не читается», а команда получает алерт (ERR-SALES-051).

- **Чтение** (`imap.py`) — «Входящие» только на чтение, пачка по UID после курсора; письмо —
  `letters.parse_letter`. Содержимое письма пачку не останавливает: не разобралось целиком —
  приходит по заголовкам с пометкой, не разобралось и так или без годного отправителя —
  пропускается (ERR-MAILBOX-003), в ящике отеля оно остаётся. Курсор идёт дальше в любом случае.
- **Отправка.** Сначала — нет ли в «Отправленных» письма с нашим `Message-ID` (повтор тем же
  ключом второго письма не шлёт); «Отправленные» не прочитать — `failed`, письма нет. Затем
  SMTP (`smtp.py`): принято — `sent` и копия в «Отправленные» (`save_to_sent`); отказ —
  `failed`; обрыв после передачи — поиск в «Отправленных»: нашёл — `sent`, нет — `unknown`.
- **Пауза после сбоев** (P-8, FOUNDATION §8 правило 2): `FAILURES_BEFORE_PAUSE` сбоев связи или
  входа подряд — ящик на паузе, адаптер его не трогает: чтение — `paused`, отправка — `failed`.
  IMAP и SMTP считаются порознь: удачное чтение не прощает сбоев отправки. Пауза SMTP держит
  отправку, пауза IMAP — и чтение, и отправку (без «Отправленных» письмо не уходит).
  Пауза растёт вдвое до `MAX_PAUSE`; удача её снимает. Так неверный пароль не выбивает
  блокировку ящика у почтового сервера отеля за частые попытки входа (ERR-MAILBOX-002).
- **Health** — `check()`: каждый заведённый ящик пускает по IMAP и не стоит на паузе.

Память паузы — у каждого процесса своя (приложение и воркер считают сбои порознь).
"""

from __future__ import annotations

import asyncio
import ssl
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, Literal, ParamSpec, TypeVar

from hospitality.integrations.mailbox.imap_smtp import imap, smtp
from hospitality.integrations.mailbox.imap_smtp.accounts import (
    MailboxCredentials,
    accounts_by_tenant,
    load_account,
)
from hospitality.integrations.mailbox.imap_smtp.imap import (
    Cursor,
    InboxProbe,
    MailboxAccessError,
    RawLetter,
    parse_cursor,
)
from hospitality.integrations.mailbox.imap_smtp.letters import (
    TOO_LARGE_TEXT,
    UNREADABLE_TEXT,
    build_letter,
    letter_by_headers,
    parse_letter,
)
from hospitality.shared.db import utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.mailbox import (
    IncomingMail,
    MailBatch,
    MailboxUnavailableError,
    OutgoingMail,
    SendOutcome,
    SentMail,
    build_message_id,
    normalize_address,
)

logger = get_logger(module=__name__)

# Коды каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_MAILBOX_UNAVAILABLE: Final = "ERR-MAILBOX-001"
ERR_MAILBOX_PAUSED: Final = "ERR-MAILBOX-002"
ERR_MAILBOX_LETTER_SKIPPED: Final = "ERR-MAILBOX-003"

DEFAULT_TIMEOUT_SECONDS: Final = 30.0
DEFAULT_BATCH_SIZE: Final = 25
FAILURES_BEFORE_PAUSE: Final = 3
FIRST_PAUSE: Final = timedelta(minutes=15)
MAX_PAUSE: Final = timedelta(hours=2)
# Причины, которые паузу не копят: сеть тут ни при чём, повтор чаще вреда не делает.
_NO_PAUSE: Final = frozenset({"not_configured", "secret", "sent_folder", "paused"})

type _Box = tuple[uuid.UUID, str]
type _Protocol = Literal["imap", "smtp"]
type _Link = tuple[_Box, _Protocol]
_P = ParamSpec("_P")
_R = TypeVar("_R")


@dataclass
class _Health:
    failures: int = 0
    paused_until: float = 0.0
    pause_seconds: float = 0.0


class ImapSmtpMailboxAdapter:
    backend = "imap_smtp"

    def __init__(
        self,
        *,
        ssl_context: ssl.SSLContext | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        batch_size: int = DEFAULT_BATCH_SIZE,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if batch_size < 1 or timeout <= 0:
            raise ValueError("batch_size and timeout must be positive")
        self._context = ssl_context or ssl.create_default_context()
        self._timeout = timeout
        self._batch_size = batch_size
        self._clock = clock
        self._health: dict[_Link, _Health] = {}

    async def fetch_messages(
        self, tenant_id: uuid.UUID, mailbox: str, *, cursor: str | None
    ) -> MailBatch:
        position = parse_cursor(cursor)
        box = (tenant_id, normalize_address(mailbox))
        try:
            account = await self._ready(box, "fetch")
            letters, after = await self._call(box, "fetch", self._read, account, position)
        except MailboxAccessError as failure:
            raise MailboxUnavailableError(failure.reason) from None
        return MailBatch(messages=letters, cursor=str(after))

    async def send_message(
        self, tenant_id: uuid.UUID, mailbox: str, message: OutgoingMail, *, idempotency_key: str
    ) -> SentMail:
        message_id = build_message_id(idempotency_key, mailbox)
        box = (tenant_id, normalize_address(mailbox))
        try:
            account = await self._ready(box, "send", protocols=("imap", "smtp"))
            if await self._found(box, account, message_id):
                return SentMail(message_id=message_id, outcome=SendOutcome.SENT, sent_at=utc_now())
            now = utc_now()
            raw = build_letter(account.settings.address, message_id, message, now)
            recipients = (*message.to_addresses, *message.cc_addresses)
            outcome = await self._call(box, "send", self._transmit, account, recipients, raw)
        except MailboxAccessError:
            return SentMail(message_id=message_id, outcome=SendOutcome.FAILED)
        if outcome is smtp.Transmission.REFUSED:
            logger.warning("mailbox.send_refused", error_code=ERR_MAILBOX_UNAVAILABLE)
            return SentMail(message_id=message_id, outcome=SendOutcome.FAILED)
        if outcome is smtp.Transmission.ACCEPTED:
            if account.settings.save_to_sent:
                await self._keep_copy(box, account, raw, now)
            return SentMail(message_id=message_id, outcome=SendOutcome.SENT, sent_at=now)
        logger.warning("mailbox.send_broken", error_code=ERR_MAILBOX_UNAVAILABLE)
        try:
            found = await self._found(box, account, message_id)
        except MailboxAccessError:
            found = False
        if found:
            return SentMail(message_id=message_id, outcome=SendOutcome.SENT, sent_at=utc_now())
        return SentMail(message_id=message_id, outcome=SendOutcome.UNKNOWN)

    async def check(self) -> bool:
        healthy = True
        for tenant_id, addresses in (await accounts_by_tenant()).items():
            for address in addresses:
                box = (tenant_id, address)
                try:
                    account = await self._ready(box, "check", protocols=("imap", "smtp"))
                    await self._call(box, "check", self._probe, account)
                except MailboxAccessError:
                    healthy = False
        return healthy

    # --- Ящик и его здоровье ---------------------------------------------

    async def _ready(
        self, box: _Box, operation: str, *, protocols: tuple[_Protocol, ...] = ("imap",)
    ) -> MailboxCredentials:
        """Ящик с паролем, если он заведён и не на паузе; иначе — `MailboxAccessError`."""
        for protocol in protocols:
            health = self._health.get((box, protocol))
            if health is not None and health.paused_until > self._clock():
                raise MailboxAccessError("paused")
        try:
            account = await load_account(*box)
        except AppError:
            # Ключ шифрования не подходит (ERR-FILES-005 уже в логе): пароля нет.
            self._log_failure(operation, "secret")
            raise MailboxAccessError("secret") from None
        if account is None:
            self._log_failure(operation, "not_configured")
            raise MailboxAccessError("not_configured")
        return account

    async def _call(
        self, box: _Box, operation: str, func: Callable[_P, _R], *args: _P.args, **kwargs: _P.kwargs
    ) -> _R:
        """Синхронную работу с сервером — в поток; сбой связи копит паузу протокола ящика."""
        link: _Link = (box, "smtp" if operation == "send" else "imap")
        try:
            result = await asyncio.to_thread(func, *args, **kwargs)
        except MailboxAccessError as failure:
            self._log_failure(operation, failure.reason)
            if failure.reason not in _NO_PAUSE:
                self._count_failure(link)
            raise
        self._health.pop(link, None)
        return result

    def _count_failure(self, link: _Link) -> None:
        health = self._health.setdefault(link, _Health())
        health.failures += 1
        if health.failures < FAILURES_BEFORE_PAUSE:
            return
        first, ceiling = FIRST_PAUSE.total_seconds(), MAX_PAUSE.total_seconds()
        health.pause_seconds = min(health.pause_seconds * 2 or first, ceiling)
        health.paused_until = self._clock() + health.pause_seconds
        logger.warning(
            "mailbox.paused",
            error_code=ERR_MAILBOX_PAUSED,
            protocol=link[1],
            failures=health.failures,
            pause_minutes=int(health.pause_seconds // 60),
        )

    def _log_failure(self, operation: str, reason: str) -> None:
        logger.warning(
            "mailbox.unavailable",
            error_code=ERR_MAILBOX_UNAVAILABLE,
            operation=operation,
            reason=reason,
        )

    # --- Работа в потоке ----------------------------------------------------

    def _read(
        self, account: MailboxCredentials, position: Cursor | None
    ) -> tuple[tuple[IncomingMail, ...], Cursor]:
        batch = imap.read_inbox(
            account,
            position,
            batch_size=self._batch_size,
            context=self._context,
            timeout=self._timeout,
        )
        letters: list[IncomingMail] = []
        for raw in batch.letters:
            mail = _parsed(raw)
            if mail is None:
                logger.warning(
                    "mailbox.letter_skipped", error_code=ERR_MAILBOX_LETTER_SKIPPED, uid=raw.uid
                )
                continue
            letters.append(mail)
        return tuple(letters), batch.cursor

    def _transmit(
        self, account: MailboxCredentials, recipients: tuple[str, ...], raw: bytes
    ) -> smtp.Transmission:
        return smtp.transmit(account, recipients, raw, context=self._context, timeout=self._timeout)

    def _probe(self, account: MailboxCredentials) -> InboxProbe:
        return imap.probe(account, context=self._context, timeout=self._timeout)

    async def _found(self, box: _Box, account: MailboxCredentials, message_id: str) -> bool:
        return await self._call(
            box,
            "find_sent",
            imap.find_sent,
            account,
            message_id,
            context=self._context,
            timeout=self._timeout,
        )

    async def _keep_copy(
        self, box: _Box, account: MailboxCredentials, raw: bytes, when: datetime
    ) -> None:
        """Копия в «Отправленные»; не легла — письмо всё равно ушло, это предупреждение."""
        try:
            await self._call(
                box,
                "append_sent",
                imap.append_sent,
                account,
                raw,
                when,
                context=self._context,
                timeout=self._timeout,
            )
        except MailboxAccessError:
            logger.warning("mailbox.sent_copy_missing", error_code=ERR_MAILBOX_UNAVAILABLE)


def _parsed(raw: RawLetter) -> IncomingMail | None:
    """Письмо из байтов. Его пишет посторонний, поэтому сбой разбора — любой: письмо приходит
    по заголовкам с пометкой, а не разобрались и они — `None`; пачка читается дальше."""
    try:
        if raw.too_large:
            return letter_by_headers(raw.data, raw.received_at, TOO_LARGE_TEXT)
        return parse_letter(raw.data, raw.received_at)
    except Exception as error:
        logger.warning(
            "mailbox.letter_unreadable",
            error_code=ERR_MAILBOX_LETTER_SKIPPED,
            uid=raw.uid,
            error=type(error).__name__,
        )
    try:
        return letter_by_headers(raw.data, raw.received_at, UNREADABLE_TEXT)
    except Exception:
        return None  # пропуск письма запишет вызывающий
