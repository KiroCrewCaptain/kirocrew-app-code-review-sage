"""The gateway routes this app calls with its own app token, and nothing else.

The manifest declares one host entry outside the app's own namespace,
``=/api/artifacts`` (exact): the report archive's create (``POST``) and the library
list (``GET``). Two more routes need no entry:

* ``DELETE /api/apps/code-review-sage/artifacts/{slug}`` is in the app's own
  namespace (App Kit "An app deletes only the artifacts it created"): the gateway
  deletes an artifact there only when its record says this app created it, which a
  create made with this app's token is what writes (``created_by_app``). Another
  artifact answers 404, whoever made it.
* ``POST /api/notifications/push`` is every app's push endpoint: the channel must be
  one the manifest declares under ``notifications.channels``, and the gateway names
  this app as the source.

A call authenticates with ``await ctx.app_token()`` (App Kit level 5), sent as the
gateway's session cookie ``mc_token_<port>``, against ``ctx.gateway_origin()``. No
origin or no token (an app the owner disabled) refuses the call with a reason;
nothing here guesses a port or reads a secret.

The review driver runs in worker threads, so :func:`run_sync` runs one of these
coroutines on the gateway's own loop and waits for it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable
from dataclasses import dataclass, field
from typing import Any, TypeVar
from urllib.parse import quote, urlsplit

import aiohttp

from . import _host

logger = logging.getLogger(__name__)

ARTIFACTS_PATH = "/api/artifacts"
OWN_ARTIFACTS_PATH = f"/api/apps/{_host.APP_NAME}/artifacts"
PUSH_PATH = "/api/notifications/push"

#: The notification channel the manifest declares (``notifications.channels``).
NOTIFY_CHANNEL = "reviews"

#: Seconds one call may take: a create carries a whole rendered report.
_CALL_TIMEOUT_SECS = 60.0

T = TypeVar("T")


class GatewayUnavailable(RuntimeError):
    """The app cannot call the gateway: no origin, no token, or no connection."""


@dataclass(frozen=True)
class Answer:
    """One gateway answer: the status and the decoded JSON body (``{}`` when none)."""

    status: int
    body: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    @property
    def error(self) -> str:
        message = self.body.get("error")
        return message if isinstance(message, str) else f"HTTP {self.status}"


async def _target() -> tuple[str, dict[str, str]]:
    """The gateway's origin and the cookie header carrying a fresh app token."""
    ctx = _host.bound()
    origin_fn = getattr(ctx, "gateway_origin", None)
    token_fn = getattr(ctx, "app_token", None)
    if not callable(origin_fn) or not callable(token_fn):
        raise GatewayUnavailable("this Kiro Crew gives the app no token or origin to call it")
    origin = origin_fn()
    if not isinstance(origin, str) or not origin:
        raise GatewayUnavailable("this Kiro Crew gives the app no loopback origin to call it")
    try:
        port = urlsplit(origin).port
    except ValueError:
        port = None
    if port is None:
        raise GatewayUnavailable("the gateway origin names no port")
    token = await token_fn()
    if not isinstance(token, str) or not token:
        raise GatewayUnavailable("the gateway issued the app no token (is the app enabled?)")
    return origin.rstrip("/"), {"Cookie": f"mc_token_{port}={token}"}


async def _decoded(resp: aiohttp.ClientResponse) -> dict[str, Any]:
    try:
        body = await resp.json(content_type=None)
    except (ValueError, aiohttp.ContentTypeError):
        return {}
    return body if isinstance(body, dict) else {}


async def _call(method: str, path: str, **kwargs: Any) -> Answer:
    origin, headers = await _target()
    timeout = aiohttp.ClientTimeout(total=_CALL_TIMEOUT_SECS)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.request(
                method, f"{origin}{path}", headers=headers, **kwargs
            ) as resp:
                return Answer(resp.status, await _decoded(resp))
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise GatewayUnavailable(
            f"the gateway could not be reached ({type(exc).__name__})"
        ) from exc


async def create_artifact(body: dict[str, Any]) -> Answer:
    """``POST /api/artifacts`` with *body* as JSON; the answer carries ``created_by_app``."""
    return await _call("POST", ARTIFACTS_PATH, json=body)


async def list_artifacts(**query: str) -> Answer:
    """``GET /api/artifacts`` with *query* (``tag=`` narrows the list)."""
    return await _call("GET", ARTIFACTS_PATH, params=query)


async def delete_own_artifact(slug: str) -> Answer:
    """``DELETE`` one artifact this app created, through its own namespace."""
    return await _call("DELETE", f"{OWN_ARTIFACTS_PATH}/{quote(slug, safe='')}")


async def push_notification(title: str, body: str) -> Answer:
    """Push one owner notification on the declared channel."""
    return await _call(
        "POST", PUSH_PATH, json={"channel": NOTIFY_CHANNEL, "title": title, "body": body}
    )


def run_sync(
    coro: Awaitable[T], loop: asyncio.AbstractEventLoop | None, *, timeout: float = 120.0
) -> T:
    """Run *coro* on the gateway's *loop* from a worker thread and return its result.

    Raises :class:`GatewayUnavailable` with no loop to run it on.
    """
    if loop is None or loop.is_closed():
        close = getattr(coro, "close", None)
        if callable(close):
            close()
        raise GatewayUnavailable("no gateway loop to call it from")
    future = asyncio.run_coroutine_threadsafe(coro, loop)  # type: ignore[arg-type]
    return future.result(timeout=timeout)
