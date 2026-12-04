"""The review settings: model, effort, active namespaces and concurrency.

The selectable models (the dashboard's own list, ``ctx.model_list``), the model
validator, the ``review`` section read and atomic write, and the settings endpoint
with its audit. New settings go here.

Composed onto ``backend/routes.py``;
see this package's ``__init__``.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..routes import (
        _lib_host,
        atomic_write,
        learning,
        loads_user_json,
        logger,
        read_bytes_with_retry,
        require_owner_dashboard_request,
        sel,
        review_pool,
        store,
        web,
    )


# --- Settings (model / effort / active namespaces) ---------------------------
# These let the dashboard read + write the review knobs that live in config.json
# under the "review" section. The generic GET /api/apps/{name}/config already
# exposes the full config (read), so this route is the WRITE path plus a focused
# settings view that also enumerates available models, efforts, and namespaces.


#: The longest model list this page offers; the dashboard's own is far shorter.
_MAX_MODELS = 500


async def _host_models(request: web.Request) -> list[str]:
    """The model ids the dashboard's own picker offers, for the settings dropdown.

    ``ctx.model_list(request)`` (App Kit level 26) is the gateway's ``GET
    /api/models`` for the configured harness, narrowed to what the signed-in account
    is served, ``auto`` first. Its rows carry a ``model_id``, the wire id the session
    takes. Empty when the seam is missing or answers an error (a signed-out or cold
    harness); the page still offers 'Default (agent config)'.
    """
    model_list = getattr(_lib_host.bound(), "model_list", None)
    if not callable(model_list) or _lib_host.seam("model_list") is None:
        return []
    try:
        resp = await model_list(request)
    except Exception:  # noqa: BLE001 - no list is the page's own fallback
        logger.debug("code-review-sage: the model list could not be read", exc_info=True)
        return []
    if getattr(resp, "status", 500) != 200:
        return []
    try:
        rows = json.loads(getattr(resp, "text", "") or "[]")
    except (TypeError, ValueError):
        return []
    ids: list[str] = []
    for row in rows if isinstance(rows, list) else []:
        mid = row.get("model_id") if isinstance(row, dict) else row
        if isinstance(mid, str) and mid and mid not in ids and _valid_model(mid):
            ids.append(mid)
    return ids[:_MAX_MODELS]


def _valid_model(m: str) -> bool:
    """A model id is acceptable when it has the shape the dashboard's picker accepts.

    The gateway's own shape check (``is_model_picker_id``, SDK level 26); without it,
    a safe token of letters, digits and ``._-:[]/`` up to 128 characters that starts
    with a letter or a digit, as the picker's does. Whether the
    account can run the id is a question only a session answers, and the pool checks
    the id again before a review opens one.
    """
    if not isinstance(m, str) or not m:
        return False
    check = _lib_host.sdk("is_model_picker_id")
    if callable(check):
        return bool(check(m))
    return len(m) <= 128 and m[0].isalnum() and all(c.isalnum() or c in "._-:[]/" for c in m)


def _load_review_section() -> dict:
    """Read the persisted review settings (model/effort/active_namespaces)."""
    try:
        cfg = store.load_config()
    except Exception:
        cfg = {}
    review = cfg.get("review") if isinstance(cfg, dict) else None
    if not isinstance(review, dict):
        review = {}
    return {
        "model": review.get("model") or None,
        "effort": review.get("effort", ""),
        "active_namespaces": review.get("active_namespaces") or ["default"],
        "max_concurrent": review_pool.effective_max_concurrent(),
    }


def _write_review_section(patch: dict) -> dict:
    """Merge a partial review-settings patch into config.json atomically. Only
    the model/effort/active_namespaces keys are writable; everything else in the
    config is preserved. Returns the resulting review section."""
    cfg_path = store.data_dir() / "config.json"
    # Both reads go through ``read_bytes_with_retry``: on Windows a read that
    # lands inside a concurrent ``atomic_write`` replace raises a sharing-
    # violation ``PermissionError``. The first read already tolerated it; the
    # recovery re-read did not, so the PUT answered 500. This runs off
    # the loop (``asyncio.to_thread``), where the retry engages.
    try:
        cfg = loads_user_json(read_bytes_with_retry(cfg_path).decode("utf-8"))
        if not isinstance(cfg, dict):
            cfg = {}
    except (json.JSONDecodeError, OSError, FileNotFoundError):
        store.ensure_layout()
        cfg = loads_user_json(read_bytes_with_retry(cfg_path).decode("utf-8"))
    review = cfg.get("review")
    if not isinstance(review, dict):
        review = {}

    if "model" in patch:
        m = patch["model"]
        # Empty/None clears the override (inherits the system/agent default model).
        # A non-empty value is validated (the picker's own id shape) before it is
        # persisted, since it later reaches the review session as its model.
        if not m:
            review["model"] = None
        elif _valid_model(str(m)):
            review["model"] = str(m)
        else:
            raise ValueError(f"unknown or invalid model {str(m)!r}")
    if "effort" in patch:
        eff = str(patch["effort"]).lower()
        # "" = inherit the model/provider default; otherwise a concrete level.
        review["effort"] = eff if (eff == "" or eff in review_pool.VALID_EFFORTS) else ""
    if "active_namespaces" in patch:
        ns = patch["active_namespaces"]
        if isinstance(ns, list) and ns:
            avail = set(learning.list_namespaces())
            cleaned = [str(n) for n in ns if str(n) in avail]
            review["active_namespaces"] = cleaned or ["default"]
    if "max_concurrent" in patch:
        # Width of the shared pool, clamped to [1, MAX_CONCURRENT_CEIL] so an
        # unbounded value cannot saturate the host.
        try:
            mc = int(patch["max_concurrent"])
        except (TypeError, ValueError):
            raise ValueError("max_concurrent must be an integer")
        review["max_concurrent"] = max(1, min(mc, review_pool.MAX_CONCURRENT_CEIL))

    cfg["review"] = review
    # Same helper, same reasons as ``_write_runs`` -- including the retrying
    # replace this write also lacked.
    atomic_write(cfg_path, json.dumps(cfg, indent=2), restrict_to_owner=True)
    return review


async def _handle_settings(request: web.Request) -> web.Response:
    # fmt: off
    """GET  -> {settings, models, efforts, namespaces}
       PUT  body {model?, effort?, active_namespaces?} -> {ok, settings}."""
    # fmt: on
    if request.method == "GET":
        models = await _host_models(request)

        # All of this is synchronous file IO (config read + namespaces dir walk +
        # reviewer_info file read) — offload to a thread so it never blocks the
        # shared gateway event loop.
        def _build_settings_response() -> dict:
            try:
                namespaces = learning.list_namespaces()
            except Exception:
                namespaces = ["default"]
            reviewer = None
            if hasattr(review_pool, "reviewer_info"):
                try:
                    reviewer = review_pool.reviewer_info()
                except Exception:
                    reviewer = None
            return {
                "settings": _load_review_section(),
                "models": models,
                "efforts": list(review_pool.VALID_EFFORTS),
                "namespaces": namespaces,
                "reviewer": reviewer,
                "max_concurrent_max": review_pool.MAX_CONCURRENT_CEIL,
            }

        return web.json_response(await asyncio.to_thread(_build_settings_response))
    # PUT
    owner_denied = await require_owner_dashboard_request(request, "code_review_sage.settings_write")
    if owner_denied is not None:
        return owner_denied
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}

    # SEL audit for this write path: it changes security-relevant subprocess
    # config — the model/effort flow into the review worker's cli.json overlay,
    # and the active namespaces select which learnings the worker loads. Both the
    # applied write (success) AND a rejected attempt (denied, e.g. an invalid/
    # injected model) are audited. Offloaded (ledger does sync file IO); failure
    # is swallowed so it can never break the response.
    async def _audit_settings(outcome: str) -> None:
        def _emit() -> None:
            sel().log_api_access(
                caller="code-review-sage",
                operation="update_review_settings",
                outcome=outcome,
                resources="config.json#review(" + ",".join(sorted(body)) + ")",
            )

        try:
            await asyncio.to_thread(_emit)
        except Exception as exc:
            logger.warning("SEL audit failed for update_review_settings (%s): %s", outcome, exc)

    try:
        review = await asyncio.to_thread(_write_review_section, body)
        await _audit_settings("success")
        return web.json_response(
            {
                "ok": True,
                "settings": {
                    "model": review.get("model") or None,
                    "effort": review.get("effort", ""),
                    "active_namespaces": review.get("active_namespaces") or ["default"],
                    "max_concurrent": review.get("max_concurrent")
                    or review_pool.effective_max_concurrent(),
                },
            }
        )
    except ValueError as exc:
        # Bad client input (e.g. unknown model) — a 4xx, not a server fault.
        # Audit the rejected attempt (security-relevant: invalid model injection).
        await _audit_settings("denied")
        return web.json_response(
            {"code": "invalid_request", "ok": False, "error": str(exc)}, status=400
        )
    except Exception as exc:
        corr = uuid.uuid4().hex[:12]
        logger.warning("settings write failed [%s]: %s", corr, exc, exc_info=True)
        return web.json_response(
            {"code": "internal_error", "ok": False, "error": "internal error", "id": corr},
            status=500,
        )
