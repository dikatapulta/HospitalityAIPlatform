"""SMTP ящика отеля: передать письмо и честно сказать, чем кончилось (spec 0100 §3, #1523).

Синхронный `smtplib`; адаптер зовёт `transmit` в потоке. Команды идут по одной, а не одним
`sendmail`, — так видно, где оборвалось:

- до конца передачи письма (соединение, TLS, вход, MAIL, RCPT, DATA, сами байты) — письма
  у сервера нет: сбой связи — `MailboxAccessError`, отказ сервера — `REFUSED`;
- после последней точки ответа не пришло — сервер мог письмо принять: `BROKEN`, дальше
  адаптер ищет его в «Отправленных»;
- 250 — `ACCEPTED`.

Отказ хоть одному получателю — отказ всему письму: половина получателей с письмом и половина
без — хуже, чем «не отправлено» с кнопкой «Отправить снова».
"""

from __future__ import annotations

import enum
import re
import smtplib
import ssl
from contextlib import suppress
from typing import Final

from hospitality.integrations.mailbox.imap_smtp.accounts import MailboxCredentials
from hospitality.integrations.mailbox.imap_smtp.imap import MailboxAccessError, failure_reason

_LEADING_DOT: Final = re.compile(rb"(?m)^\.")
_ACCEPTED_RECIPIENT: Final = frozenset({250, 251})


class Transmission(enum.StrEnum):
    ACCEPTED = "accepted"
    REFUSED = "refused"
    BROKEN = "broken"


def transmit(
    account: MailboxCredentials,
    recipients: tuple[str, ...],
    raw: bytes,
    *,
    context: ssl.SSLContext,
    timeout: float,
) -> Transmission:
    """Передать письмо серверу SMTP ящика от адреса ящика всем `recipients`."""
    connection = _connect(account, context, timeout)
    try:
        if not _hand_over(connection, account.settings.address, recipients, raw):
            return Transmission.REFUSED
        try:
            code, _ = connection.getreply()
        except Exception:
            # Обрыв после последней точки: сервер мог письмо принять — исход ищет адаптер.
            return Transmission.BROKEN
        if code == 250:
            return Transmission.ACCEPTED
        # 4xx и 5xx — сервер письмо не принял; ответ, который не прочесть, — как обрыв.
        return Transmission.REFUSED if 400 <= code < 600 else Transmission.BROKEN
    except smtplib.SMTPResponseException:
        return Transmission.REFUSED
    except Exception as error:
        raise MailboxAccessError(failure_reason(error)) from None
    finally:
        _quit(connection)


def _hand_over(
    connection: smtplib.SMTP, sender: str, recipients: tuple[str, ...], raw: bytes
) -> bool:
    """Конверт и байты письма до последней точки; `False` — сервер отказал раньше."""
    if connection.mail(sender)[0] != 250:
        return False
    for recipient in recipients:
        if connection.rcpt(recipient)[0] not in _ACCEPTED_RECIPIENT:
            return False
    if connection.docmd("DATA")[0] != 354:
        return False
    connection.send(_data(raw))
    return True


def login(account: MailboxCredentials, *, context: ssl.SSLContext, timeout: float) -> None:
    """Войти и выйти — проба команды суперадмина; письмо не шлётся."""
    _quit(_connect(account, context, timeout))


def _connect(account: MailboxCredentials, context: ssl.SSLContext, timeout: float) -> smtplib.SMTP:
    server = account.settings.smtp
    connection: smtplib.SMTP | None = None
    try:
        if server.security == "ssl":
            connection = smtplib.SMTP_SSL(
                server.host, server.port, timeout=timeout, context=context
            )
        else:
            connection = smtplib.SMTP(server.host, server.port, timeout=timeout)
            connection.ehlo()
            connection.starttls(context=context)
        connection.ehlo()
        connection.login(account.settings.username, account.password)
    except smtplib.SMTPAuthenticationError:
        _close(connection)
        raise MailboxAccessError("auth") from None
    except smtplib.SMTPNotSupportedError:
        _close(connection)
        raise MailboxAccessError("tls") from None
    except Exception as error:
        _close(connection)
        raise MailboxAccessError(failure_reason(error)) from None
    return connection


def _data(raw: bytes) -> bytes:
    body = _LEADING_DOT.sub(b"..", raw)
    if not body.endswith(b"\r\n"):
        body += b"\r\n"
    return body + b".\r\n"


def _quit(connection: smtplib.SMTP) -> None:
    # Письмо уже передано или уже не передано: сбой прощания исход не меняет.
    with suppress(Exception):
        connection.quit()
        return
    _close(connection)


def _close(connection: smtplib.SMTP | None) -> None:
    if connection is not None:
        with suppress(Exception):
            connection.close()
