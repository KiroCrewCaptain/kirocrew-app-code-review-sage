"""Every place the backend reaches into the Kiro Crew gateway, in one module.

An external app's Python runs inside the gateway process. The backend needs two
kinds of host surface, and both are public:

1. **The App Kit context** handed to its hooks (``ctx``). Each seam is read off the
   context with ``getattr`` and has a fallback that is never MORE permissive than
   the host:

   * ``ctx.require_owner(request, operation)`` (level 1): the host's own owner
     gate, which audits a denial as ``code-review-sage.<operation>``. Without it
     every caller is refused, the owner included.
   * ``ctx.sdk_level`` (level 1): below ``sage_lib._host.REQUIRED_SDK_LEVEL`` every
     seam the review needs reads as absent, and ``register_routes`` says so through
     ``ctx.health``.
   * ``ctx.audit`` (level 0): the security event log, for the settings and
     namespace writes. Without it the write still happens and a warning is logged,
     as a failed audit write was (see :func:`audit_log`).
   * ``ctx.turns`` (``permissions.agentTurns``, ``permissions.unattended``): the
     reviewer's unattended pooled turns, and the learning merge's one-shot turn.
   * ``ctx.github_cli`` (``permissions.githubCli``): every ``gh`` call, run by the
     gateway with the person's login, which never reaches this app.
   * ``ctx.chat_launch`` (``permissions.chatLaunch``): the follow-up chat's folder
     and resume, readied for the page's ``createChat``.
   * ``ctx.model_list(request)`` (level 26): the dashboard's own model list, for the
     settings page.
   * ``ctx.app_token()`` and ``ctx.gateway_origin()`` (level 5): the report archive
     and the owner notification (``sage_lib/gateway_api.py``).
   * ``ctx.data_dir`` and ``ctx.data_home`` (level 26).

   The context is bound once (:func:`bind`, ``sage_lib._host``), so the review
   driver's worker threads reach it too.

2. **The backend SDK**, ``kiro_crew.apps.backend_sdk``: the atomic write and the
   retrying read the settings and the run registry use, looked up through
   ``sage_lib._host.sdk``, each with the fallback named beside it.

Nothing else in ``backend/`` names ``kiro_crew`` (``tests/test_no_host_imports.py``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from aiohttp import web

from ..sage_lib import _host as _lib_host

logger = logging.getLogger("kirocrew.app.code-review-sage")

APP_NAME = "code-review-sage"

#: The App Kit seam level this app is written against: structural route records
#: and ``ctx.require_owner``.
REQUIRED_SDK_LEVEL = 1

#: The prefix the built-in gave every owner-gate operation. The host now prefixes
#: the app's own name (``code-review-sage.``), so the old one is dropped.
_LEGACY_OPERATION_PREFIX = "code_review_sage."

Handler = Callable[[web.Request, Any], Awaitable[web.StreamResponse]]


#: The gateway does not provide a service this operation requires.
HostCapabilityMissing = _lib_host.HostCapabilityMissing


# ── route records ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Route:
    """One ``hooks.routes`` record, accepted structurally by the gateway.

    A level-1 ``RouteRegistry`` takes any record with a str ``method``, a str
    ``path`` (relative to ``/api/apps/code-review-sage``) and a callable
    ``handler(request, ctx)``.
    """

    method: str
    path: str
    handler: Handler


def sdk_level(ctx: Any) -> int:
    """The seam level the gateway reports; 0 for a gateway that predates the field."""
    level = getattr(ctx, "sdk_level", 0)
    return level if isinstance(level, int) and not isinstance(level, bool) else 0


# ── the bound app context (held by sage_lib._host) ─────────────────────────

bind = _lib_host.bind
unbind = _lib_host.unbind
bound = _lib_host.bound


# ── the owner gate (ctx.require_owner) ──────────────────────────────────────


def owner_denied() -> web.Response:
    """The host's own 403 body for a caller who is not the dashboard owner."""
    return web.json_response(
        {"error": "owner authorization required", "code": "owner_only"}, status=403
    )


#: The level from which ``ctx.require_owner`` takes ``host_only``. The app runs below it.
HOST_ONLY_SDK_LEVEL = 115


async def require_owner(
    request: web.Request, operation: str, *, host_only: bool = False
) -> web.StreamResponse | None:
    """``None`` when the caller is the dashboard owner, else the refusal to return.

    The gate is the bound context's ``require_owner``. *operation* may carry the
    built-in's ``code_review_sage.`` prefix; the host prefixes the app's own name
    when it audits a denial, so that prefix is dropped. No context, or a context
    without the seam, refuses everyone, the owner included.

    *host_only* asks for the machine's owner alone. A gateway below
    :data:`HOST_ONLY_SDK_LEVEL` does not know the argument and gets the plain call. That
    is on purpose: a refusal there would take the action from its owner too.
    """
    ctx = bound()
    gate = getattr(ctx, "require_owner", None)
    if not callable(gate):
        return owner_denied()
    verb = operation.removeprefix(_LEGACY_OPERATION_PREFIX)
    if host_only and _lib_host.sdk_level(ctx) >= HOST_ONLY_SDK_LEVEL:
        return await gate(request, verb, host_only=True)
    return await gate(request, verb)


# ── audit (ctx.audit) ───────────────────────────────────────────────────────


class _AuditLog:
    """``log_api_access(...)`` over ``ctx.audit.record``, the built-in's SEL call shape.

    ``ctx.audit`` records ``app:code-review-sage`` as the caller and prefixes the
    operation with the app name, so the built-in's ``caller=`` is dropped.
    """

    def __init__(self, sink: Any) -> None:
        self._sink = sink

    def log_api_access(
        self,
        *,
        caller: str = "",
        operation: str,
        outcome: str = "success",
        resources: str = "",
        error: str = "",
    ) -> None:
        del caller  # the host sets the caller from the app's identity
        self._sink.record(operation, outcome, resources=resources, error=error)


def audit_log() -> _AuditLog:
    """The audit sink of the bound context; raises when the context has none."""
    sink = getattr(bound(), "audit", None)
    if not callable(getattr(sink, "record", None)):
        raise HostCapabilityMissing("no audit seam")
    return _AuditLog(sink)


# ── the backend SDK's file helpers ──────────────────────────────────────────


def _fallback_read_bytes_with_retry(path: Path | str, *, max_bytes: int | None = None) -> bytes:
    """One read, no Windows sharing-violation retry (the gateway's helper has it)."""
    with open(path, "rb") as fh:
        return fh.read() if max_bytes is None else fh.read(max_bytes + 1)


def _fallback_atomic_write(
    path: Path | str, content: str | bytes, *, restrict_to_owner: bool = False, **_: Any
) -> None:
    """Stage beside *path*, then rename over it.

    The gateway's ``atomic_write`` also retries a Windows sharing violation on the
    rename and carries the old file's access control over. This keeps the two
    properties the callers rely on: a reader never sees half a file, and
    ``restrict_to_owner`` makes the staged file ``0600`` before a byte is written
    (``mkstemp`` creates it so on POSIX).
    """
    target = Path(path)
    data = content.encode("utf-8") if isinstance(content, str) else content
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if not restrict_to_owner:
            os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


#: The gateway's atomic write (SDK level 7) and Windows-retrying read (level 21).
atomic_write = _lib_host.sdk("atomic_write") or _fallback_atomic_write
read_bytes_with_retry = _lib_host.sdk("read_bytes_with_retry") or _fallback_read_bytes_with_retry


def loads_user_json(text: str) -> Any:
    """Parse hand-edited JSON: one leading UTF-8 byte-order mark is not content."""
    return json.loads(text.removeprefix("\ufeff"))


class LoopBoundLock:
    """An ``asyncio.Lock`` bound to the loop that first awaits it.

    The built-in used the gateway's ``kiro_crew.loop_lock.LoopBoundLock``, a
    private module. Every contender here is a route handler or a task on the
    gateway's one loop, so one lock per loop is all that is needed: a new loop
    (a test's, or a restarted gateway's) gets a fresh lock instead of one bound
    to a loop that is gone.
    """

    def __init__(self) -> None:
        self._lock: asyncio.Lock | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def _current(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._loop is not loop:
            self._lock = asyncio.Lock()
            self._loop = loop
        return self._lock

    def locked(self) -> bool:
        return self._lock is not None and self._lock.locked()

    async def acquire(self) -> bool:
        return await self._current().acquire()

    def release(self) -> None:
        if self._lock is None:
            raise RuntimeError("release of an unacquired LoopBoundLock")
        self._lock.release()

    async def __aenter__(self) -> "LoopBoundLock":
        await self.acquire()
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.release()


# ── capability report ───────────────────────────────────────────────────────


def capability_issues(ctx: Any) -> list[str]:
    """What this gateway lacks, one short sentence each, for ``ctx.health``."""
    issues: list[str] = []
    level = sdk_level(ctx)
    if level < REQUIRED_SDK_LEVEL:
        issues.append(
            f"App Kit level {level} (needs {REQUIRED_SDK_LEVEL}): every write is refused"
        )
    if level < _lib_host.REQUIRED_SDK_LEVEL:
        issues.append(
            f"App Kit level {level} (needs {_lib_host.REQUIRED_SDK_LEVEL}): no review can "
            "start, and gh, the report archive and the follow-up chat are unavailable"
        )
    if not callable(getattr(ctx, "require_owner", None)):
        issues.append("no owner gate (ctx.require_owner): every write is refused")
    if not callable(getattr(getattr(ctx, "audit", None), "record", None)):
        issues.append("no audit seam (ctx.audit): settings and namespace writes are not audited")
    if _lib_host.sdk_package_level() < _lib_host.REQUIRED_SDK_LEVEL:
        issues.append("no backend SDK of this level: the file guards fall back or refuse")
    if level >= _lib_host.REQUIRED_SDK_LEVEL:
        if not callable(getattr(getattr(ctx, "turns", None), "pool", None)):
            issues.append("no agent turn pool (ctx.turns): no review can start")
        if not callable(getattr(getattr(ctx, "github_cli", None), "run", None)):
            issues.append("no gateway-run gh (ctx.github_cli): no pull request can be read")
    return issues
