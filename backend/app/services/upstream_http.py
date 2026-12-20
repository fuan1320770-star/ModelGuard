from __future__ import annotations

import asyncio
import weakref
from urllib.parse import urlparse

import httpx

_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
_DEFAULT_LIMITS = httpx.Limits(max_connections=200, max_keepalive_connections=100, keepalive_expiry=30.0)
_DEFAULT_TIMEOUT = httpx.Timeout(120.0, connect=15.0)


class _ClientPair:
    """Process-level shared AsyncClients, one pair per event loop.

    ``direct`` bypasses environment proxies for loopback upstreams; ``proxy_aware`` keeps the
    previous ``trust_env`` behaviour for external providers.
    """

    __slots__ = ("direct", "proxy_aware")

    def __init__(self) -> None:
        self.direct = httpx.AsyncClient(trust_env=False, limits=_DEFAULT_LIMITS, timeout=_DEFAULT_TIMEOUT)
        self.proxy_aware = httpx.AsyncClient(trust_env=True, limits=_DEFAULT_LIMITS, timeout=_DEFAULT_TIMEOUT)

    async def aclose(self) -> None:
        await self.direct.aclose()
        await self.proxy_aware.aclose()


_clients: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _pair() -> _ClientPair:
    loop = asyncio.get_running_loop()
    pair = _clients.get(loop)
    if pair is None:
        pair = _ClientPair()
        _clients[loop] = pair
    return pair


def client_for_url(url: str) -> httpx.AsyncClient:
    host = (urlparse(url).hostname or "").lower()
    pair = _pair()
    return pair.direct if host in _LOCAL_HOSTS else pair.proxy_aware


async def close_upstream_clients() -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:  # pragma: no cover - shutdown outside a loop
        return
    pair = _clients.pop(loop, None)
    if pair is not None:
        await pair.aclose()
