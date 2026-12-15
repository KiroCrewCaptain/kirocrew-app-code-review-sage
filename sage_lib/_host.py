"""Every place the review library reaches into the Kiro Crew gateway, in one module.

``sage_lib`` runs in two places. The backend imports it inside the gateway, and a
person's chat may run its scripts (``<python> sage_lib/learning.py ...``, the
``learn-from-sage`` skill) as child processes of the gateway's own interpreter. In
both, Kiro Crew is importable, and the library reaches it through two public
surfaces only:

1. **The backend SDK**, ``kiro_crew.apps.backend_sdk`` (App Kit ``api-reference.md``,
   "Backend SDK"): the gateway's own owner-only file helpers, its atomic and
   retrying writes, its link checks and pinned walk, its no-follow read, its
   outbound redaction and its GitLab host list. Each is a delegate to the control the
   gateway itself enforces, so a check tightened later reaches the app with the
   wheel. :func:`sdk` looks a name up by its spelling; on a gateway whose SDK is
   older than :data:`REQUIRED_SDK_LEVEL`, or that has no such name, it answers
   ``None`` and the caller falls back or refuses exactly as its comment says.

2. **The App Kit context** the gateway handed the backend (``ctx``), bound here by
   ``register_routes`` (:func:`bind`) so the review driver, which runs in worker
   threads no request passes through, reaches it too: the pooled reviewer turns
   (``ctx.turns``), the gateway-run ``gh`` (``ctx.github_cli``), the follow-up chat's
   preparation (``ctx.chat_launch``), the data directory and data home, and the app
   token and gateway origin the report archive and the owner notification use.
   :func:`seam` answers ``None`` for an unbound context or one below
   :data:`REQUIRED_SDK_LEVEL`, and every caller refuses its operation then.

This module names one host module, the backend SDK, lazily and by name through
``importlib``, so a missing one never breaks the load.
``tests/test_no_host_imports.py`` pins that no other module of this repository
names ``kiro_crew``.
"""

from __future__ import annotations

import importlib
import os
import threading
from pathlib import Path
from typing import Any

APP_NAME = "code-review-sage"

#: The public backend SDK package, the one host module this app names.
SDK = "kiro_crew.apps.backend_sdk"

#: The App Kit seam level that publishes every host name this app relies on. Level 44
#: added the unattended pooled turn a review runs as; every other name used here is
#: older (``ctx.chat_launch`` 40, the turn pool 38, ``ctx.github_cli`` 32,
#: ``ctx.model_list`` and ``ctx.data_home`` 26, the SDK's ``read_json_or`` and
#: ``open_create_or_existing`` 22, ``restrict_to_owner`` and the retrying writes 21,
#: the pinned walk 14, and the rest of the SDK 7).
REQUIRED_SDK_LEVEL = 44

#: The first stable Kiro Crew release at :data:`REQUIRED_SDK_LEVEL` or above (0.14.x ships
#: level 20, 0.15.0 level 59). ``app.json``'s ``minKiroCrewVersion`` names it, so a
#: registry install or update on an older Kiro Crew is refused.
MIN_KIRO_CREW_RELEASE = "0.15.0"


def too_old_message() -> str:
    """What a person reads when the bound Kiro Crew is below :data:`REQUIRED_SDK_LEVEL`."""
    return (
        f"This Code Review Sage needs Kiro Crew {MIN_KIRO_CREW_RELEASE} or later "
        f"(App Kit level {REQUIRED_SDK_LEVEL}); this Kiro Crew has App Kit level "
        f"{sdk_level(bound())}. Update Kiro Crew, then restart its gateway."
    )


def _int_level(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _sdk_module() -> Any | None:
    try:
        return importlib.import_module(SDK)
    except Exception:  # noqa: BLE001 - any import failure means "not provided"
        return None


def sdk_package_level() -> int:
    """The backend SDK's own ``SDK_LEVEL``; 0 when the package is absent."""
    return _int_level(getattr(_sdk_module(), "SDK_LEVEL", 0))


def sdk(name: str) -> Any | None:
    """The backend SDK's *name*, or ``None`` when the gateway does not provide it.

    ``None`` also for an SDK older than :data:`REQUIRED_SDK_LEVEL`, so a name is
    never taken from a build whose other seams this app cannot use. A name whose
    binding fails is not provided.
    """
    module = _sdk_module()
    if module is None or _int_level(getattr(module, "SDK_LEVEL", 0)) < REQUIRED_SDK_LEVEL:
        return None
    try:
        return getattr(module, name, None)
    except Exception:  # noqa: BLE001 - a failed lazy binding means "not provided"
        return None


class HostCapabilityMissing(RuntimeError):
    """The gateway does not provide a service this operation requires."""


def require_sdk(name: str) -> Any:
    """The backend SDK's *name*; raise :class:`HostCapabilityMissing` when absent."""
    value = sdk(name)
    if value is None:
        raise HostCapabilityMissing(
            f"this Kiro Crew does not provide {SDK}.{name} (App Kit level "
            f"{REQUIRED_SDK_LEVEL} or later is needed)"
        )
    return value


# ── the bound app context ───────────────────────────────────────────────────

_ctx: Any | None = None
_ctx_lock = threading.Lock()


def bind(ctx: Any) -> None:
    """Remember the context the gateway handed to ``register_routes``.

    Review runs reach it from places no request passes through (the background
    driver, the poster, the finished-run notification), so it is held here. A later
    context replaces an earlier one: an update or a re-enable hands a fresh one.
    """
    global _ctx
    with _ctx_lock:
        _ctx = ctx


def unbind(ctx: Any | None = None) -> None:
    """Forget the bound context (only *ctx*, when given)."""
    global _ctx
    with _ctx_lock:
        if ctx is None or _ctx is ctx:
            _ctx = None


def bound() -> Any | None:
    with _ctx_lock:
        return _ctx


def sdk_level(ctx: Any) -> int:
    """The seam level a context reports; 0 for one that predates the field."""
    return _int_level(getattr(ctx, "sdk_level", 0))


def seam(name: str) -> Any | None:
    """``ctx.<name>`` of the bound context, or ``None`` below :data:`REQUIRED_SDK_LEVEL`."""
    ctx = bound()
    if ctx is None or sdk_level(ctx) < REQUIRED_SDK_LEVEL:
        return None
    return getattr(ctx, name, None)


def data_dir() -> Path | None:
    """``ctx.data_dir`` of the bound context, or ``None`` with no context bound."""
    value = getattr(bound(), "data_dir", None)
    return Path(value) if isinstance(value, (str, os.PathLike)) else None


def data_home() -> Path | None:
    """The gateway's data home (``ctx.data_home``, level 26), or ``None`` without it."""
    if seam("data_home") is None:
        return None
    value = getattr(bound(), "data_home", None)
    return Path(value) if isinstance(value, (str, os.PathLike)) else None
