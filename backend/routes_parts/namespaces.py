"""The learning namespaces: their CRUD, the learnings view and the consolidation.

Listing, creating and deleting namespaces, the read-only learnings view, and the
one-shot merge of staged candidates into the ruleset. New learning-namespace
endpoints go here.

Composed onto ``backend/routes.py``;
see this package's ``__init__``.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..routes import (
        _CONSOLIDATE_STATE,
        _CONSOLIDATING,
        _MERGE_MAX_BYTES,
        _NS_OPS_LOCK,
        _TASKS,
        _lib_host,
        _load_review_section,
        _write_review_section,
        learning,
        logger,
        require_owner_dashboard_request,
        sel,
        review_driver,
        store,
        web,
    )


async def _handle_namespaces(request: web.Request) -> web.Response:
    # fmt: off
    """GET    -> {namespaces:[{name, patterns, candidate, active}], active:[...]}
       POST   body {name}            -> create a namespace
       DELETE body {name}            -> delete a (non-default) namespace."""
    # fmt: on
    if request.method == "GET":
        # list_namespaces() walks a dir and the per-namespace loop does a
        # synchronous read_text()+parse for EACH namespace — unbounded sync IO.
        # Offload the whole build to a thread so it can't freeze the event loop.
        def _build_ns_response() -> dict:
            names = learning.list_namespaces()
            active = set(learning.get_active_namespaces())
            out = []
            for n in names:
                out.append(
                    {
                        "name": n,
                        "patterns": len(learning.list_patterns(namespace=n)),
                        "candidate": learning.candidate_count(namespace=n),
                        "active": n in active,
                    }
                )
            return {"namespaces": out, "active": sorted(active)}

        try:
            return web.json_response(await asyncio.to_thread(_build_ns_response))
        except Exception as exc:
            logger.warning("namespace list failed: %s", exc, exc_info=True)
            return web.json_response({"namespaces": [], "active": ["default"]})

    # What a delete destroys, nothing restores, so it is the machine owner's alone.
    owner_denied = await require_owner_dashboard_request(
        request, "code_review_sage.namespaces_write", host_only=request.method == "DELETE"
    )
    if owner_denied is not None:
        return owner_denied
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        return web.json_response(
            {"code": "body_not_object", "ok": False, "error": "body must be a JSON object"},
            status=400,
        )
    name = str(body.get("name", "")).strip()
    if not name:
        return web.json_response(
            {"code": "name_required", "ok": False, "error": "name required"}, status=400
        )

    # Audit namespace create/delete (filesystem ops that change the learning
    # scope). log_api_access does synchronous file IO (appends to the audit
    # ledger), so it is offloaded off the event loop. Audit failure is swallowed
    # so it can never break the response.
    async def _audit(operation: str, ok: bool) -> None:
        def _emit() -> None:
            sel().log_api_access(
                caller="code-review-sage",
                operation=operation,
                outcome="success" if ok else "denied",
                resources=f"learnings/namespaces/{name}",
            )

        try:
            await asyncio.to_thread(_emit)
        except Exception as exc:
            logger.warning("SEL audit failed for %s: %s", operation, exc)

    if request.method == "POST":
        res = await asyncio.to_thread(learning.create_namespace, name)
        await _audit("create_namespace", bool(res.get("ok")))
        return web.json_response(res, status=200 if res.get("ok") else 400)
    if request.method == "DELETE":
        # Deleting a namespace and starting a consolidation for it are mutually
        # exclusive, and BOTH sides take `_NS_OPS_LOCK` so there is no interleaving
        # to reason about. Two earlier shapes of this guard were wrong in ways worth
        # recording: a single check before the prune left a window during the
        # prune's await, and adding a SECOND check after the prune closed that
        # window but could reject the delete with the namespace already pruned from
        # the active list -- refusing the request while silently deactivating the
        # namespace it refused to delete. Holding the lock across check + prune +
        # rmtree removes the window instead of splitting it.
        async with _NS_OPS_LOCK:
            if name in _CONSOLIDATING:
                return web.json_response(
                    {
                        "code": "consolidation_in_progress",
                        "error": "a consolidation is running for this namespace — "
                        "wait for it to finish, then delete",
                    },
                    status=409,
                )

            # Delete FIRST, prune only on success -- one offloaded helper, since both
            # halves are synchronous file IO that must never run on the event loop.
            # Order matters: `delete_namespace` refuses the default namespace, an
            # invalid name, an out-of-tree path and a missing directory, and none of
            # those refusals depend on the active list. Pruning first would therefore
            # deactivate a namespace the API then reports it could not delete --
            # reviews quietly stop using it while the caller is told nothing changed.
            def _delete_then_prune() -> dict:
                res = learning.delete_namespace(name)
                if not res.get("ok"):
                    return res
                try:
                    sec = _load_review_section()
                    if name in (sec.get("active_namespaces") or []):
                        remaining = [n for n in sec["active_namespaces"] if n != name]
                        _write_review_section({"active_namespaces": remaining or ["default"]})
                except Exception:
                    logger.debug("could not prune deleted ns from active list", exc_info=True)
                return res

            res = await asyncio.to_thread(_delete_then_prune)
            if res.get("ok"):
                # The last merge outcome belongs to the namespace just removed; a
                # namespace created again under this name has not consolidated.
                _CONSOLIDATE_STATE.pop(name, None)
        await _audit("delete_namespace", bool(res.get("ok")))  # destructive rmtree
        return web.json_response(res, status=200 if res.get("ok") else 400)
    return web.json_response(
        {"code": "method_not_allowed", "error": "method not allowed"}, status=405
    )


async def _handle_learnings(request: web.Request) -> web.Response:
    """GET /api/apps/code-review-sage/learnings?namespace=<ns>

    Read-only view of a namespace's self-learning state so the dashboard can show
    what the reviewer has actually learned:
      - ``patterns``   — the consolidated heuristics reviews load (learned-patterns.md)
      - ``candidate``  — pending learnings staged during reviews, awaiting the
                         human-triggered ``learn-from-sage`` consolidation
    Both come from on-disk markdown; consolidation itself is an AI merge run via
    the skill (never a blind REST overwrite), so this endpoint deliberately does
    not mutate anything. ``?namespace=`` defaults to 'default'."""
    ns = request.query.get("namespace") or learning.DEFAULT_NAMESPACE

    def _build() -> dict:
        try:
            patterns = learning.list_patterns(namespace=ns)
        except Exception:
            patterns = []
        try:
            candidate = learning.list_candidate(namespace=ns)
        except Exception:
            candidate = []
        state = dict(_CONSOLIDATE_STATE.get(ns) or {})
        return {
            "namespace": ns,
            "patterns": patterns,
            "candidate": candidate,
            "consolidating": bool(state.get("running")),
            "consolidate_error": state.get("error"),
        }

    try:
        # Namespace-scoped file reads + markdown parse are synchronous IO — keep
        # them off the shared gateway event loop.
        return web.json_response(await asyncio.to_thread(_build))
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("learnings view failed for ns=%s: %s", ns, exc, exc_info=True)
        return web.json_response(
            {
                "namespace": ns,
                "patterns": [],
                "candidate": [],
                "consolidating": False,
                "consolidate_error": None,
            }
        )


def _without_fence(text: str) -> str:
    """*text* with one surrounding Markdown code fence removed, when it has one."""
    lines = text.strip().splitlines()
    if len(lines) >= 2 and lines[0].startswith("```") and lines[-1].strip() == "```":
        return "\n".join(lines[1:-1])
    return text


async def _consolidate_bg(ns: str) -> None:
    """Run the one-shot AI merge, then apply it deterministically.

    Both files go to the model in the prompt and the merged ruleset comes back as
    its reply (``ctx.turns.run_oneshot``: a tool-less turn the gateway gates and
    admits, its reply passed through the gateway's credential pass). This app hands
    the reply to ``learning.consolidate_apply``, which refuses empty content. The
    model never writes ``learned-patterns.md`` itself, so a truncated or chatty turn
    cannot destroy the ruleset — it just fails to produce a merge.
    """
    try:
        ns_dir = await asyncio.to_thread(learning._namespace_dir, ns, None)
        live = await asyncio.to_thread(learning.common_file, None, ns)
        cand = await asyncio.to_thread(learning.candidate_file, None, ns)
        # The candidates this merge is allowed to consume, captured BEFORE the
        # merge runs. A review that stages a learning while the merge is in flight
        # must not have it cleared by that merge — the model never saw it, so it is
        # not represented in the merged ruleset and a blanket clear would destroy
        # the only copy. Each entry's equivalence key and `seen` count, not a set of
        # ids: the COUNT is what tells clear_candidate how many sightings this merge
        # is entitled to drop, so one staged again mid-merge is kept.
        cand_ids = await asyncio.to_thread(learning.candidate_snapshot, None, ns)
        # Both read without following a link, and capped like the merge itself.
        live_md = await asyncio.to_thread(
            lambda: store.read_text_nolink(live, ns_dir, max_bytes=_MERGE_MAX_BYTES)
        )
        cand_md = await asyncio.to_thread(
            lambda: store.read_text_nolink(cand, ns_dir, max_bytes=_MERGE_MAX_BYTES)
        )
        # A file that is there but reads as nothing (a planted link, over the cap, not
        # UTF-8) would reach the model as empty: the merge would then replace the
        # ruleset, or clear candidates it never saw. Merge only what was read whole.
        unread = [
            name
            for path, text, name in ((live, live_md, "ruleset"), (cand, cand_md, "candidates"))
            if text is None
            and await asyncio.to_thread(lambda p=path: p.exists() or store._is_link(p))
        ]
        if unread:
            _CONSOLIDATE_STATE[ns] = {
                "running": False,
                "error": f"the {' and the '.join(unread)} could not be read whole; "
                "the ruleset and the staged candidates are unchanged",
            }
            return

        turns = _lib_host.seam("turns")
        oneshot = getattr(turns, "run_oneshot", None)
        if not callable(oneshot):
            _CONSOLIDATE_STATE[ns] = {
                "running": False,
                "error": "this Kiro Crew gives the app no one-shot agent turn; "
                "the ruleset is unchanged",
            }
            return
        try:
            reply = await oneshot(
                review_driver.build_consolidation_task(ns, live_md or "", cand_md or ""),
                label="consolidate",
            )
        except Exception as exc:  # noqa: BLE001 - any failed turn leaves the ruleset
            _CONSOLIDATE_STATE[ns] = {
                "running": False,
                "error": store.redact_text(str(exc) or type(exc).__name__)
                + "; the ruleset and the staged candidates are unchanged",
            }
            return
        merged = _without_fence(reply if isinstance(reply, str) else "")
        if len(merged.encode("utf-8")) > _MERGE_MAX_BYTES:
            merged = ""

        if not merged.strip():
            _CONSOLIDATE_STATE[ns] = {
                "running": False,
                "error": "the merge produced no ruleset; the ruleset is unchanged",
            }
            return

        # Non-empty is not the same as usable. The merge is an LLM, so it can answer
        # in prose ("nothing to merge here") instead of the pattern format. That
        # text is non-empty, so the emptiness check above passes it through, and
        # consolidate_apply would then replace the ENTIRE ruleset with commentary
        # and clear the staged candidates that were the only copy of the pending
        # learnings. Require at least one parseable pattern.
        if not await asyncio.to_thread(learning.parse_patterns, merged):
            _CONSOLIDATE_STATE[ns] = {
                "running": False,
                "error": (
                    "the merge produced no recognizable patterns; "
                    "the ruleset and the staged candidates are unchanged"
                ),
            }
            return

        # No existence re-check here on purpose. Every learning writer mkdirs its
        # parents, so a late apply WOULD resurrect a deleted namespace -- but the
        # `_CONSOLIDATING` claim already brackets this task's entire lifetime: the
        # handler adds it before its first await and only this function's `finally`
        # releases it, and the delete handler refuses with 409 for that whole span.
        applied = await asyncio.to_thread(learning.consolidate_apply, merged, None, ns, cand_ids)
        _CONSOLIDATE_STATE[ns] = {
            "running": False,
            "error": None if applied.get("ok") else str(applied.get("error") or "merge rejected"),
            "patterns_now": applied.get("patterns_now"),
            "consolidated_from_candidate": applied.get("consolidated_from_candidate"),
        }
    except Exception as exc:
        logger.exception("consolidation failed for ns=%s", ns)
        _CONSOLIDATE_STATE[ns] = {"running": False, "error": str(exc)}
    finally:
        _CONSOLIDATING.discard(ns)


async def _handle_consolidate(request: web.Request) -> web.Response:
    """POST .../learnings/consolidate — merge staged candidates into the ruleset.

    The merge is a judgment call (is this candidate already covered? do two rules
    collapse?), so it runs as one tool-less agent turn (``ctx.turns.run_oneshot``).
    The APPLY is deterministic and refuses empty content, which is what keeps a bad
    merge from wiping the reviewer's memory.
    """
    owner_denied = await require_owner_dashboard_request(request, "code_review_sage.consolidate")
    if owner_denied is not None:
        return owner_denied
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    ns = str(body.get("namespace") or learning.DEFAULT_NAMESPACE)
    if not (ns == learning.DEFAULT_NAMESPACE or learning._is_valid_ns_name(ns)):
        return web.json_response(
            {"code": "invalid_namespace", "error": f"invalid namespace {ns!r}"}, status=400
        )
    # Claim the namespace BEFORE the first await. Checking membership and then
    # awaiting the staged count left a window where two concurrent requests for
    # one namespace both passed the guard, then both dispatched a merge against
    # the same scratch path — the second overwriting or unlinking the first's
    # output. The check-and-add below has no await between its two halves, so on
    # the single event loop it is atomic; the claim is given back on every early
    # return.
    async with _NS_OPS_LOCK:
        if ns in _CONSOLIDATING:
            return web.json_response(
                {
                    "code": "consolidation_in_progress",
                    "error": "a consolidation is already running for this namespace",
                },
                status=409,
            )
        # Taken under the lock so an in-flight DELETE cannot land between this
        # check and the claim; the delete handler holds the same lock across its
        # whole check + prune + rmtree.
        _CONSOLIDATING.add(ns)
    try:
        staged = await asyncio.to_thread(learning.candidate_count, None, ns)
    except Exception:
        _CONSOLIDATING.discard(ns)
        raise
    if staged == 0:
        _CONSOLIDATING.discard(ns)
        return web.json_response(
            {
                "code": "nothing_to_consolidate",
                "error": "nothing to consolidate — no learnings are staged",
            },
            status=409,
        )

    _CONSOLIDATE_STATE[ns] = {"running": True, "error": None}
    # Strong ref, as with the review and post paths: a collected merge task would
    # leave `_CONSOLIDATING` claimed with nothing to release it, locking this
    # namespace out of consolidation until a restart.
    task = asyncio.create_task(_consolidate_bg(ns))
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return web.json_response({"ok": True, "namespace": ns, "staged": staged, "running": True})
