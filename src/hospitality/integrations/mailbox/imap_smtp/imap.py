"""IMAP ящика отеля — только то, что адаптеру нужно, и только чтение входящих (#1523).

Синхронный `imaplib` стандартной библиотеки; адаптер зовёт эти функции в потоке
(`asyncio.to_thread`). Каждый вызов — своё соединение: TLS сразу (`ssl`) или после STARTTLS,
вход, работа, выход. Таймаут — на каждую операцию сокета.

Ящик не меняется чтением: «Входящие» открываются `EXAMINE` (только чтение), письмо
скачивается `BODY.PEEK[]` — без флага «прочитано»; команд STORE, COPY, MOVE, EXPUNGE и DELETE
здесь нет. Пишет адаптер в ящик одно — своё отправленное письмо в «Отправленные»
(`append_sent`), и то только если сервер не делает этого сам (`save_to_sent`).

Курсор — `«UIDVALIDITY»:«последний отданный UID»`: UID писем растут в порядке прихода, смена
UIDVALIDITY (ящик пересоздали) или UID из будущего — курсор не наш (`UnknownCursorError`).

Читаются письма, пришедшие с даты ящика `read_since` (`SEARCH … SINCE`): история «Входящих»,
накопленная до подключения, в раздел не идёт. Пачка ограничена и числом писем, и их общим
размером (`MAX_BATCH_BYTES`): он известен до скачивания, а пачка целиком лежит в памяти воркера.
"""

from __future__ import annotations

import base64
import imaplib
import re
import socket
import ssl
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Final

from hospitality.integrations.mailbox.imap_smtp.accounts import MailboxCredentials
from hospitality.integrations.mailbox.imap_smtp.letters import MAX_LETTER_BYTES
from hospitality.shared.ports.mailbox import UnknownCursorError

INBOX: Final = "INBOX"
MAX_BATCH_BYTES: Final = MAX_LETTER_BYTES
# Имена «Отправленных», если сервер не пометил папку флагом \Sent (RFC 6154).
_SENT_NAMES: Final = (
    "Sent",
    "Sent Items",
    "Sent Messages",
    "Sent Mail",
    "INBOX.Sent",
    "INBOX/Sent",
    "Отправленные",
    "INBOX.Отправленные",
)
_LIST_LINE: Final = re.compile(rb'^\((?P<flags>[^)]*)\) (?:"(?:[^"\\]|\\.)*"|NIL) (?P<name>.+)$')
_META: Final = re.compile(
    rb'UID (?P<uid>\d+)|INTERNALDATE "(?P<date>[^"]+)"|RFC822\.SIZE (?P<size>\d+)'
)
_MONTHS: Final = {
    name: number
    for number, name in enumerate(
        ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), 1
    )
}


class MailboxAccessError(Exception):
    """Ящик не ответил или не пустил. `reason` — класс причины без адреса и пароля:
    `unreachable`, `timeout`, `tls`, `auth`, `protocol`, `sent_folder`, `not_configured`,
    `secret`, `paused`."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Cursor:
    uidvalidity: int
    last_uid: int

    def __str__(self) -> str:
        return f"{self.uidvalidity}:{self.last_uid}"


def parse_cursor(value: str | None) -> Cursor | None:
    """Курсор, который выдавал адаптер; чужой — `UnknownCursorError` до сети."""
    if value is None:
        return None
    validity, colon, last = value.partition(":")
    if not colon or not validity.isdigit() or not last.isdigit():
        raise UnknownCursorError("cursor was not issued by the IMAP adapter")
    return Cursor(int(validity), int(last))


@dataclass(frozen=True)
class RawLetter:
    """Письмо, как его отдал сервер: UID, время прихода, байты (у большого — заголовки)."""

    uid: int
    received_at: datetime
    data: bytes
    too_large: bool


@dataclass(frozen=True)
class InboxProbe:
    """Проба ящика: писем во «Входящих», из них с даты ящика, папка «Отправленные»."""

    letters: int
    fresh: int
    sent_folder: str | None


@dataclass(frozen=True)
class InboxBatch:
    letters: tuple[RawLetter, ...]
    cursor: Cursor


def imap_utf7(name: str) -> str:
    """Имя папки в «модифицированном UTF-7» IMAP (RFC 3501 §5.1.3)."""
    out: list[str] = []
    pending: list[str] = []

    def flush() -> None:
        if pending:
            raw = "".join(pending).encode("utf-16-be")
            out.append("&" + base64.b64encode(raw).decode().rstrip("=").replace("/", ",") + "-")
            pending.clear()

    for char in name:
        if 0x20 <= ord(char) <= 0x7E:
            flush()
            out.append("&-" if char == "&" else char)
        else:
            pending.append(char)
    flush()
    return "".join(out)


def imap_utf7_decode(wire: str) -> str:
    """Обратно — для показа имени папки суперадмину."""

    def decode(match: re.Match[str]) -> str:
        body = match.group(1)
        if not body:
            return "&"
        padded = body.replace(",", "/") + "=" * (-len(body) % 4)
        return base64.b64decode(padded).decode("utf-16-be")

    return re.sub(r"&([A-Za-z0-9+,]*)-", decode, wire)


def _quoted(wire: str) -> str:
    return '"' + wire.replace("\\", "\\\\").replace('"', '\\"') + '"'


@contextmanager
def session(
    account: MailboxCredentials, context: ssl.SSLContext, timeout: float
) -> Iterator[imaplib.IMAP4]:
    """Соединение с IMAP ящика; сбой — `MailboxAccessError` с классом причины."""
    server = account.settings.imap
    connection: imaplib.IMAP4 | None = None
    try:
        if server.security == "ssl":
            connection = imaplib.IMAP4_SSL(
                server.host, server.port, ssl_context=context, timeout=timeout
            )
        else:
            connection = imaplib.IMAP4(server.host, server.port, timeout=timeout)
            try:
                connection.starttls(ssl_context=context)
            except imaplib.IMAP4.abort:
                raise
            except imaplib.IMAP4.error:
                raise MailboxAccessError("tls") from None  # сервер не умеет STARTTLS
        try:
            connection.login(account.settings.username, account.password)
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error:
            raise MailboxAccessError("auth") from None
        yield connection
    except MailboxAccessError:
        raise
    except UnknownCursorError:
        raise
    except Exception as error:
        raise MailboxAccessError(failure_reason(error)) from None
    finally:
        if connection is not None:
            _logout(connection)


def failure_reason(error: BaseException) -> str:
    """Класс причины сбоя сети или протокола — без текста сервера."""
    if isinstance(error, TimeoutError | socket.timeout):
        return "timeout"
    if isinstance(error, ssl.SSLError | ssl.CertificateError):
        return "tls"
    if isinstance(error, imaplib.IMAP4.abort | ConnectionError | socket.gaierror):
        return "unreachable"
    if isinstance(error, OSError):
        return "unreachable"
    return "protocol"


def _logout(connection: imaplib.IMAP4) -> None:
    # Работа уже сделана или уже не удалась: сбой выхода её исход не меняет.
    with suppress(Exception):
        connection.logout()
        return
    with suppress(Exception):
        connection.shutdown()


def _ok(answer: tuple[str, Sequence[object]]) -> list[object]:
    status, data = answer
    if status != "OK":
        raise MailboxAccessError("protocol")
    return list(data)


def read_inbox(
    account: MailboxCredentials,
    cursor: Cursor | None,
    *,
    batch_size: int,
    context: ssl.SSLContext,
    timeout: float,
) -> InboxBatch:
    """Письма «Входящих» после курсора по возрастанию UID — не больше `batch_size` писем
    и `MAX_BATCH_BYTES` байтов, но хотя бы одно; остальные — следующей пачкой."""
    with session(account, context, timeout) as imap:
        _ok(imap.select(INBOX, readonly=True))
        validity = _code_number(imap, "UIDVALIDITY")
        if validity is None:
            raise MailboxAccessError("protocol")
        uid_next = _code_number(imap, "UIDNEXT")
        last = 0
        if cursor is not None:
            stale = cursor.uidvalidity != validity
            future = uid_next is not None and cursor.last_uid >= uid_next
            if stale or future:
                raise UnknownCursorError("cursor does not match this mailbox")
            last = cursor.last_uid
        found = _ok(imap.uid("SEARCH", f"UID {last + 1}:* {_since(account)}"))
        uids = sorted(int(item) for item in _words(found) if int(item) > last)[:batch_size]
        metas = _fitting(_meta(imap, uids))
        letters = tuple(_letter(imap, uid, meta) for uid, meta in metas.items())
        return InboxBatch(letters, Cursor(validity, max(metas, default=last)))


def _since(account: MailboxCredentials) -> str:
    since = account.settings.read_since
    if since is None:  # у заведённого ящика дата есть всегда (`save_account`)
        raise MailboxAccessError("not_configured")
    return f"SINCE {imap_day(since)}"


def imap_day(day: date) -> str:
    """Дата для SEARCH — `23-Dec-2026`; месяц — по-английски всегда."""
    return f"{day.day}-{list(_MONTHS)[day.month - 1]}-{day.year}"


def _fitting(metas: dict[int, tuple[datetime, int]]) -> dict[int, tuple[datetime, int]]:
    taken: dict[int, tuple[datetime, int]] = {}
    total = 0
    for uid, meta in metas.items():
        total += meta[1]
        if taken and total > MAX_BATCH_BYTES:
            break
        taken[uid] = meta
    return taken


def _code_number(imap: imaplib.IMAP4, code: str) -> int | None:
    _, values = imap.response(code)
    value = values[0] if values else None
    return int(value) if isinstance(value, bytes) and value.isdigit() else None


def _words(data: list[object]) -> list[bytes]:
    return [word for item in data if isinstance(item, bytes) for word in item.split()]


def _meta(imap: imaplib.IMAP4, uids: list[int]) -> dict[int, tuple[datetime, int]]:
    if not uids:
        return {}
    data = _ok(imap.uid("FETCH", ",".join(map(str, uids)), "(UID INTERNALDATE RFC822.SIZE)"))
    found: dict[int, tuple[datetime, int]] = {}
    for item in data:
        line = item[0] if isinstance(item, tuple) else item
        if not isinstance(line, bytes):
            continue
        fields = {
            key: value
            for match in _META.finditer(line)
            for key, value in match.groupdict().items()
            if value is not None
        }
        if {"uid", "date", "size"} <= fields.keys():
            found[int(fields["uid"])] = (internal_date(fields["date"]), int(fields["size"]))
    if set(found) != set(uids):
        raise MailboxAccessError("protocol")
    return dict(sorted(found.items()))


def _letter(imap: imaplib.IMAP4, uid: int, meta: tuple[datetime, int]) -> RawLetter:
    received_at, size = meta
    too_large = size > MAX_LETTER_BYTES
    part = "BODY.PEEK[HEADER]" if too_large else "BODY.PEEK[]"
    data = _ok(imap.uid("FETCH", str(uid), f"({part})"))
    body = next((item[1] for item in data if isinstance(item, tuple)), None)
    if not isinstance(body, bytes):
        raise MailboxAccessError("protocol")
    return RawLetter(uid=uid, received_at=received_at, data=body, too_large=too_large)


def internal_date(value: bytes) -> datetime:
    """INTERNALDATE `"18-Dec-2026 09:01:00 +0500"` — в UTC; месяц — по-английски всегда."""
    day, month, rest = value.decode("ascii").strip().split("-", 2)
    clock, zone = rest[5:].split()
    hours, minutes, seconds = (int(part) for part in clock.split(":"))
    sign = -1 if zone.startswith("-") else 1
    offset = timedelta(hours=int(zone[1:3]), minutes=int(zone[3:5])) * sign
    local = datetime(
        int(rest[:4]), _MONTHS[month], int(day), hours, minutes, seconds, tzinfo=timezone(offset)
    )
    return local.astimezone(UTC)


def sent_folder(imap: imaplib.IMAP4, configured: str | None) -> str | None:
    """Имя «Отправленных» на проводе: заданное суперадмином, помеченное `\\Sent` или по имени."""
    if configured:
        return imap_utf7(configured)
    names: list[tuple[str, bool]] = []
    for item in _ok(imap.list()):
        line = item[0] if isinstance(item, tuple) else item
        match = _LIST_LINE.match(line) if isinstance(line, bytes) else None
        if match is None:
            continue
        name = match.group("name").decode("ascii", "replace").strip('"')
        names.append((name, b"\\sent" in match.group("flags").lower()))
    flagged = [name for name, is_sent in names if is_sent]
    if flagged:
        return flagged[0]
    wire_names = {name for name, _ in names}
    return next((imap_utf7(name) for name in _SENT_NAMES if imap_utf7(name) in wire_names), None)


def _select_sent(imap: imaplib.IMAP4, configured: str | None, *, readonly: bool) -> str:
    folder = sent_folder(imap, configured)
    if folder is None:
        raise MailboxAccessError("sent_folder")
    if readonly:
        status, _ = imap.select(_quoted(folder), readonly=True)
        if status != "OK":
            raise MailboxAccessError("sent_folder")
    return folder


def find_sent(
    account: MailboxCredentials, message_id: str, *, context: ssl.SSLContext, timeout: float
) -> bool:
    """Есть ли в «Отправленных» письмо с этим `Message-ID`; папки нет — `MailboxAccessError`."""
    with session(account, context, timeout) as imap:
        _select_sent(imap, account.settings.sent_folder, readonly=True)
        found = _ok(imap.uid("SEARCH", "HEADER", "Message-ID", _quoted(message_id)))
        return bool(_words(found))


def append_sent(
    account: MailboxCredentials,
    raw: bytes,
    when: datetime,
    *,
    context: ssl.SSLContext,
    timeout: float,
) -> None:
    """Положить отправленное письмо в «Отправленные» с флагом «прочитано»."""
    with session(account, context, timeout) as imap:
        folder = _select_sent(imap, account.settings.sent_folder, readonly=False)
        _ok(imap.append(_quoted(folder), "(\\Seen)", imaplib.Time2Internaldate(when), raw))


def probe(account: MailboxCredentials, *, context: ssl.SSLContext, timeout: float) -> InboxProbe:
    """Вход и счёт писем без их чтения — для `check()` и команды суперадмина."""
    with session(account, context, timeout) as imap:
        data = _ok(imap.select(INBOX, readonly=True))
        count = int(data[0]) if data and isinstance(data[0], bytes) and data[0].isdigit() else 0
        fresh = len(_words(_ok(imap.uid("SEARCH", _since(account)))))
        return InboxProbe(count, fresh, sent_folder(imap, account.settings.sent_folder))
