"""Настоящий адрес клиента за доверенным прокси (issue #207, shared/clientip.py).

Без этого разбора весь отель за Cloudflare-туннелем приходит с одного адреса
(соседний контейнер), и лимит попыток входа по IP становится общим на всех.
С разбором цена ошибки обратная: доверие не тому — обход любого лимита по
адресу, поэтому проверка соседа по сокету покрыта отдельно.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi import Request
from structlog.testing import capture_logs

from hospitality.shared.clientip import (
    CLIENT_IP_HEADER,
    UNKNOWN_CLIENT_IP,
    client_ip,
    client_network,
    mask_address,
)
from hospitality.shared.config import get_settings

PROXY = "172.18.0.7"  # адрес cloudflared внутри docker-сети
GUEST = "203.0.113.9"  # адрес сотрудника в интернете


def _request(*, peer: str | None, headers: dict[str, str] | None = None) -> Request:
    """Запрос без сети: ASGI-scope — весь вход `client_ip`."""
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/staff/",
            "headers": [
                (name.lower().encode(), value.encode()) for name, value in (headers or {}).items()
            ],
            "client": (peer, 44321) if peer is not None else None,
        }
    )


@pytest.fixture
def trusted_proxies(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("TRUSTED_PROXY_IPS", "172.16.0.0/12")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_header_from_trusted_proxy_wins(trusted_proxies: None) -> None:
    request = _request(peer=PROXY, headers={CLIENT_IP_HEADER: GUEST})

    assert client_ip(request) == GUEST


def test_header_from_untrusted_peer_is_ignored(trusted_proxies: None) -> None:
    """Подделка заголовка не должна давать чужой ключ лимита."""
    request = _request(peer="198.51.100.4", headers={CLIENT_IP_HEADER: "10.0.0.1"})

    assert client_ip(request) == "198.51.100.4"


def test_untrusted_peer_is_logged_as_network_not_address(trusted_proxies: None) -> None:
    """Сосед без доверия — это клиент в обход туннеля: в лог — только сеть (#1695)."""
    request = _request(peer="198.51.100.4", headers={CLIENT_IP_HEADER: "10.0.0.1"})

    with capture_logs() as logs:
        client_ip(request)

    [entry] = [log for log in logs if log["event"] == "client_ip.untrusted_proxy_header"]
    assert entry["peer"] == "198.51.100.0/24"


def test_header_ignored_when_nobody_is_trusted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Дефолт (пустой TRUSTED_PROXY_IPS) — верим только сокету."""
    monkeypatch.delenv("TRUSTED_PROXY_IPS", raising=False)
    get_settings.cache_clear()
    try:
        request = _request(peer=PROXY, headers={CLIENT_IP_HEADER: GUEST})

        assert client_ip(request) == PROXY
    finally:
        get_settings.cache_clear()


def test_malformed_header_falls_back_to_socket(trusted_proxies: None) -> None:
    """Мусор из заголовка не попадает в ключ Redis (он бы исказил ключ)."""
    request = _request(peer=PROXY, headers={CLIENT_IP_HEADER: "not-an-ip:*"})

    assert client_ip(request) == PROXY


def test_no_header_uses_socket(trusted_proxies: None) -> None:
    assert client_ip(_request(peer=PROXY)) == PROXY


def test_no_socket_is_unknown(trusted_proxies: None) -> None:
    """ASGI-транспорт тестов сокета не открывает — ключ обязан быть непустым."""
    assert client_ip(_request(peer=None)) == UNKNOWN_CLIENT_IP


@pytest.mark.parametrize(
    ("address", "key"),
    [
        ("2001:db8:abcd:12:1:2:3:4", "2001:db8:abcd:12::/64"),
        ("2001:db8:abcd:12:ffff:ffff:ffff:ffff", "2001:db8:abcd:12::/64"),
        ("2001:db8:abcd:13::1", "2001:db8:abcd:13::/64"),
        # IPv4 в обёртке — адрес IPv4: сеть `::/64` дала бы один ключ на весь интернет.
        ("::ffff:203.0.113.9", GUEST),
    ],
)
def test_ipv6_client_is_keyed_by_its_network(trusted_proxies: None, address: str, key: str) -> None:
    """Адрес внутри своей /64 клиент меняет сам — лимит от этого не обнуляется (#1954)."""
    assert client_ip(_request(peer=PROXY, headers={CLIENT_IP_HEADER: address})) == key


def test_ipv6_socket_address_is_keyed_by_network() -> None:
    """Сокет без прокси — то же правило, в том числе адрес с зоной интерфейса."""
    assert client_ip(_request(peer="2001:db8:abcd:12::9")) == "2001:db8:abcd:12::/64"
    assert client_ip(_request(peer="fe80::1%eth0")) == "fe80::/64"


def test_client_network_of_ipv6_masks_the_address_not_the_key(trusted_proxies: None) -> None:
    """В лог — /48 адреса: из ключа лимита маска не выводится, вышло бы `unknown`."""
    request = _request(peer=PROXY, headers={CLIENT_IP_HEADER: "2001:db8:abcd:12:1:2:3:4"})

    assert client_network(request) == "2001:db8:abcd::/48"


@pytest.mark.parametrize(
    ("address", "network"),
    [
        ("203.0.113.9", "203.0.113.0/24"),
        ("2001:db8:abcd:12:1:2:3:4", "2001:db8:abcd::/48"),
        # IPv4 в обёртке IPv6 — сеть IPv4, а не «::/48», общий на весь интернет.
        ("::ffff:203.0.113.9", "203.0.113.0/24"),
        (UNKNOWN_CLIENT_IP, UNKNOWN_CLIENT_IP),
        ("testclient", UNKNOWN_CLIENT_IP),
    ],
)
def test_mask_address_keeps_only_network(address: str, network: str) -> None:
    """В лог уходит сеть, не адрес (#173): адрес клиента — ПД (PII_REGISTRY, правило 2)."""
    assert mask_address(address) == network


def test_client_network_masks_the_proxied_address(trusted_proxies: None) -> None:
    """Маскируется тот же адрес, что ключует лимиты, — сотрудника, а не cloudflared."""
    request = _request(peer=PROXY, headers={CLIENT_IP_HEADER: GUEST})

    assert client_network(request) == "203.0.113.0/24"
