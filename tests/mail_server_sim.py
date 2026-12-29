"""Почтовый сервер для тестов адаптера `imap_smtp` (#1523): IMAP и SMTP на 127.0.0.1 с TLS.

Сервер asyncio, сертификат — свой самоподписанный (`client_context()` ему верит). Слушает
четыре порта: IMAP и SMTP с TLS сразу (`imap_port`, `smtp_port`) и с переходом командой
STARTTLS (`imap_plain_port`, `smtp_plain_port`); пароль до TLS не принимается.

IMAP — ровно то, что зовёт адаптер: CAPABILITY, STARTTLS, LOGIN, EXAMINE/SELECT, LIST,
UID SEARCH, UID FETCH, APPEND, LOGOUT. Каждая команда пишется в `commands` ящика, флаги писем
хранятся: по ним тест видит, что чтение ящик не меняет. SMTP — EHLO, STARTTLS, AUTH PLAIN,
MAIL, RCPT, DATA, RSET, QUIT; принятое письмо ложится в `received` ящика и, как у Gmail
и Microsoft 365, в «Отправленные» (`auto_save_sent`). Сбои задаёт тест: `reject_next`,
`break_next`, `available`.
"""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import ipaddress
import re
import ssl
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from hospitality.integrations.mailbox.imap_smtp.imap import imap_utf7

HOST = "127.0.0.1"
type _Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]
type _Say = Callable[[str], Awaitable[None]]
_TOKEN = re.compile(r'"((?:[^"\\]|\\.)*)"|\(([^)]*)\)|(\S+)')


@cache
def _certificate() -> tuple[str, str]:
    """Самоподписанный сертификат на 127.0.0.1: PEM сертификата и путь к паре файлов."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "mail-sim")])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=30))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(HOST))]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM).decode()
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    folder = Path(tempfile.mkdtemp(prefix="mail-sim-"))
    (folder / "pair.pem").write_text(key_pem + cert_pem)
    return cert_pem, str(folder / "pair.pem")


def client_context() -> ssl.SSLContext:
    """Контекст TLS адаптера, который верит сертификату симулятора — и только ему."""
    return ssl.create_default_context(cadata=_certificate()[0])


def _server_context() -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(_certificate()[1])
    return context


def imap_date(moment: dt.datetime) -> str:
    return moment.astimezone(dt.UTC).strftime("%d-%b-%Y %H:%M:%S +0000")


@dataclass
class Letter:
    uid: int
    data: bytes
    received_at: dt.datetime
    flags: set[str] = field(default_factory=set)


@dataclass
class Folder:
    name: str
    flags: str = ""
    uidvalidity: int = 7
    next_uid: int = 1
    letters: list[Letter] = field(default_factory=list)

    def add(self, data: bytes, received_at: dt.datetime, flags: set[str] | None = None) -> None:
        self.letters.append(Letter(self.next_uid, data, received_at, flags or set()))
        self.next_uid += 1


@dataclass
class Box:
    """Ящик одного логина: папки, принятые SMTP письма, журнал команд IMAP, сбои."""

    password: str
    folders: dict[str, Folder]
    sent_name: str
    auto_save_sent: bool = True
    received: list[bytes] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)
    reject_next: bool = False
    break_next: tuple[bool, bool] | None = None
    smtp_refuses_login: bool = False
    sent_unreadable: int = 0

    @property
    def inbox(self) -> Folder:
        return self.folders["INBOX"]

    @property
    def sent(self) -> Folder:
        return self.folders[self.sent_name]


@dataclass
class MailServerSim:
    boxes: dict[str, Box] = field(default_factory=dict)
    available: bool = True
    imap_port: int = 0
    imap_plain_port: int = 0
    smtp_port: int = 0
    smtp_plain_port: int = 0
    _servers: list[asyncio.Server] = field(default_factory=list)
    _handlers: set[asyncio.Task[None]] = field(default_factory=set)

    def add_box(
        self,
        username: str,
        password: str,
        *,
        sent_name: str = "Sent",
        sent_flag: bool = True,
        auto_save_sent: bool = True,
    ) -> Box:
        wire = imap_utf7(sent_name)  # имена папок на проводе — модифицированный UTF-7
        folders = {
            "INBOX": Folder("INBOX"),
            wire: Folder(wire, flags="\\Sent" if sent_flag else ""),
            "Drafts": Folder("Drafts", flags="\\Drafts"),
        }
        box = Box(password, folders, wire, auto_save_sent=auto_save_sent)
        self.boxes[username] = box
        return box

    async def start(self) -> MailServerSim:
        tls = _server_context()
        for attribute, handler, context in (
            ("imap_port", self._imap, tls),
            ("imap_plain_port", self._imap, None),
            ("smtp_port", self._smtp, tls),
            ("smtp_plain_port", self._smtp, None),
        ):
            server = await asyncio.start_server(self._spawn(handler), HOST, 0, ssl=context)
            self._servers.append(server)
            setattr(self, attribute, server.sockets[0].getsockname()[1])
        return self

    async def stop(self) -> None:
        for server in self._servers:
            server.close()
        for task in list(self._handlers):
            task.cancel()
        await asyncio.gather(*self._handlers, return_exceptions=True)
        for server in self._servers:
            await server.wait_closed()

    def _spawn(self, handler: _Handler) -> _Handler:
        async def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            task = asyncio.current_task()
            assert task is not None
            self._handlers.add(task)
            try:
                if self.available:
                    await handler(reader, writer)
            except (ConnectionError, asyncio.IncompleteReadError, ssl.SSLError):
                pass
            finally:
                self._handlers.discard(task)
                writer.close()

        return accept

    # --- IMAP ------------------------------------------------------------

    async def _imap(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        secure = writer.get_extra_info("ssl_object") is not None
        session = _ImapSession(self, reader, writer, secure)
        await session.run()

    # --- SMTP ------------------------------------------------------------

    async def _smtp(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        secure = writer.get_extra_info("ssl_object") is not None
        box: Box | None = None

        async def say(line: str) -> None:
            writer.write(line.encode() + b"\r\n")
            await writer.drain()

        await say("220 mail-sim ESMTP")
        while line := (await reader.readline()).decode().rstrip("\r\n"):
            verb = line.split(" ", 1)[0].upper()
            if verb in {"EHLO", "HELO"}:
                features = ["AUTH PLAIN"] if secure else ["STARTTLS"]
                await say("\r\n".join(f"250-{item}" for item in ["mail-sim", *features[:-1]]))
                await say(f"250 {features[-1]}")
            elif verb == "STARTTLS" and not secure:
                await say("220 go ahead")
                await writer.start_tls(_server_context())
                secure = True
            elif verb == "AUTH" and secure:
                box = self._smtp_login(line)
                await say("235 ok" if box is not None else "535 bad credentials")
            elif verb in {"MAIL", "RCPT", "RSET"}:
                ready = box is not None and not (verb == "RCPT" and "refused@" in line.lower())
                await say("250 ok" if ready else "550 no")
            elif verb == "DATA" and box is not None:
                await say("354 go on")
                if not await self._smtp_data(box, reader, say):
                    return
            elif verb == "QUIT":
                await say("221 bye")
                return
            else:
                await say("502 not here")

    def _smtp_login(self, line: str) -> Box | None:
        _, user, password = (base64.b64decode(line.split()[-1]).decode() + "\0\0").split("\0")[:3]
        box = self.boxes.get(user)
        if box is None or box.password != password or box.smtp_refuses_login:
            return None
        return box

    async def _smtp_data(self, box: Box, reader: asyncio.StreamReader, say: _Say) -> bool:
        lines: list[bytes] = []
        while (line := await reader.readline()) != b".\r\n":
            if not line:
                raise ConnectionError("client left in the middle of DATA")
            lines.append(line[1:] if line.startswith(b"..") else line)
        data = b"".join(lines)
        if box.reject_next:
            box.reject_next = False
            await say("554 rejected")
            return True
        broken, box.break_next = box.break_next, None
        if broken is None or broken[0]:
            box.received.append(data)
            if box.auto_save_sent:
                box.sent.add(data, dt.datetime.now(dt.UTC), {"\\Seen"})
        if broken is not None:
            if not broken[1]:
                box.sent_unreadable = 1
            return False  # связь оборвалась после точки: ответа нет
        await say("250 queued")
        return True


class _ImapSession:
    def __init__(
        self,
        sim: MailServerSim,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        secure: bool,
    ) -> None:
        self.sim, self.reader, self.writer, self.secure = sim, reader, writer, secure
        self.box: Box | None = None
        self.folder: Folder | None = None
        self.readonly = True

    async def say(self, line: str | bytes) -> None:
        self.writer.write((line.encode() if isinstance(line, str) else line) + b"\r\n")
        await self.writer.drain()

    async def run(self) -> None:
        await self.say("* OK mail-sim ready")
        while raw := await self.reader.readline():
            line = raw.decode().rstrip("\r\n")
            tag, _, rest = line.partition(" ")
            if not await self.handle(tag, rest):
                return

    async def handle(self, tag: str, rest: str) -> bool:
        if self.box is not None:
            self.box.commands.append(rest)
        verb, _, args = rest.partition(" ")
        verb = verb.upper()
        if verb == "CAPABILITY":
            extra = "AUTH=PLAIN" if self.secure else "STARTTLS LOGINDISABLED"
            await self.say(f"* CAPABILITY IMAP4rev1 {extra}")
        elif verb == "STARTTLS" and not self.secure:
            await self.say(f"{tag} OK begin TLS")
            await self.writer.start_tls(_server_context())
            self.secure = True
            return True
        elif verb == "LOGIN":
            user, password = _tokens(args)[:2]
            box = self.sim.boxes.get(user)
            if not self.secure or box is None or box.password != password:
                await self.say(f"{tag} NO [AUTHENTICATIONFAILED] bad credentials")
                return True
            self.box = box
        elif verb == "LOGOUT":
            await self.say("* BYE")
            await self.say(f"{tag} OK bye")
            return False
        elif self.box is None:
            await self.say(f"{tag} BAD login first")
            return True
        elif verb in {"EXAMINE", "SELECT"}:
            return await self.select(tag, verb, _tokens(args)[0])
        elif verb == "LIST":
            for folder in self.box.folders.values():
                await self.say(f'* LIST ({folder.flags}) "/" "{folder.name}"')
        elif verb == "UID":
            await self.uid(args)
        elif verb == "APPEND":
            await self.append(args)
        else:
            await self.say(f"{tag} BAD unknown")
            return True
        await self.say(f"{tag} OK done")
        return True

    async def select(self, tag: str, verb: str, name: str) -> bool:
        assert self.box is not None
        folder = self.box.folders.get(name)
        if folder is not None and folder is self.box.sent and self.box.sent_unreadable:
            self.box.sent_unreadable -= 1
            folder = None
        if folder is None:
            await self.say(f"{tag} NO no such folder")
            return True
        self.folder, self.readonly = folder, verb == "EXAMINE"
        await self.say(f"* {len(folder.letters)} EXISTS")
        await self.say("* 0 RECENT")
        await self.say(f"* OK [UIDVALIDITY {folder.uidvalidity}] ok")
        await self.say(f"* OK [UIDNEXT {folder.next_uid}] ok")
        await self.say(f"{tag} OK [{'READ-ONLY' if self.readonly else 'READ-WRITE'}] done")
        return True

    async def uid(self, args: str) -> None:
        assert self.folder is not None
        command, _, rest = args.partition(" ")
        letters = self.folder.letters
        if command.upper() == "SEARCH":
            words = _tokens(rest)
            if words[0].upper() == "HEADER":
                needle = f"{words[1]}: {words[2]}".lower().encode()
                found = [m.uid for m in letters if needle in m.data.lower()]
            else:
                found = [m.uid for m in letters]
                if words[0].upper() == "UID":
                    first = int(words[1].split(":")[0])
                    found = [uid for uid in found if uid >= first] or found[-1:]
                since = dt.datetime.strptime(words[-1], "%d-%b-%Y").date()  # noqa: DTZ007
                old = {m.uid for m in letters if m.received_at.date() < since}
                found = [uid for uid in found if uid not in old]
            await self.say("* SEARCH " + " ".join(map(str, found)))
            return
        wanted, _, items = rest.partition(" ")
        uids = {int(part) for part in wanted.split(",")}
        for number, letter in enumerate(letters, 1):
            if letter.uid not in uids:
                continue
            if "BODY" in items.upper():
                await self.fetch_body(number, letter, items.upper())
            else:
                await self.say(
                    f"* {number} FETCH (UID {letter.uid} INTERNALDATE "
                    f'"{imap_date(letter.received_at)}" RFC822.SIZE {len(letter.data)})'
                )

    async def fetch_body(self, number: int, letter: Letter, items: str) -> None:
        if "PEEK" not in items:
            letter.flags.add("\\Seen")  # BODY[] без PEEK — «прочитано», как у сервера
        body = (
            letter.data.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"
            if "HEADER" in items
            else (letter.data)
        )
        section = "BODY[HEADER]" if "HEADER" in items else "BODY[]"
        await self.say(f"* {number} FETCH (UID {letter.uid} {section} {{{len(body)}}}")
        self.writer.write(body)
        await self.say(")")

    async def append(self, args: str) -> None:
        assert self.box is not None
        name = _tokens(args)[0]
        size = int(re.findall(r"\{(\d+)\}$", args)[0])
        await self.say("+ ready")
        data = await self.reader.readexactly(size)
        await self.reader.readline()
        self.box.folders[name].add(data, dt.datetime.now(dt.UTC), {"\\Seen"})


def _tokens(text: str) -> list[str]:
    return [
        quoted.replace('\\"', '"').replace("\\\\", "\\") if quoted is not None else (atom or group)
        for quoted, group, atom in (match.groups() for match in _TOKEN.finditer(text))
    ]
