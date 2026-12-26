"""Скачивание ленты без доверия к источнику (spec 0100 §7, #1524).

Адрес ленты задаёт отдел, а отвечает чужой сервер, поэтому каждое обращение:

- только https и только к адресу из интернета: имя хоста разрешается здесь, каждый его адрес
  проверяется (`is_public_address`), и соединение идёт на проверенный адрес, а не на имя, —
  второе разрешение имени (DNS rebinding) не уведёт запрос во внутреннюю сеть. Имя остаётся
  в `Host` и SNI, сертификат сверяется с ним;
- перенаправления — здесь, не больше `MAX_REDIRECTS`, и каждое проверяется так же;
- тело — не больше `MAX_BODY_BYTES` и до, и после распаковки: gzip распаковывается здесь
  по кускам с пределом, «бомба» не раздует память; другие сжатия не просим и не берём;
- весь вызов — не дольше `TOTAL_TIMEOUT_SECONDS`; прокси окружения не используется
  (`trust_env=False`): проверка адреса должна видеть тот адрес, куда идёт соединение.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import zlib
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Final

import httpx

from hospitality.shared.ports.news_feed import ForbiddenNewsSourceError, NewsFeedUnavailableError

# Обычная лента — десятки килобайт; два мегабайта — с запасом на ленту с полными текстами.
MAX_BODY_BYTES: Final = 2 * 1024 * 1024
MAX_REDIRECTS: Final = 3
TOTAL_TIMEOUT_SECONDS: Final = 20.0
USER_AGENT: Final = "necturn-hospitality/1.0 news-reader (+https://necturn.com)"
_ACCEPT: Final = (
    "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.9, */*;q=0.1"
)
_TIMEOUT: Final = httpx.Timeout(10.0, connect=5.0)
_REDIRECT_STATUSES: Final = frozenset({301, 302, 303, 307, 308})
# Глобальные одноадресные IPv6 — только 2000::/3 (RFC 4291 §2.4): вне него `is_global`
# пропускает устаревшие и встроенные формы (`::7f00:1`, 64:ff9b::/96, fec0::/10).
_IPV6_GLOBAL_UNICAST: Final = ipaddress.ip_network("2000::/3")

type IpAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
type Resolver = Callable[[str, int], Awaitable[Sequence[str]]]


@dataclass(frozen=True)
class FetchedFeed:
    """Ответ источника: 200 с телом или 304 «не изменилась» и его валидаторы."""

    not_modified: bool
    etag: str | None
    last_modified: str | None
    body: bytes = b""


def is_public_address(address: IpAddress) -> bool:
    """Адрес из интернета: не частная сеть, не loopback, не link-local, не служебный и не
    групповой; у IPv6 — только 2000::/3, и встроенный в 6to4 IPv4 тоже публичный."""
    if not address.is_global or address.is_multicast:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        if address not in _IPV6_GLOBAL_UNICAST:
            return False
        embedded = address.sixtofour
        return embedded is None or is_public_address(embedded)
    return True


async def resolve_host(host: str, port: int) -> list[str]:
    """Адреса хоста из системного резолвера, без повторов."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


async def fetch_feed(
    url: str,
    *,
    etag: str | None,
    last_modified: str | None,
    resolver: Resolver = resolve_host,
    transport: httpx.AsyncBaseTransport | None = None,
) -> FetchedFeed:
    """GET ленты с условием «изменилась ли» по валидаторам прошлого ответа."""
    headers = {"User-Agent": USER_AGENT, "Accept": _ACCEPT, "Accept-Encoding": "gzip"}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    try:
        async with (
            asyncio.timeout(TOTAL_TIMEOUT_SECONDS),
            httpx.AsyncClient(
                transport=transport, timeout=_TIMEOUT, follow_redirects=False, trust_env=False
            ) as client,
        ):
            target = httpx.URL(url)
            for _ in range(MAX_REDIRECTS + 1):
                request = await _pinned_request(client, target, headers, resolver)
                response = await client.send(request, stream=True)
                try:
                    if response.status_code not in _REDIRECT_STATUSES:
                        return await _result(response, conditional=bool(etag or last_modified))
                    target = _redirect_target(target, response)
                finally:
                    await response.aclose()
    except TimeoutError as error:
        raise NewsFeedUnavailableError("no answer: TimeoutError") from error
    except httpx.InvalidURL as error:  # имя хоста не переводится в IDNA
        raise NewsFeedUnavailableError("source is not a valid address") from error
    except httpx.HTTPError as error:
        raise NewsFeedUnavailableError(f"no answer: {type(error).__name__}") from error
    raise NewsFeedUnavailableError(f"more than {MAX_REDIRECTS} redirects")


async def _pinned_request(
    client: httpx.AsyncClient, target: httpx.URL, headers: dict[str, str], resolver: Resolver
) -> httpx.Request:
    if target.scheme != "https":
        raise ForbiddenNewsSourceError("source or its redirect is not https")
    if target.userinfo:
        raise ForbiddenNewsSourceError("source or its redirect carries a user or password")
    host = target.raw_host.decode("ascii")
    address = (await _public_addresses(host, target.port or 443, resolver))[0]
    host_header = f"[{host}]" if ":" in host else host
    if target.port is not None:
        host_header += f":{target.port}"
    literal = _ip_literal(host) is not None
    return client.build_request(
        "GET",
        target.copy_with(host=address),
        headers={**headers, "Host": host_header},
        extensions={} if literal else {"sni_hostname": host},
    )


async def _public_addresses(host: str, port: int, resolver: Resolver) -> list[str]:
    literal = _ip_literal(host)
    if literal is not None:
        addresses = [literal]
    else:
        try:
            resolved = await resolver(host, port)
        except (OSError, UnicodeError) as error:
            # UnicodeError — имя с пустой частью («a..kz») или с частью длиннее 63 знаков.
            raise NewsFeedUnavailableError("source host does not resolve") from error
        try:
            addresses = [ipaddress.ip_address(value) for value in resolved]
        except ValueError as error:
            raise ForbiddenNewsSourceError("source host resolves to a non-IP answer") from error
    if not addresses:
        raise NewsFeedUnavailableError("source host does not resolve")
    # Хоть один адрес не из интернета — отказ целиком: иначе выбор адреса решал бы, куда пойдёт
    # запрос, а имя с двумя записями (публичной и внутренней) — обычный обход проверки.
    if not all(is_public_address(address) for address in addresses):
        raise ForbiddenNewsSourceError("source host resolves to a non-public address")
    return [str(address) for address in sorted(addresses, key=lambda item: item.version)]


def _ip_literal(host: str) -> IpAddress | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _redirect_target(current: httpx.URL, response: httpx.Response) -> httpx.URL:
    location = response.headers.get("location", "").strip()
    if not location:
        raise NewsFeedUnavailableError(f"status {response.status_code} without location")
    try:
        return current.join(location)
    except httpx.InvalidURL as error:
        raise NewsFeedUnavailableError("redirect to an invalid address") from error


async def _result(response: httpx.Response, *, conditional: bool) -> FetchedFeed:
    etag = response.headers.get("etag")
    last_modified = response.headers.get("last-modified")
    if response.status_code == 304 and conditional:
        return FetchedFeed(not_modified=True, etag=etag, last_modified=last_modified)
    if response.status_code != 200:
        raise NewsFeedUnavailableError(f"status {response.status_code}")
    length = response.headers.get("content-length", "")
    if length.isdigit() and int(length) > MAX_BODY_BYTES:
        raise NewsFeedUnavailableError("answer is larger than the limit")
    encoding = response.headers.get("content-encoding", "identity").strip().lower()
    if encoding not in ("", "identity", "gzip", "x-gzip"):
        raise NewsFeedUnavailableError("answer uses an unsupported content encoding")
    body = await _read_bounded(response, gzip=encoding in ("gzip", "x-gzip"))
    return FetchedFeed(not_modified=False, etag=etag, last_modified=last_modified, body=body)


async def _read_bounded(response: httpx.Response, *, gzip: bool) -> bytes:
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS) if gzip else None
    body = bytearray()
    received = 0
    try:
        async for chunk in response.aiter_raw():
            received += len(chunk)
            if decoder is None:
                body += chunk
            else:
                body += decoder.decompress(chunk, MAX_BODY_BYTES + 1 - len(body))
                if decoder.unconsumed_tail:
                    raise NewsFeedUnavailableError("answer is larger than the limit")
            if received > MAX_BODY_BYTES or len(body) > MAX_BODY_BYTES:
                raise NewsFeedUnavailableError("answer is larger than the limit")
        if decoder is not None:
            body += decoder.flush()
    except zlib.error as error:
        raise NewsFeedUnavailableError("answer is not valid gzip") from error
    if len(body) > MAX_BODY_BYTES:
        raise NewsFeedUnavailableError("answer is larger than the limit")
    return bytes(body)
