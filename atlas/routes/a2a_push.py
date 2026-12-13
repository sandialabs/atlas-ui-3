"""Push-notification callbacks for A2A tasks: destination policy and delivery.

A peer may register a callback URL for a task it owns. ATLAS then POSTs task
status updates to it. Because the URL comes from a peer, it is the one place a
peer influences where ATLAS sends a request, so the policy is deliberately
narrow: only hostnames the operator lists in ``A2A_PUSH_ALLOWED_HOSTS`` (exact
match; no wildcards, no suffixes) are reachable, never a link-local, multicast
or unspecified address (the cloud metadata range), no redirects are followed,
and every delivery re-resolves and re-checks the destination. With no allowlist
configured, push is off.
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger(__name__)

MAX_URL_LENGTH = 2048
MAX_CONFIGS_PER_TASK = 5
DELIVERY_ATTEMPTS = 3
_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9._-]{0,31}$")
_HEADER_VALUE = re.compile(r"^[\x21-\x7e ]{1,512}$")


class PushConfigError(ValueError):
    """The callback URL or its options are not acceptable."""


def parse_allowed_hosts(value: Any) -> frozenset[str]:
    """Comma-separated hostnames or IP literals -> a lowercase set (no ports)."""
    if not value:
        return frozenset()
    items = value.split(",") if isinstance(value, str) else list(value)
    hosts = {str(item).strip().lower().strip("[]") for item in items if str(item).strip()}
    return frozenset(h for h in hosts if h and "/" not in h and "@" not in h)


async def system_resolve(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return sorted({info[4][0] for info in infos})


def _blocked(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved
            or (isinstance(ip, ipaddress.IPv6Address) and ip.sixtofour is not None
                and ipaddress.ip_address(ip.sixtofour).is_link_local))


async def _send(url: str, headers: Mapping[str, str], body: bytes) -> int:
    """POST once. No proxy from the environment, no redirects, response body unread."""
    async with httpx.AsyncClient(timeout=httpx.Timeout(5.0), follow_redirects=False,
                                 trust_env=False) as client:
        async with client.stream("POST", url, content=body, headers=dict(headers)) as response:
            return response.status_code


async def _lookup(resolve: Optional[Callable[[str, int], Awaitable[list[str]]]],
                  host: str, port: int) -> list[str]:
    if resolve is None:
        return await system_resolve(host, port)
    return await resolve(host, port)


async def _post(send: Optional[Callable[[str, Mapping[str, str], bytes], Awaitable[int]]],
                url: str, headers: Mapping[str, str], body: bytes) -> int:
    if send is None:
        return await _send(url, headers, body)
    return await send(url, headers, body)


@dataclass
class PushPolicy:
    allowed_hosts: frozenset[str] = frozenset()
    # Unset uses ``system_resolve`` and ``_send``. Overrides are plain callables.
    resolve: Optional[Callable[[str, int], Awaitable[list[str]]]] = None
    send: Optional[Callable[[str, Mapping[str, str], bytes], Awaitable[int]]] = None
    retry_delay: float = 1.0
    max_configs_per_task: int = MAX_CONFIGS_PER_TASK

    @property
    def enabled(self) -> bool:
        return bool(self.allowed_hosts)

    def check_url(self, url: Any) -> tuple[str, int]:
        """Syntactic and allowlist check. Returns (host, port)."""
        if not isinstance(url, str) or not url or len(url) > MAX_URL_LENGTH or not url.isprintable():
            raise PushConfigError("Invalid callback url")
        try:
            parts = urlsplit(url)
            port = parts.port
            host = (parts.hostname or "").lower()
        except ValueError:
            raise PushConfigError("Invalid callback url") from None
        if parts.scheme not in ("http", "https") or not host:
            raise PushConfigError("Callback url must be http(s)")
        if parts.username is not None or parts.password is not None or parts.fragment:
            raise PushConfigError("Callback url must not carry credentials or a fragment")
        if host not in self.allowed_hosts:
            raise PushConfigError("Callback host is not allowed")
        return host, port or (443 if parts.scheme == "https" else 80)

    async def check_destination(self, url: Any) -> None:
        """The URL passes ``check_url`` and every address it resolves to is usable."""
        host, port = self.check_url(url)
        try:
            addresses = [host] if _is_ip(host) else await _lookup(self.resolve, host, port)
        except OSError:
            raise PushConfigError("Callback host does not resolve") from None
        if not addresses or any(_blocked(address) for address in addresses):
            raise PushConfigError("Callback host resolves to a blocked address")

    def parse_config(self, raw: Any) -> dict[str, Any]:
        """Validated, storable config from the wire fields (no network)."""
        if not isinstance(raw, dict) or set(raw) - {
                "tenant", "id", "taskId", "url", "token", "authentication"}:
            raise PushConfigError("Invalid push notification config")
        self.check_url(raw.get("url"))
        token = raw.get("token")
        if token is not None and (not isinstance(token, str) or not _HEADER_VALUE.match(token)):
            raise PushConfigError("Invalid token")
        auth = raw.get("authentication")
        if auth is not None:
            if (not isinstance(auth, dict) or set(auth) - {"scheme", "credentials"}
                    or not isinstance(auth.get("scheme"), str)
                    or not _SCHEME.match(auth["scheme"])
                    or not isinstance(auth.get("credentials", ""), str)
                    or (auth.get("credentials") and not _HEADER_VALUE.match(auth["credentials"]))):
                raise PushConfigError("Invalid authentication")
        config: dict[str, Any] = {"url": raw["url"]}
        if token:
            config["token"] = token
        if auth:
            config["authentication"] = {"scheme": auth["scheme"],
                                        "credentials": auth.get("credentials", "")}
        return config

    async def deliver(self, config: Mapping[str, Any], payload: bytes) -> bool:
        """POST ``payload``; retried a few times. Never raises, never logs the URL or secrets."""
        headers = {"Content-Type": "application/a2a+json", "A2A-Version": "1.0"}
        if config.get("token"):
            headers["X-A2A-Notification-Token"] = config["token"]
        auth = config.get("authentication")
        if auth and auth.get("credentials"):
            headers["Authorization"] = f"{auth['scheme']} {auth['credentials']}"
        for attempt in range(1, DELIVERY_ATTEMPTS + 1):
            try:
                await self.check_destination(config["url"])
                status = await _post(self.send, config["url"], headers, payload)
                if 200 <= status < 300:
                    return True
                logger.warning("A2A push callback answered HTTP %s (attempt %s)", status, attempt)
                if 300 <= status < 400 or status in (400, 401, 403, 404, 410):
                    return False  # not worth retrying
            except PushConfigError as exc:
                logger.warning("A2A push callback refused: %s", exc)
                return False
            except Exception as exc:
                logger.warning("A2A push callback failed (attempt %s): %s", attempt,
                               type(exc).__name__)
            if attempt < DELIVERY_ATTEMPTS:
                await asyncio.sleep(self.retry_delay * attempt)
        return False


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def valid_id(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and _ID.match(value) else None
