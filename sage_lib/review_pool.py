#!/usr/bin/env python3
"""Review executor: each review task is one unattended pooled turn of the reviewer agent.

A review runs on the gateway's own turn pool (``ctx.turns.pool()``, App Kit level 38,
run unattended at level 44), never on a runtime this app starts:

  * **One session per task.** Each dispatch gets a session of its own, which the
    gateway destroys when the task ends, so one review never leaks context into
    another. A review asked to stay resumable (``keep_session_key``) keeps its
    transcript, recorded by the gateway as this app's own turn, and its record id is
    kept beside the run (``sage_lib/followup.py``) for the follow-up chat.
  * **This app's own reviewer agent** (``agents/code-review-sage-reviewer.json``),
    whose tools are a read and a search and nothing else, run unattended inside the
    task's work dir (``sage_lib/workspace.py``), which the app's own code prepared:
    the change, its learned patterns, its rule pack and the ruleset. A call is
    approved without a prompt only on the task's allowlist (:data:`REVIEW_TOOLS`),
    with every path it touches inside that work dir, and where the owner's policy
    does not deny it; every other call is refused, never asked, and every allow and
    refusal is in the gateway's Security Event Log. No shell, no ``gh``, no write.
  * **The gateway's checks in front.** The spawn ceiling, Shared Crew admission as
    Crew automation, the hook gate and the agent's registered spec are the
    gateway's, and the engine is its too: an unattended task runs only on an engine
    whose permission requests are known (KAS), so on any other engine the gateway
    refuses the task before a session opens and this module words it
    (:class:`ReviewEngineUnsupported`).
  * **Bounded concurrency.** The gateway holds one bound per app, which this module
    sets from ``review.max_concurrent`` (default 5, ceiling ``MAX_CONCURRENT_CEIL`` =
    30). The app's review route runs one review at a time, so the width bounds a
    review overlapping other pool work, never reviews against each other.
  * **Per-session model and effort.** ``review.model`` (``""`` is the session's own
    default) and ``review.effort`` go to the pool, which checks both; nothing here
    names a model.
  * **The progress feed.** Each tool the reviewer calls reaches the caller's
    ``on_activity`` as the gateway's redacted title and step count, never the tool's
    input or output.

The executor is async; the (synchronous, threaded) review driver bridges to it via
``asyncio.run_coroutine_threadsafe`` on the gateway event loop
(:func:`make_sync_dispatch`). See ``backend/routes_parts/review_runs.py``.
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Callable, Optional

from . import _host, followup, store

logger = logging.getLogger(__name__)

# ── Tunables (resource limits live here for easy future updates) ──
MAX_CONCURRENT = 5        # default max pool sessions at once (config: review.max_concurrent)
MAX_CONCURRENT_CEIL = 30  # hard ceiling on review.max_concurrent (the gateway's own ceiling)
DEFAULT_TASK_TIMEOUT = 5400.0   # 90 min per review turn: the single-pass review is ONE
#   heavier turn (design + all code dimensions), and a large pull request needs the
#   headroom; the unattended grant lives as long as the turn plus a minute.

#: This app's own reviewer agent (``agents/code-review-sage-reviewer.json``). Its name
#: is also what ``permissions.chatLaunch`` declares for the follow-up chat.
REVIEW_AGENT = "code-review-sage-reviewer"

#: The reviewer's allowlist, in the agent spec's vocabulary: read and search, the two
#: built-ins its spec declares. Each call is approved unattended only inside the
#: task's work dir.
REVIEW_TOOLS: tuple[str, ...] = ("fs_read", "grep")

#: The pool's task label (``<app>-<label>-<hex>`` session keys).
REVIEW_LABEL = "review"

#: The reasoning-effort levels a person may pick. The pool checks the level again
#: against the gateway's own list and refuses one it does not know. "" inherits the
#: model's default.
VALID_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
_DEFAULT_EFFORT = ""

#: Words that mark the gateway's refusal of an unattended task because of the engine
#: it would run on, as its own refusal states them. The gateway decides by the
#: engine's positive identity; this module only picks the message a person reads.
_ENGINE_REFUSALS = (
    "runs only on a harness whose permission requests are known",
    "its agent runs only on the KAS or Kiro backend",
)
#: The gateway's refusal of an unattended task whose reads Kiro CLI would run unasked.
_UNASKED_READ_REFUSAL = "run without a permission request on this harness"

ENGINE_UNSUPPORTED_MESSAGE = (
    "Code Review Sage cannot review on this engine yet. A review runs on KAS, Kiro "
    "Crew's default engine: set the agent backend (agent.acp_backend) to kas, or "
    "remove the setting, and start the review again."
)
KIRO_CLI_UNSUPPORTED_MESSAGE = (
    "Code Review Sage cannot review on Kiro CLI: Kiro CLI reads files without asking, "
    "so a review there cannot be held to its own folder while nobody watches. A review "
    "runs on KAS, Kiro Crew's default engine: set the agent backend (agent.acp_backend) "
    "to kas, or remove the setting, and start the review again."
)
_NO_TURNS_MESSAGE = (
    "the reviewer cannot run: this Kiro Crew gives the app no unattended agent turns "
    f"(App Kit level {_host.REQUIRED_SDK_LEVEL} or later, with permissions.agentTurns "
    "and permissions.unattended, is needed)"
)


class ReviewRuntimeUnavailable(RuntimeError):
    """The reviewer cannot start on this gateway; the message says why."""


class ReviewEngineUnsupported(ReviewRuntimeUnavailable):
    """The gateway refused the task because of the engine it would run on."""

    code = "review_engine_unsupported"


def engine_refusal_message(reason: str) -> str:
    """The message for a gateway refusal *reason*, or ``""`` when it is not the engine's."""
    if _UNASKED_READ_REFUSAL in reason:
        return KIRO_CLI_UNSUPPORTED_MESSAGE
    if any(words in reason for words in _ENGINE_REFUSALS):
        return ENGINE_UNSUPPORTED_MESSAGE
    return ""


def _get_review_settings() -> dict:
    """Read user-configured model and effort from config.json → review section.
    Returns {"model": str|None, "effort": str}. None model = the session's default;
    "" effort = inherit the model/provider default."""
    try:
        cfg = store.load_config()
        review = cfg.get("review", {})
        model = review.get("model") or None
        effort = review.get("effort", _DEFAULT_EFFORT)
        if effort and effort not in VALID_EFFORTS:  # "" is valid (= inherit)
            effort = _DEFAULT_EFFORT
        return {"model": model if isinstance(model, str) else None, "effort": effort}
    except Exception:
        return {"model": None, "effort": _DEFAULT_EFFORT}


def effective_max_concurrent() -> int:
    """Configured bound of this app's pooled turns (config: ``review.max_concurrent``).

    Defaults to ``MAX_CONCURRENT`` (5) and is clamped to ``[1, MAX_CONCURRENT_CEIL]``;
    the gateway holds it to its own ceiling again."""
    try:
        cfg = store.load_config()
        val = int((cfg.get("review") or {}).get("max_concurrent", MAX_CONCURRENT))
    except Exception:
        val = MAX_CONCURRENT
    return max(1, min(val, MAX_CONCURRENT_CEIL))


def reviewer_info() -> dict:
    """Resolved reviewer identity for display in the dashboard: the agent, the model
    the review asks for (``""`` is the session's default) and the effort."""
    settings = _get_review_settings()
    return {
        "agent": REVIEW_AGENT,
        "model": settings.get("model") or "",
        "effort": settings.get("effort", _DEFAULT_EFFORT),
        "model_source": "config" if settings.get("model") else "agent-default",
    }


def _turns() -> Any | None:
    """The bound context's ``ctx.turns`` when it offers the pool, else ``None``."""
    turns = _host.seam("turns")
    return turns if callable(getattr(turns, "pool", None)) else None


def runtime_preflight() -> str:
    """``""`` when a reviewer task could start here, else the reason it cannot.

    Read-only: it asks only whether the gateway offers this app unattended pooled
    turns. The engine is judged by the gateway when the task is offered, before any
    session opens (:class:`ReviewEngineUnsupported`).
    """
    return "" if _turns() is not None else _NO_TURNS_MESSAGE


def _refusal_text(exc: BaseException) -> str:
    return str(exc) or type(exc).__name__


class ReviewPool:
    """Code Review Sage's review executor over the gateway's turn pool.

    Holds no runtime and no session: each :meth:`send` is one pooled task, and the
    gateway opens, gates and destroys its session. ``begin_batch``/``end_batch``
    bracket a run so a settings change to ``review.max_concurrent`` takes effect at
    the next one.
    """

    def __init__(self, max_workers: Optional[int] = None) -> None:
        self._auto_max = not max_workers
        self._max = int(max_workers) if max_workers else effective_max_concurrent()
        self._max = max(1, min(self._max, MAX_CONCURRENT_CEIL))
        self._active = 0
        self._batches = 0
        self._closed = False

    async def begin_batch(self) -> None:
        """Open a review batch: refuses on a gateway with no pool, reads the bound."""
        if self._closed:
            raise RuntimeError("ReviewPool is shut down")
        reason = runtime_preflight()
        if reason:
            raise ReviewRuntimeUnavailable(reason)
        if self._auto_max:
            self._max = await asyncio.to_thread(effective_max_concurrent)
        self._batches += 1

    async def end_batch(self) -> None:
        """Close a review batch."""
        self._batches = max(0, self._batches - 1)

    async def send(
        self,
        task: str,
        timeout: float = DEFAULT_TASK_TIMEOUT,
        on_activity: Callable[[str, int], None] | None = None,
        keep_session_key: str | None = None,
        *,
        work_dir: str | Path | None = None,
    ) -> str:
        """Run one review task as an unattended pooled turn; return the reviewer's reply.

        *work_dir* is the task's folder under the app's data directory, prepared by
        ``sage_lib/workspace.py``; the reviewer's every call is held to it.
        ``keep_session_key`` (``<run_id>:<change_id>``) keeps the turn resumable: the
        gateway records its transcript as this app's own, and the record id is
        written beside the run. A failed record is not a review failure.

        Raises :class:`ReviewEngineUnsupported` when the gateway refuses the engine,
        :class:`ReviewRuntimeUnavailable` when it offers no pool, and the pool's own
        errors otherwise (a refusal, ``asyncio.TimeoutError``, admission).
        """
        if self._closed:
            raise RuntimeError("ReviewPool is shut down")
        turns = _turns()
        if turns is None:
            raise ReviewRuntimeUnavailable(_NO_TURNS_MESSAGE)
        if work_dir is None:
            raise ValueError("a review task names its work dir")
        settings = await asyncio.to_thread(_get_review_settings)
        pool = turns.pool(max_concurrent=self._max)

        def _on_event(event: Any) -> None:
            if on_activity is None:
                return
            try:
                on_activity(str(getattr(event, "title", "") or ""), int(getattr(event, "step", 0)))
            except Exception:
                logger.debug("activity callback failed", exc_info=True)

        self._active += 1
        try:
            done = await pool.run(
                task,
                agent=REVIEW_AGENT,
                label=REVIEW_LABEL,
                work_dir=str(work_dir),
                model=settings.get("model") or "",
                effort=settings.get("effort") or "",
                on_event=_on_event if on_activity is not None else None,
                timeout_secs=timeout,
                keep_transcript=bool(keep_session_key),
                tools=list(REVIEW_TOOLS),
                unattended=True,
            )
        except (ReviewRuntimeUnavailable, asyncio.TimeoutError, asyncio.CancelledError):
            raise
        except Exception as exc:
            message = engine_refusal_message(_refusal_text(exc))
            if message:
                raise ReviewEngineUnsupported(message) from exc
            raise
        finally:
            self._active = max(0, self._active - 1)
        stopped = str(getattr(done, "stopped", "") or "")
        if stopped:
            raise RuntimeError(f"review turn stopped at its {stopped} cap")
        resume = str(getattr(done, "resume", "") or "")
        if keep_session_key and resume:
            run_id, _, change_id = keep_session_key.partition(":")
            if run_id and change_id:
                try:
                    await asyncio.to_thread(
                        followup.write_resume, run_id, change_id, resume=resume, agent=REVIEW_AGENT
                    )
                except Exception:
                    logger.debug("could not keep the review resumable", exc_info=True)
        return str(getattr(done, "reply", "") or "")

    def stats(self) -> dict:
        return {
            "workers": self._active,
            "idle": max(0, self._max - self._active),
            "busy": self._active,
            "max": self._max,
            "batches": self._batches,
        }

    async def shutdown(self) -> None:
        """Retire the pool. The gateway owns every session and ends them itself."""
        self._closed = True


# ── Process-wide singleton (owned by the gateway backend) ──
_POOL: Optional[ReviewPool] = None


def get_pool() -> ReviewPool:
    """Lazily create and return the process-wide review pool."""
    global _POOL
    if _POOL is None or _POOL._closed:
        _POOL = ReviewPool()
    return _POOL


async def shutdown_pool() -> None:
    """Retire the singleton pool (called on app disable / gateway shutdown)."""
    global _POOL
    if _POOL is not None:
        await _POOL.shutdown()
        _POOL = None


def pool_stats() -> dict:
    """Live occupancy for the dashboard. Safe to call from a status handler --
    returns zeros (no lazy creation) when the pool hasn't started yet."""
    if _POOL is None:
        return {"workers": 0, "idle": 0, "busy": 0, "max": MAX_CONCURRENT, "batches": 0}
    return _POOL.stats()


def make_sync_dispatch(
    loop: asyncio.AbstractEventLoop,
    pool: ReviewPool,
    default_timeout: float = DEFAULT_TASK_TIMEOUT,
) -> Callable[..., dict]:
    """Build a synchronous ``(task, timeout) -> {ok, output, error}`` dispatch that
    bridges the threaded review driver to the async ``pool`` running on ``loop``.

    Each call schedules ``pool.send`` on the gateway event loop and blocks the calling
    thread until the task's turn ends. Never raises: a failure comes back in the
    ``error`` field, with ``reason`` ``review_engine_unsupported`` when the gateway
    refused the engine, so the driver's phase switch can react deterministically."""

    def dispatch(task: str, timeout: float = default_timeout,
                 on_activity: Callable[[str, int], None] | None = None,
                 keep_session_key: str | None = None,
                 work_dir: str | Path | None = None) -> dict:
        try:
            fut = asyncio.run_coroutine_threadsafe(
                pool.send(task, timeout=timeout, on_activity=on_activity,
                          keep_session_key=keep_session_key, work_dir=work_dir), loop)
            # Headroom past the task timeout so the pool's own timeout fires first.
            out = fut.result(timeout=timeout + 60)
            return {"ok": True, "output": out, "error": ""}
        except ReviewEngineUnsupported as e:
            return {"ok": False, "output": "", "error": str(e), "reason": e.code}
        except Exception as e:
            return {"ok": False, "output": "", "error": str(e) or type(e).__name__}

    return dispatch
