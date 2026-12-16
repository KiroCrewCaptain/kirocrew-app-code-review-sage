#!/usr/bin/env python3
"""Review driver — code-enforced single-pass review per pull request.

The clean-session-per-change guarantee is not left to the LLM. This
deterministic driver owns the dispatch:

  Review     — one isolated session per pull request reviews every changed file
               in a single pass (design reasoning is one dimension of it, not a
               separate gate) and writes the complete result record.
  Follow-up  — only when that record reports ``coverage_complete=false``, the
               driver dispatches AT MOST ONE coverage follow-up session that
               reviews the still-uncovered files and appends net-new findings.

Every session runs on the gateway's turn pool (``sage_lib/review_pool.py``): one
unattended pooled turn of this app's own reviewer agent per task, on a session of its
own that the gateway destroys when the task ends, so reviews never cross-contaminate.
Before each task this driver prepares the task's work dir with its own code
(``sage_lib/workspace.py``: the change fetched through the gateway-run ``gh``, its
learned patterns, its rule pack and the ruleset), and the reviewer only reads and
searches there. The driver hands each task to the pool via an injected ``dispatch``
callable and the call returns when that task's turn ends, with the reviewer's
response envelope -- so there is no done-flag polling, no lingering worker, and no
reaper.

The driver then builds the Focus Report deterministically. The orchestrating
session cannot review inline because the driver owns the dispatch. The per-change
*judgment* (the gate verdict and the findings) still runs in each isolated worker
session using the code-review-sage ruleset — Python enforces the structure and
the follow-up bound, not the verdict itself.

Usage:
    python3 sage_lib/review_driver.py run --changes "<pr-url>[,<pr-url>...]" [--concurrency 3]
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if __package__:
    from . import (
        adapters,
        discovery,
        followup,
        gateway_api,
        learning,
        pipeline,
        report,
        results,
        review_pool,
        store,
        worker_response,
        workspace,
    )
else:  # pragma: no cover - run as a script (`<python> sage_lib/review_driver.py`)
    if _APP_ROOT not in sys.path:
        sys.path.insert(0, _APP_ROOT)
    from sage_lib import (  # type: ignore[no-redef]
        adapters,
        discovery,
        followup,
        gateway_api,
        learning,
        pipeline,
        report,
        results,
        review_pool,
        store,
        worker_response,
        workspace,
    )

# Re-exported: tests and callers keep using `review_driver.<name>` for these.
_MAX_ENVELOPE_CANDIDATES = worker_response._MAX_ENVELOPE_CANDIDATES
_MAX_RESPONSE_BYTES = worker_response._MAX_RESPONSE_BYTES
_RESPONSE_SCHEMA = worker_response._RESPONSE_SCHEMA
_RESPONSE_VERSION = worker_response._RESPONSE_VERSION
_decode_worker_envelope = worker_response._decode_worker_envelope
_finding_counts = worker_response._finding_counts
_persist_worker_response = worker_response._persist_worker_response
_record_digest = worker_response._record_digest


def _redact(text: str) -> str:
    """Scrub credentials + exfiltration URLs from LLM-generated text before it is
    posted to an external surface (the dashboard artifact store). The gateway's
    passes, through ``store.redact_text`` (which withholds the text on a host
    without them)."""
    return store.redact_text(text)


DEFAULT_TASK_TIMEOUT = 5400  # 90 min per review turn (the governing cap — passed
#   through run_review -> _one -> dispatch -> pool.send -> the pooled turn). A single
#   thorough pass needs headroom that a 30-min cap would force-kill on large PRs.
_REPORT_ARTIFACT_TAG = "sage-report"  # tags every per-run report artifact
DEFAULT_REPORT_RETENTION = 20  # keep the N most-recent report artifacts; prune older


def _own_reports(items: object) -> list[dict]:
    """The report artifacts of a listing that THIS app created, newest first.

    Only a row whose ``created_by_app`` names this app is one: the gateway writes
    that mark from the app token that made the artifact, never from a request body,
    so a report the person or another app tagged ``sage-report``, and one this app
    made before the mark existed, are never this app's to delete.
    """
    rows = [
        a for a in (items if isinstance(items, list) else [])
        if isinstance(a, dict)
        and a.get("created_by_app") == store.APP_NAME
        and isinstance(a.get("slug"), str)
        and a.get("slug")
    ]
    return sorted(rows, key=lambda a: str(a.get("updated_at") or ""), reverse=True)


async def _prune_old_reports(keep: int) -> None:
    """Best-effort: keep only this app's N most-recent report artifacts; delete older.

    Each delete goes through the app's own namespace, which the gateway refuses
    (404) for any artifact this app did not create, so a mistake here can never
    reach the person's own artifacts.
    """
    listed = await gateway_api.list_artifacts(tag=_REPORT_ARTIFACT_TAG)
    if not listed.ok:
        logger.debug("report prune: the artifact list answered %s", listed.status)
        return
    for a in _own_reports(listed.body.get("artifacts"))[max(0, keep):]:
        gone = await gateway_api.delete_own_artifact(str(a["slug"]))
        if not gone.ok and gone.status != 404:
            logger.debug("report prune: delete answered %s", gone.status)


async def _archive_report_async(html_body: str) -> str | None:
    """Create a NEW report artifact for this run, then prune this app's old ones."""
    html_body = _redact(html_body)  # scrub LLM output before posting to the dashboard
    ts = time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime())
    slug = "sage-report-" + time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    made = await gateway_api.create_artifact(
        {
            "name": "Code Review Sage Report — " + ts,
            "content": html_body,
            "kind": "widget",
            "tags": ["cr", _REPORT_ARTIFACT_TAG],
            "slug": slug,
        }
    )
    if not made.ok:
        logger.warning("report archive refused: %s", store.redact_text(made.error))
        return None
    new_slug = made.body.get("slug") or slug
    try:
        await _prune_old_reports(DEFAULT_REPORT_RETENTION)
    except Exception:  # noqa: BLE001 - pruning is housekeeping, the archive stands
        logger.debug("report prune failed", exc_info=True)
    return str(new_slug)


def archive_report_on(loop: asyncio.AbstractEventLoop | None) -> Callable[..., str | None]:
    """The ``archiver`` a run hands :func:`run_review`, bound to the gateway's *loop*.

    The report is created with this app's own token (``=/api/artifacts``), which
    marks it as the app's own, and this app's older reports are then deleted
    through its own namespace. Returns the new slug, or ``None`` when the gateway
    could not be called or refused the create (the run keeps its in-app report).
    """

    def _archive(html_body: str, root: Path | None = None) -> str | None:
        try:
            return gateway_api.run_sync(_archive_report_async(html_body), loop)
        except Exception as exc:  # noqa: BLE001 - an archive failure keeps the report
            logger.warning("report archive failed: %s", store.redact_text(str(exc)))
            return None

    return _archive


def _default_archiver(html_body: str, root: Path | None = None) -> str | None:
    """No archive outside the gateway: there is no loop or app token to call it with."""
    return None


def archive_report(html_body: str, root: Path | None = None, *,
                   loop: asyncio.AbstractEventLoop | None = None) -> str | None:
    """Publish a report HTML body as a dashboard artifact; returns the slug or None.

    Public entry point for the backend's on-demand "share / export" route, which
    re-archives a run whose automatic archive failed. Same redaction and pruning
    as the automatic path."""
    return archive_report_on(loop)(html_body, root)


def _resolve_concurrency(explicit: int | None = None) -> int:
    """Effective driver fan-out: an explicit value wins; otherwise default to the
    worker pool's concurrency cap.

    Pool workers are direct ACP sessions (NOT ``/api/spawn`` sub-agents), so the
    gateway sub-agent cap does not apply. The app's review route passes 1, so this
    default applies only to the standalone CLI. The pool also hard-caps concurrency
    itself, so this only governs how many tasks the driver offers it."""
    if explicit and explicit > 0:
        return max(1, int(explicit))
    return max(1, review_pool.effective_max_concurrent())


def _cid(link: str) -> str:
    """Derive the change id from a GitHub PR link — filesystem-safe. A PR URL ->
    ``GH-<owner>-<repo>-<n>`` (matching the id ``adapters.parse_github_payload``
    records, so the response and the driver's destination name the same change);
    otherwise a sanitized fallback (never a raw URL, which is not a valid
    filename)."""
    try:
        host, owner, repo, number = pipeline.adapters.github_pr_ref(link)
        return pipeline.adapters.github_change_id(owner, repo, number, host=host)
    except pipeline.adapters.AdapterParseError:
        return results.safe_change_id(link)


def change_id_for(link: str) -> str:
    """Public alias for the change-id derivation. The app backend uses this to
    store the SAME key the driver writes progress under on the run record, so the
    dashboard can align each row with its live phase (queued/gating/deep/done/failed)
    and render a human label. Keeping this in one place prevents the frontend from
    re-deriving the id (and drifting from the backend's sanitization, e.g. an owner
    hyphen becoming an underscore)."""
    return _cid(link)


def reviewed_key_for(link: str) -> str:
    """Collision-free key for the durable reviewed-index (``reviewed.json``).

    Separate from ``change_id_for``: the change-id is also an on-disk filename and
    is therefore lossily sanitized (``-`` -> ``_``), which let two different repos
    (``acme/service-api`` vs ``acme/service_api``) with the same PR number collide
    on one dedup key and skip a requested review. The reviewed-index key never
    names a file, so it uses the lossless canonical identity instead. Falls back to
    the sanitized change-id for a non-PR link (defensive; repo-review only ever
    feeds real PR URLs from ``list_open_prs``)."""
    try:
        host, owner, repo, number = pipeline.adapters.github_pr_ref(link)
        return pipeline.adapters.github_review_key(owner, repo, number, host=host)
    except pipeline.adapters.AdapterParseError:
        return results.safe_change_id(link)


def _confirmed_host(link: str) -> str:
    """The link's validated GitHub host, or ``""`` for a bare legacy change
    token that names no host at all.

    FAILS CLOSED: raises ``AdapterError`` when the link NAMES a host that does
    not (re)validate against ``allowed_hosts()`` — e.g. a GitHub Enterprise
    host removed from ``github_hosts`` between run start and the work dir's
    fetch, or an unreadable config. Fetching or posting for such a link would let
    its ``gh`` calls default to PUBLIC github.com and cross GitHub instances
    (fetching from, or posting an internal enterprise draft onto, a public
    same-slug PR). A token that names no host (``CR-1``) has no instance to
    cross to, so it keeps the legacy default path: ``""`` here
    means "no host named", never "failed to resolve" — those two cases are
    deliberately NOT allowed to look identical."""
    try:
        return pipeline.adapters.github_pr_ref(link)[0]
    except pipeline.adapters.AdapterError:
        if pipeline.adapters.link_names_a_host(link):
            raise
        return ""


def build_consolidation_task(namespace: str, live_md: str, candidate_md: str) -> str:
    """Prompt for the one-shot merge that turns staged candidates into the ruleset.

    The judgment is the model's: whether a candidate is already covered, whether
    two rules should collapse into one, and how to phrase the survivor. The
    mechanics are not: both files are handed over in the prompt, the merged ruleset
    comes back as the reply, and the caller applies it through
    ``learning.consolidate_apply``, which refuses empty content. That split is why a
    bad merge cannot silently wipe the ruleset.
    """
    return (
        "You are consolidating Code Review Sage's learned-pattern ruleset for the "
        f"namespace {namespace!r}. This is a one-shot merge, not a review. You have no "
        "tools; everything you need is below.\n"
        "Rules for the merge:\n"
        "  1. Keep every current pattern unless a candidate genuinely supersedes "
        "it — this file IS the reviewer's memory, so dropping a rule loses a "
        "lesson permanently. Deletion needs a reason you could defend.\n"
        "  2. Collapse duplicates and near-duplicates into ONE sharper rule. "
        "Several candidates often come from the same incident.\n"
        "  3. Each pattern is a single high-level, code-agnostic heuristic: a "
        "title plus one paragraph of guidance. Strip the incident anecdote, the "
        "repo name, the PR number and any code sample — if a rule needs an "
        "example to be understood it is underspecified, so sharpen the wording "
        "instead.\n"
        "  4. Preserve the exact on-disk format, one block per pattern:\n"
        "     ### <title> <!-- scope:common --> <!-- impact:high|medium|low --> "
        "<!-- added:<ISO8601Z> -->\n"
        "     <one paragraph of guidance on a single line>\n"
        "  5. Keep the file's leading markdown header.\n"
        "  6. A candidate header may end in <!-- seen:N --> <!-- last:<ISO8601Z> -->: "
        "how often that lesson was staged. Weigh it, but never write either "
        "comment into the merged file.\n"
        "Your reply is the merged ruleset file itself and NOTHING else: no "
        "commentary, no summary, no Markdown fence.\n"
        "===== CURRENT ruleset (what reviews load today) =====\n"
        + live_md
        + "\n===== PENDING candidates (staged, not yet used) =====\n"
        + candidate_md
        + "\n===== end ====="
    )


def _workspace_brief() -> str:
    """What the reviewer's folder holds, as every review prompt names it."""
    return (
        "Your current folder holds everything this review needs, prepared by the app. "
        "Read it with your file-read tool and search it with your search tool. You "
        "have no shell and no other tool, and any call that reaches outside this "
        "folder is refused: do not try one.\n"
        f"  * `{workspace.RULESET_FILE}`: the `sage-review` skill, your review "
        "ruleset. Follow it, EXCEPT its shell commands: the app has already done "
        "them for you (the self-heal, loading the learned patterns, resolving the "
        "rule pack, fetching and normalizing the change), and you stage a learning "
        "in your response instead of running a script.\n"
        f"  * `{workspace.CHANGE_FILE}`: the change as a ReviewTarget (title, "
        "description, revision, target branch, the changed paths, is_fix), its "
        "deterministic blast-radius signals and the adapter's warnings.\n"
        f"  * `{workspace.DIFF_FILE}`: every changed file's diff, one `diff --git` "
        "section per file. Read it in ranges when it is long.\n"
        f"  * `{workspace.PATTERNS_FILE}`: the learned patterns of the active "
        "namespaces; treat them as additional review heuristics.\n"
        f"  * `{workspace.RULE_PACK_FILE}`, only when `{workspace.CHANGE_FILE}` lists "
        "it under `files`: the repository's rule pack; apply it as additional "
        "rules.\n"
    )


logger = logging.getLogger(__name__)


def _forget_followup(run_id: str, change_id: str) -> None:
    """Drop this review's kept transcript, best-effort."""
    try:
        followup.forget(run_id, change_id)
    except Exception:  # pragma: no cover - never break the review
        logger.debug("dropping the kept review transcript failed", exc_info=True)


def _accepts_kwarg(dispatch: Callable[..., Any], name: str) -> bool:
    """Whether a dispatch callable accepts the keyword ``name``.

    Inspected rather than probed with try/except TypeError, which would also
    swallow a TypeError raised from INSIDE the dispatcher and silently downgrade
    the feature. Keeps injected test fakes and older dispatchers working: an
    unsupported keyword is simply not passed.
    """
    try:
        return name in inspect.signature(dispatch).parameters
    except (TypeError, ValueError):
        return False


def _accepts_activity(dispatch: Callable[..., Any]) -> bool:
    """Whether a dispatch callable takes the ``on_activity`` reporter."""
    return _accepts_kwarg(dispatch, "on_activity")


def build_review_task(change_link: str, *, change_id: str = "", capability: str = "") -> str:
    """Single-pass review prompt: ONE isolated session does the WHOLE review —
    design reasoning AND every code-level dimension — in a single turn, and returns
    the complete result record (phase1 design fields + findings + counts +
    ship_summary + a coverage signal). Design is one dimension of the review, not a
    separate gated stage; the driver runs neither a gate turn nor a convergence
    loop. The session RECORDS findings only — it never posts (the driver builds the
    Python-redacted bodies and posts them itself, through the gateway)."""
    return (
        "You are a Code Review Sage reviewer running in an ISOLATED, CLEAN session, "
        "unattended. Do the COMPLETE review of EXACTLY ONE change in a SINGLE thorough "
        "pass: "
        + change_link
        + ". There is NO separate gate and NO follow-up round — cover "
        "everything now, carefully, at maximum thinking effort.\n"
        + _workspace_brief()
        + "Follow the ruleset's per-change review:\n"
        "  1. Read the ruleset, the change, the learned patterns and, when listed, "
        "the rule pack.\n"
        "  2. Review the diff against the description and the blast radius; read the "
        "whole diff, not a sample.\n"
        "  3. The change is already fetched and normalized: review what the folder "
        "holds, and nothing you would have to fetch.\n"
        "  4. DESIGN dimension (THINK DEEPLY — highest leverage): work the change "
        "through the skill's `Deep design reasoning` lenses (architectural fit, "
        "contract/data evolution, alternatives & proportionality, failure modes, "
        "root-cause vs symptom) as consequence chains; the weakest applicable lens "
        "sets design_risk. Produce gate_verdict (PASS|CONCERNS|BLOCK — BLOCK is ONLY "
        "for a genuine DESIGN defect: no real problem, wrong/over-engineered fix, or a "
        "clearly better alternative ignored; a large blast radius / high criticality "
        "is NEVER on its own a BLOCK), design_risk, criticality, and — ONLY on "
        "CONCERNS/BLOCK — a straightforward, direct design_headline (issue + "
        "recommended direction, no hedging; empty on PASS), plus problem (one "
        "sentence), why_it_matters (one or two SHORT lines), and solution_assessment "
        "(a few 'Label: text' facets on SEPARATE LINES).\n"
        "  5. CODE dimensions: walk EVERY changed hunk against ALL 9 code-level "
        "dimensions + self-critique (Filter/Merge/Sharpen/Stabilize) -> surviving "
        "🔴/🟡 findings. Severity three-tier: 🔴 must-fix (breaks now OR a latent "
        "high-probability/high-impact 'have-to-fix' — do NOT downgrade to 🟡 just "
        "because it works today); 🟡 should-fix; drop nice-to-haves. Keep first-class: "
        "STRICT bidirectional description<->diff fidelity (no phantom claims, no "
        "undocumented change) and an explicit threat chain on every security finding "
        "(entry point -> trust boundary -> exploit -> impact). A design CONCERNS/BLOCK "
        "is ALSO expressed as a finding so it reaches the author.\n"
        "  6. COVERAGE self-check (the driver relies on this): before emitting, "
        "enumerate every changed FILE and confirm you reviewed each against all "
        "dimensions. Set `files_covered` to the list of changed file paths you "
        "actually reviewed, and `coverage_complete` to true ONLY if that list covers "
        "every changed file — otherwise set it false (the driver will run ONE "
        "targeted follow-up on the remainder). Do not pad the list; report honestly.\n"
        "  7. RECORD ONLY — do NOT post anything and do NOT write any file. "
        "Your final response MUST be one JSON object and nothing else (no Markdown fence or "
        'prose): {"schema": "'
        + _RESPONSE_SCHEMA
        + '", "version": '
        + str(_RESPONSE_VERSION)
        + ', "capability": "'
        + capability
        + '", "change_id": "'
        + change_id
        + '", "record": {...}}. The exact capability and change_id above are '
        "driver-issued and must be echoed exactly. Put the complete result record in `record`: "
        "phase1 (gate_verdict, design_risk, criticality, design_headline, problem, "
        "why_it_matters, solution_assessment) + blast_radius; `findings` (each with "
        "file, line, severity 🔴/🟡, dimension, headline, observation, consequence, "
        "suggestion, snippet, lang); `counts` {red,yellow}; `ship_summary` (ONE straightforward "
        "line: good-to-ship + reason when there are no 🔴, or not-ready + the "
        "must-fix/design reason otherwise); `files_covered`; `coverage_complete`; "
        "deep_reviewed=true. The driver builds the redacted bodies and posts them "
        "itself; nothing you write reaches the pull request directly. "
        "You do NOT supply the change-identity fields -- schema, version, "
        "change_id, platform, repo_identity: the driver binds those onto the "
        "record from the change it is reviewing, so omit them from `record` "
        "and put only the review content above there.\n"
        "     `headline` is the finding's CONCLUSION in ONE sentence under about 100 "
        "characters: what is actually wrong, stated directly. It is the only line a "
        "reader is guaranteed to see, so it must stand alone — no hedging, no leading "
        "severity word, no file path or line number (those are separate fields), and "
        "not merely the first sentence of `observation` restated. `observation` then "
        "carries the evidence, `consequence` the chain of harm, `suggestion` the fix.\n"
        "  8. If this change is itself a FIX (is_fix), run INLINE miss-analysis "
        "(learn-from-sage) as far as the diff and description allow: which "
        "dimension was blind, and what check would have caught this class? When it "
        "passes the quality gate (general, non-trivial, fits a dimension), add ONE "
        'top-level `"learning"` object beside `record` in the same response: '
        '{"title": "<one line>", "guidance": "<one paragraph>", "scope": "common", '
        '"impact": "high|medium|low"}. The app stages it as a candidate (source '
        "fix_introduce); it is NOT applied to the live ruleset until a human "
        "consolidates.\n"
        "Do NOT spawn further subagents. Execute; do not ask questions."
    )


def build_review_followup_task(
    change_link: str,
    *,
    change_id: str = "",
    capability: str = "",
    base_digest: str = "",
    base_record: dict | None = None,
) -> str:
    """Bounded coverage backstop — dispatched AT MOST ONCE, and only when the single
    review reported ``coverage_complete=false``. It reviews the STILL-UNCOVERED
    changed files and APPENDS only net-new findings (never repeats/removes existing
    ones), then marks coverage complete. It runs at most one targeted pass,
    signal-driven, not count-delta-driven."""
    base_record_json = json.dumps(base_record or {}, sort_keys=True, separators=(",", ":"))
    return (
        "You are a Code Review Sage reviewer running in an ISOLATED, CLEAN session, "
        "unattended. A prior pass reviewed EXACTLY ONE change: " + change_link + " but "
        "reported INCOMPLETE file coverage (coverage_complete=false). The immutable "
        "prior-record digest is `" + base_digest + "`; its authoritative JSON is `"
        + base_record_json + "`.\n"
        + _workspace_brief()
        + "Follow the ruleset's per-change review:\n"
        "  1. Read the ruleset, the change, the learned patterns and, when listed, "
        "the rule pack. The driver retains the prior record; do not write any file.\n"
        "  2. Review ONLY the changed files NOT already in `files_covered`, against "
        "ALL 9 code dimensions AND the design lenses, with the same three-tier "
        "severity (🔴/🟡, drop nice-to-haves) and the description<->diff fidelity + "
        "security threat-chain checks.\n"
        "  3. RECORD ONLY — APPEND only NET-NEW findings (do NOT repeat, reword, or "
        "remove any already-recorded finding); each carries the SAME fields as the "
        "first pass (file, line, severity, dimension, headline, observation, "
        "consequence, suggestion, snippet, lang), where `headline` is the finding's "
        "conclusion in ONE sentence under about 100 characters; recompute `counts` "
        "{red,yellow} over "
        "the FULL list; refresh `ship_summary`; extend `files_covered` to include "
        "every changed file and set `coverage_complete=true`; preserve every first-pass "
        "metadata field, including revision.\n"
        "  4. Your final response MUST be one JSON object and nothing else (no Markdown "
        'fence or prose): {"schema": "'
        + _RESPONSE_SCHEMA
        + '", "version": '
        + str(_RESPONSE_VERSION)
        + ', "capability": "'
        + capability
        + '", "change_id": "'
        + change_id
        + '", "base_digest": "'
        + base_digest
        + '", "record": {...}}. '
        "Echo the exact driver-issued capability, change_id, and base_digest. `record` must "
        "retain every prior finding unchanged and append only new findings. "
        "As in the first pass, do NOT supply the change-identity fields "
        "(schema, version, change_id, platform, repo_identity): the driver binds "
        "them onto the record from the first-pass record it retains.\n"
        "Do NOT spawn further subagents. Execute; do not ask questions."
    )


def _unconfigured_dispatch(task: str, timeout: int = DEFAULT_TASK_TIMEOUT) -> dict:
    """Fallback when no pool dispatch was injected. The app backend always wires
    a real dispatch (``review_pool.make_sync_dispatch``); this only fires for a
    misconfigured/standalone call, and fails loudly rather than silently spawning.
    """
    return {
        "ok": False,
        "output": "",
        "error": "review pool dispatch not configured (no worker pool wired into run_review)",
    }


def _record_post_refusal(cur: dict, root: Path | None, run_id: str | None) -> None:
    """Best-effort write of a posting refusal onto the change's record.

    The caller returns the refusal either way, so this write only keeps the
    record's ``post_error`` current. It must never raise: the refusal fields can
    push a record already near the size cap past it, or a sibling worker can have
    replaced the run-scoped path, and an exception here would escape
    ``pool.map`` and abort the whole batch for one change. On failure the record
    on disk keeps its previous, accepted state.
    """
    try:
        results.write_result(cur, root, run_id)
    except (OSError, ValueError, RecursionError) as exc:
        logger.warning(
            "could not record posting refusal for %s: %s",
            cur.get("change_id", "?"),
            store.redact_text(str(exc)),
        )


def _post_draft(link: str, payload: dict) -> dict:
    """Replace this app's draft review on the pull request *link* with *payload*.

    GitHub allows one pending review per author on a pull request, so the stale
    draft this app left (a PENDING review whose body carries ``DRAFT_MARKER``) is
    deleted first, then ONE pending review is created from *payload* on stdin. A
    review that is not pending, or that lacks the marker (a human's draft in
    progress), is never touched. Every call runs through the gateway
    (``ctx.github_cli``), with the person's login that never reaches this app. The
    payload carries no ``event``, so nothing is submitted; a person does that.

    Returns ``{"ok", "error"}``; never raises for a ``gh`` failure.
    """
    if not isinstance(payload, dict) or "event" in payload:
        # Refused before the stale draft is deleted, so a payload that could never be
        # sent leaves the pull request as it was.
        return {"ok": False, "error": "refusing to post: the draft payload must name no event"}
    try:
        host, owner, repo, number = adapters.github_pr_ref(link)
        reviews = discovery.run_gh_json(
            f"repos/{owner}/{repo}/pulls/{number}/reviews", jq=".[]", paginate=True, host=host
        )
        for rev in reviews:
            if str(rev.get("state") or "") != "PENDING":
                continue
            if pipeline.DRAFT_MARKER not in str(rev.get("body") or ""):
                continue
            rid = rev.get("id")
            if isinstance(rid, int) and not isinstance(rid, bool) and rid > 0:
                discovery.delete_pending_review(host, owner, repo, number, rid)
        discovery.create_pending_review(host, owner, repo, number, payload)
    except (discovery.GhError, adapters.AdapterError, ValueError) as exc:
        return {"ok": False, "error": store.redact_text(str(exc))}
    return {"ok": True, "error": ""}


def post_recorded(
    change_id: str,
    link: str,
    *,
    poster=None,
    root: Path | None = None,
    run_id: str | None = None,
    keys: list[str] | None = None,
    confirm=None,
    accepted_record: dict | None = None,
) -> dict:
    """Publish an ALREADY-RECORDED review to its pull request.

    Builds the draft comment bodies from the recorded findings plus the always-on
    ship-readiness comment, REDACTS each in Python (``pipeline.build_pending_comments``
    -> ``_redact``), persists them into the record, then posts the payload verbatim
    from this app's own code (``poster``, :func:`_post_draft` by default). Redaction
    is deterministic HERE — no LLM free-text reaches the pull request.

    Used by two callers: the opt-in ``review.auto_post`` path inside a run, and
    the explicit "post comments" action, which is the same operation deferred
    until the user asks for it. Returns posting stats; nothing is sent when there
    is nothing to post.

    ``keys`` selects individual comments (see ``build_pending_comments``) so the
    author can send the findings they agree with and leave the rest. Already-posted
    keys are dropped from the selection: each call creates its own pending review
    on GitHub, so re-sending one would duplicate it on the pull request. Omitting
    ``keys`` posts everything not yet posted.
    """
    cur = (
        json.loads(json.dumps(accepted_record))
        if accepted_record is not None
        else results.read_result(change_id, root, run_id)
    )
    if not cur:
        # No record means no review to publish. Without this the always-on
        # ship-readiness comment would be built from an empty record and posted as
        # a review of nothing (and the write-back would fail validation).
        return {
            "post_ok": True,
            "posted_comments": 0,
            "design_comment_posted": False,
            "pending": 0,
            "post_error": "no recorded review for this change",
        }
    all_entries = pipeline.build_pending_comments(cur)
    already = set(cur.get("posted_keys") or [])
    wanted = set(keys) if keys is not None else {str(e.get("key")) for e in all_entries}
    new = [
        e for e in all_entries if str(e.get("key")) in wanted and str(e.get("key")) not in already
    ]
    if not new:
        return {
            "post_ok": True,
            "posted_comments": 0,
            "design_comment_posted": False,
            "pending": 0,
            "posted_keys": sorted(already),
            "post_error": "nothing left to post" if all_entries else "",
        }
    # The draft is the UNION of what is already drafted and what was just
    # selected — not the selection alone.
    #
    # GitHub allows one pending review per author, so the poster DELETES the
    # existing sage draft and creates a replacement. A payload holding only the
    # new selection therefore does not add to the draft, it REPLACES it: post
    # finding A, then finding B, and A is deleted with the old draft and never
    # reappears — while `posted_keys` still claims A landed, so nothing would
    # ever re-send it. Rebuilding the full draft each time keeps every comment
    # the author chose.
    #
    # If the author submitted the previous draft on GitHub in between, there is no
    # pending review to replace and the re-included comments post a second time.
    # That is the deliberate trade this module already takes elsewhere: a visible
    # duplicate can be removed, a silently dropped finding cannot be recovered.
    pending = [e for e in all_entries if str(e.get("key")) in (wanted | already)]
    cur["pending_comments"] = pending
    # GitHub posts a single PENDING review, so assemble the deterministic,
    # already-redacted envelope in Python here — the poster posts it verbatim via
    # one `gh api` call and never composes bodies.
    try:
        _platform = pipeline.adapters.detect_platform(link)
    except Exception:  # pragma: no cover - defensive
        _platform = "github"
    if _platform == "github":
        # A record with no `revision` cannot be anchored, and the builder refuses
        # rather than let GitHub bind the draft to the current head. Surface that as
        # a post failure on the record: the run reports it, the findings stay on disk
        # for a retry once the record is repaired, and nothing reaches the pull
        # request. Letting it raise would abort the whole batch for one bad record.
        try:
            cur["github_review_payload"] = pipeline.build_github_review_payload(cur)
        except ValueError as e:
            cur["post_ok"] = False
            cur["post_error"] = str(e)
            cur["posted_comments"] = 0
            cur["design_comment_posted"] = False
            _record_post_refusal(cur, root, run_id)
            return {
                "post_ok": False,
                "post_error": str(e),
                "posted_comments": 0,
                "design_comment_posted": False,
                "pending": len(pending),
                "expected_units": 0,
                "posted_keys": list(already),
            }
    # Clear the delivery fields before the post. They are what the confirmation
    # below writes as its ONLY evidence of delivery, so a value left over from an
    # earlier attempt must never read as this attempt's. `posted_keys` is
    # deliberately not cleared: it is the durable ledger of what really landed, and
    # forgetting it would duplicate.
    cur["posted_comments"] = 0
    cur["design_comment_posted"] = False
    try:
        results.write_result(cur, root, run_id)
    except (OSError, ValueError, RecursionError) as exc:
        return {
            "post_ok": False,
            "post_error": store.redact_text(f"could not persist the review record: {exc}"),
            "posted_comments": 0,
            "design_comment_posted": False,
            "pending": len(pending),
            "expected_units": 0,
            "posted_keys": list(already),
        }
    # FAIL CLOSED on host resolution: the host decides which GitHub instance every
    # call reaches. A link naming a host that no longer revalidates (a GHE host
    # removed from `github_hosts` mid-run, an unreadable config) is refused rather
    # than posted to a same-slug pull request elsewhere.
    try:
        _confirmed_host(link)
    except pipeline.adapters.AdapterError as exc:
        refused = f"refusing to post: {exc}"
        cur["post_ok"] = False
        cur["post_error"] = refused
        _record_post_refusal(cur, root, run_id)
        return {
            "post_ok": False,
            "post_error": refused,
            "posted_comments": 0,
            "design_comment_posted": False,
            "pending": len(pending),
            "expected_units": 0,
            "posted_keys": list(already),
        }
    payload = cur.get("github_review_payload") or {}
    sent = (poster or _post_draft)(link, payload)
    ok = bool(sent.get("ok", False))
    after = json.loads(json.dumps(cur))
    # Compare against PAYLOAD UNITS, not the finding count: a finding without a
    # usable anchor folds into the body instead of becoming its own inline comment.
    expected_units = (
        pipeline.review_payload_units(payload) if _platform == "github" else len(pending)
    )
    # `confirm` is a seam, not a bypass: it defaults to the real read-back and exists
    # so tests about WHICH comments a rebuilt draft carries do not each need a live
    # pull request.
    _confirm = confirm or _draft_confirmed
    # One confirmation, two consumers. `posted_keys` is the durable per-finding
    # ledger; `post_ok` is what `_record_reviewed` reads to index the pull request as
    # reviewed and what `_all_delivered` reads before CLEARING the result records. A
    # clean `gh` exit is not delivery evidence, so both ride on the read-back: the
    # PAYLOAD is what gets confirmed, not its size, so a previous run's draft of the
    # right shape never counts.
    confirmed_id = str(_confirm(link, payload) or "") if ok else ""
    confirmed = bool(confirmed_id)
    if confirmed:
        after["posted_keys"] = sorted(already | {str(e.get("key")) for e in pending})
        after["posted_comments"] = expected_units
        # The ship comment, not the body: a post of findings only carries a body too,
        # the marker that identifies the draft.
        after["design_comment_posted"] = any(e.get("kind") == "design" for e in pending)
        # WHICH draft was delivered, so a view can tell "this run posted at some
        # point" from "the draft pending right now is this run's". A later run
        # replaces the draft by deleting and re-creating it, so a changed id is the
        # signal that the pending draft belongs to someone else.
        after["posted_review_id"] = confirmed_id
        try:
            results.write_result(after, root, run_id)
        except (OSError, ValueError, RecursionError) as exc:
            # A record the confirmation fields push past the size cap fails THIS
            # change, never the batch. The ledger is unwritten, so the records
            # survive and the next post re-sends: a visible duplicate, not a lost
            # finding.
            return {
                "post_ok": False,
                "post_error": store.redact_text(f"could not record confirmed delivery: {exc}"),
                "posted_comments": 0,
                "design_comment_posted": False,
                "pending": len(pending),
                "expected_units": expected_units,
                "posted_keys": list(already),
            }
    return {
        # `post_ok` means DELIVERED, not "gh exited cleanly". Two readers depend on
        # that meaning: `_record_reviewed` indexes the pull request as reviewed, and
        # `_all_delivered` clears the result records afterwards.
        "post_ok": confirmed,
        "post_error": (
            str(sent.get("error") or "")
            or ("" if confirmed else "the posted draft could not be confirmed on the pull request")
        ),
        "posted_comments": int(after.get("posted_comments", 0) or 0) if confirmed else 0,
        "design_comment_posted": bool(after.get("design_comment_posted")) if confirmed else False,
        "pending": len(pending),
        # The number of deliverable units actually sent, so the caller can set
        # `posting_expected` from what was sent rather than recomputing it from
        # finding counts (which miscounts folded-in unanchored findings).
        "expected_units": expected_units,
        "posted_keys": list(after.get("posted_keys") or []),
        # Empty unless this attempt confirmed a draft, so a caller can never mistake
        # an earlier run's id for the one pending now.
        "posted_review_id": str(after.get("posted_review_id") or "") if confirmed else "",
    }


def _confirm_text(value: object) -> str:
    """Normalize a body for comparison: newline form, and trailing space per line.

    GitHub echoes a review body back verbatim except for line-ending form, so this
    is the smallest normalization that keeps the comparison an IDENTITY check rather
    than a fuzzy match. Anything beyond CRLF and trailing blanks is a real
    difference and must fail the comparison.
    """
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line.rstrip() for line in text.split("\n")).strip()


def _draft_confirmed(link: str, payload: dict) -> str:
    """Return the id of the sage draft carrying exactly `payload`, or "" if unproven.

    The id, not a boolean, because "which draft did we confirm" is the fact callers
    need: the poster replaces a stale draft by DELETING and re-creating it, so a later
    run's draft always has a different id. Recording the id is what lets a view prove
    the draft pending right now is the one ITS run delivered, rather than one a
    subsequent run put there.

    Delivery evidence must not come from the call that claims to have delivered. So
    this reads the pull request's PENDING reviews back through the gateway-run ``gh``
    (``ctx.github_cli``) and compares what is there against the payload that was sent.

    Comparing on CONTENT rather than a unit count is what makes the read-back mean
    anything. A count alone is satisfied by any draft of the right size, including a
    previous run's draft that the poster never replaced: the obsolete findings would
    be marked delivered, the pull request indexed as reviewed, the retryable records
    cleared, and the stale draft is what the publish button then offers. So all three
    identifying parts must match -- the body, the anchoring commit, and every inline
    comment with its own anchor -- because a review is only the same review if it
    says the same things about the same lines of the same revision.

    All-or-nothing is faithful here rather than a simplification: the draft is
    created by ONE POST carrying every inline comment, so a partially-delivered
    review is not a state GitHub can be left in -- the call either creates the whole
    thing or fails.

    Returns "" on any doubt -- no draft, different content, a non-GitHub platform,
    a `gh` failure, a timeout. "" means "not proven delivered", which leaves the
    durable ledger untouched and lets the next post re-send.
    """
    if pipeline.review_payload_units(payload) <= 0:
        return ""  # nothing was sent -> nothing to confirm
    # An unanchored draft is not identifiable, and the payload builder already
    # refuses to produce one; requiring it here means a draft can never be
    # confirmed against a revision the record does not name.
    expected_commit = str(payload.get("commit_id") or "")
    if not expected_commit:
        return ""
    try:
        host, owner, repo, number = adapters.github_pr_ref(link)
    except Exception:
        return ""  # not a GitHub pull request URL -> nothing to confirm
    try:
        reviews = discovery.run_gh_json(
            # `jq` is required with `paginate`, not decoration: `gh --paginate`
            # concatenates one JSON array per page, and the reader only whole-parses
            # when no jq is given, so page two onward makes the document invalid.
            # `.[]` streams the elements as JSONL instead. A parse failure here reads
            # as "unproven", so a busy pull request would silently never confirm.
            f"repos/{owner}/{repo}/pulls/{number}/reviews",
            jq=".[]",
            paginate=True,
            host=host,
        )
    except Exception:
        return ""  # gh unavailable / not authorized / timeout -> unproven
    for rev in reviews:
        if str(rev.get("state") or "") != "PENDING":
            continue
        if pipeline.DRAFT_MARKER not in str(rev.get("body") or ""):
            continue  # a human's in-progress draft, not ours
        rid = rev.get("id")
        if rid is None:
            continue
        if _confirm_text(rev.get("body")) != _confirm_text(payload.get("body")):
            return ""  # some other sage draft, not the one just sent
        if str(rev.get("commit_id") or "") != expected_commit:
            return ""  # right text, wrong revision -> anchored to other code
        # The pull request's (head, base) is pinned BEFORE the comments are
        # read, so a pending comment's position is only ever mapped through a
        # diff read under the same pair (see `_diff_positions`). A failed read
        # leaves nothing pinned, which only matters, and then refuses, when a
        # comment needs its position mapped.
        try:
            pinned: tuple[str, str] | None = _pull_revisions(host, owner, repo, number)
        except Exception:
            pinned = None
        try:
            comments = discovery.run_gh_json(
                f"repos/{owner}/{repo}/pulls/{number}/reviews/{rid}/comments",
                jq=".[]",
                paginate=True,
                host=host,
            )
        except Exception:
            return ""
        want = sorted(
            (str(c.get("path") or ""), _confirm_text(c.get("body")), int(c.get("line") or 0))
            for c in (payload.get("comments") or [])
        )
        # GitHub resolves `line` and `side` only when a review is submitted;
        # every inline comment of a PENDING review reads null for both and
        # carries only a diff `position`, and an outdated comment keeps its
        # anchor in `original_line`. An unresolved line is therefore checked
        # through the position instead: the pull request's diff says which
        # position the payload's (path, line) occupies, and the comment has to
        # sit there. Path, body, comment count and the review's commit still
        # have to match, so a stale draft with the same words on other lines
        # stays unconfirmed either way.
        #
        # Each comment is resolved to a line BEFORE the two sides are
        # compared, never paired by sort order: pending comments sharing a
        # (path, body) carry no line to sort on, so a positional zip would
        # pair them in whatever order GitHub returned them and could hold a
        # correct draft against the wrong payload line. The position is
        # mapped back to its line through the diff, and the sorted lists then
        # compare as multisets of (path, body, line).
        comments = list(comments or [])
        if len(want) != len(comments):
            return ""
        lines_at: dict[str, dict[int, int]] | None = None
        got = []
        for c in comments:
            path = str(c.get("path") or "")
            line = _resolved_line(c)
            if line is None:
                if lines_at is None:
                    positions = _diff_positions(host, owner, repo, number, expected_commit, pinned)
                    if positions is None:
                        return ""  # diff unreadable or for another head/base -> unprovable
                    lines_at = {p: {pos: ln for ln, pos in m.items()} for p, m in positions.items()}
                pos = c.get("position")
                line = None if pos is None else lines_at.get(path, {}).get(int(pos))
                if line is None:
                    return ""  # no position, or one the diff cannot place
            got.append((path, _confirm_text(c.get("body")), line))
        return str(rid) if want == sorted(got) else ""
    return ""


def _resolved_line(comment: dict) -> int | None:
    """The line GitHub has resolved for a review comment, or None while the
    review is PENDING and only the diff position exists."""
    for key in ("line", "original_line"):
        value = comment.get(key)
        if value is not None:
            return int(value)
    return None


def _pull_revisions(host, owner: str, repo: str, number: str | int) -> tuple[str, str]:
    """The pull request's current (head sha, base sha); "" for either one
    GitHub did not report."""
    pulls = discovery.run_gh_json(f"repos/{owner}/{repo}/pulls/{number}", host=host)
    pull = pulls[0] if pulls else {}
    return (
        str((pull.get("head") or {}).get("sha") or ""),
        str((pull.get("base") or {}).get("sha") or ""),
    )


def _diff_positions(
    host,
    owner: str,
    repo: str,
    number: str | int,
    commit: str,
    pinned: tuple[str, str] | None,
) -> dict[str, dict[int, int]] | None:
    """Map each changed file to {new-file line: diff position} for the pull
    request at `commit`, or None when that diff cannot be read.

    A review comment's `position` counts lines down from the file's first `@@`
    header, through later hunk headers and unchanged lines alike, which is the
    layout of the `patch` field on `GET /pulls/{n}/files`. That endpoint serves
    the diff between the pull request's CURRENT base and CURRENT head, so
    either side moving changes which line a position names. `pinned` is the
    (head, base) the caller read before reading the review's comments; the map
    is refused unless that head is `commit`, both shas were reported, and the
    pull request still reads as the same pair after the files read. A push
    that lands while a draft is being posted, or a base retarget with the head
    unchanged, during or between those reads would otherwise place the
    payload's lines in a diff the draft was never anchored to. A file whose
    patch is withheld (binary, or too large) maps to nothing, so a comment on
    it cannot be confirmed by position.
    """
    if pinned is None or pinned[0] != commit or not pinned[1]:
        return None
    try:
        files = discovery.run_gh_json(
            f"repos/{owner}/{repo}/pulls/{number}/files", jq=".[]", paginate=True, host=host
        )
        if _pull_revisions(host, owner, repo, number) != pinned:
            return None
    except Exception:
        return None
    return {
        str(f.get("filename") or ""): _patch_positions(str(f.get("patch") or "")) for f in files
    }


def _patch_positions(patch: str) -> dict[int, int]:
    """{new-file line: diff position} for one file's unified diff."""
    positions: dict[int, int] = {}
    new_line = 0
    for position, text in enumerate(patch.split("\n")):
        if text.startswith("@@"):
            match = re.search(r"\+(\d+)", text)
            new_line = int(match.group(1)) if match else 0
            continue
        if text.startswith("\\"):
            continue  # "\ No newline at end of file"
        if text.startswith("-"):
            continue
        positions[new_line] = position
        new_line += 1
    return positions


def _stage_learning(output: object, change_id: str, capability: str,
                    root: Path | None) -> None:
    """Stage the learning a fix's review returned beside its record, best-effort.

    The reviewer runs no script, so its miss-analysis comes back in the same bound
    response envelope as the record (``learning``); this stages it exactly as the
    ``learning.py stage`` command did, as a candidate (source ``fix_introduce``),
    never into the live ruleset. A refused or malformed learning is dropped.
    """
    pattern = worker_response.bound_learning(output, change_id, capability)
    if pattern is None:
        return
    try:
        learning.stage_learning(pattern, "fix_introduce", root=root)
    except (ValueError, OSError) as exc:
        logger.info("a review's learning was not staged: %s", store.redact_text(str(exc)))


def run_review(
    changes: list[str],
    *,
    dispatch=None,
    archiver=_default_archiver,
    concurrency: int = 0,
    timeout: int = DEFAULT_TASK_TIMEOUT,
    generate_report: bool = True,
    root: Path | None = None,
    progress=None,
    run_id: str | None = None,
    cancelled=None,
    post: bool | None = None,
    confirm=None,
    preflight=None,
    poster=None,
    prepare_workspace=None,
) -> dict:
    """One single-pass review task per change (bounded concurrency), plus at most
    one coverage follow-up task when the review reports incomplete coverage.
    Each task is dispatched to the reusable worker pool (``dispatch``) and the
    call returns when that task's session finishes its turn. The driver then
    builds the Focus Report. Returns a deterministic summary.

    ``dispatch`` is an injected ``(task, timeout) -> {ok, output, error}`` callable
    (the app backend wires ``review_pool.make_sync_dispatch``; tests inject a fake).
    ``concurrency`` <= 0 means auto: default to the worker pool's concurrency
    cap (``review_pool.MAX_CONCURRENT``).

    ``run_id`` scopes this run's result records and report to
    ``data/runs/<run_id>/`` instead of the shared dirs. Omitting it keeps the legacy
    shared layout (standalone CLI use).

    ``cancelled`` is an optional zero-arg predicate polled between changes. When it
    turns true, changes that have not started are skipped and reported as
    ``cancelled``. A change already mid-dispatch runs to completion — the worker
    session owns an in-flight model turn that cannot be torn down mid-stream
    without corrupting the pool — so cancellation is prompt but not instant.

    ``post`` overrides the ``review.auto_post`` config for this run: findings are
    published back to the pull request as a PENDING (draft) review only when it is
    enabled. It defaults to OFF, because the review is meant to be READ in the
    app, and writing to a pull request is a side effect the user asks for rather
    than a consequence of running a review.

    ``preflight`` is an optional zero-arg callable returning ``""`` when the
    runtime the dispatched sessions need is available, else a message naming
    what is missing (the app backend wires ``review_pool.runtime_preflight``).
    A non-empty answer fails the run fast — every change is recorded as
    ``runtime_unavailable`` with that message, and nothing is dispatched — so a
    host that cannot spawn a reviewer reports the cause instead of completing
    with nothing written. ``None`` (tests, callers owning their own dispatch)
    skips the check.

    ``prepare_workspace`` builds a change's work dir before its dispatch
    (``workspace.prepare`` by default: the change fetched through the gateway-run
    ``gh``, its learned patterns, its rule pack and the ruleset), and ``poster``
    posts a draft (``_post_draft`` by default); tests inject both."""
    if run_id:
        store.ensure_run_layout(run_id, root)
    store.ensure_layout(root)
    changes = [c for c in changes if c]
    if not changes:
        return {"ok": False, "error": "no changes to review", "spawned": 0}
    dispatch = dispatch or _unconfigured_dispatch
    progress = progress or (lambda *a, **k: None)  # (change_id, phase, extra) sink
    is_cancelled = cancelled or (lambda: False)

    # Fail-fast runtime preflight. Runs BEFORE the clean-slate resets below, so a
    # host that cannot spawn a reviewer keeps its previous report and staged
    # records intact, and every change carries a reason that names the missing
    # runtime instead of the untriageable "produced no result record".
    runtime_error = str(preflight() or "") if preflight is not None else ""
    if runtime_error:
        failed_records: list[dict] = []
        for link in changes:
            change_id = _cid(link)
            progress(change_id, "failed", {"error": runtime_error, "reason": "runtime_unavailable"})
            failed_records.append(
                {
                    "change": link,
                    "change_id": change_id,
                    "gate_spawn_ok": False,
                    "gate_error": runtime_error,
                    "gate_verdict": "UNKNOWN",
                    "phase2_ran": False,
                    "deep_spawn_ok": False,
                    "deep_error": runtime_error,
                    "deep_reviewed": False,
                    "result_recorded": False,
                    "design_block": False,
                    "deep_rounds": 0,
                    "skipped_reason": "runtime_unavailable",
                }
            )
        return {
            "ok": False,
            "error": runtime_error,
            "changes": len(failed_records),
            "gate_spawns": 0,
            "deep_spawns": 0,
            "design_blocked": 0,
            "phase2_skipped_on_block": 0,
            "cancelled": 0,
            "deep_reviewed": 0,
            "deep_rounds": 0,
            "design_comments_posted": 0,
            "result_records": 0,
            "failures": failed_records,
            "per_change": failed_records,
        }

    # Whether to publish findings back to the pull request. Read ONCE per run so a
    # mid-run config edit cannot post some PRs and not others. Explicit `is True`
    # so a stray string ("false") can never enable writing to a PR.
    if post is None:
        try:
            _review_cfg = store.load_config(root).get("review") or {}
        except Exception:  # pragma: no cover - defensive
            _review_cfg = {}
        auto_post = _review_cfg.get("auto_post") is True
    else:
        auto_post = bool(post)

    # Clean slate for this run: clear the previous run's displayed report and any
    # leftover result records, so a new review never shows confusing prior-run
    # data. The previous report is already archived as an artifact (history kept).
    # For a run-scoped run the dir is fresh anyway; this keeps the legacy path
    # behaving exactly as before.
    report.reset(root, run_id)
    results.clear_results(root, run_id)
    # Mark everything queued upfront so the page renders all rows at once.
    for _link in changes:
        progress(_cid(_link), "queued", {})

    concurrency = _resolve_concurrency(concurrency)
    per_change: list[dict] = []
    accepted_records: dict[str, dict] = {}

    prepare = prepare_workspace or workspace.prepare
    # Set once the gateway refuses the engine itself, so every later change of the
    # run fails fast with the same message instead of fetching a pull request it
    # could never review.
    engine_refusal: dict[str, str] = {}

    def _post_pending(change_id: str, link: str) -> dict:
        return post_recorded(
            change_id,
            link,
            poster=poster,
            root=root,
            run_id=run_id,
            confirm=confirm,
            accepted_record=accepted_records[change_id],
        )

    def _one(link: str) -> dict:
        change_id = _cid(link)

        # Cooperative cancellation checkpoint. A change that has not started yet is
        # dropped here rather than paying for a full review the user already
        # abandoned; one already past this point runs to completion (see the
        # docstring — an in-flight worker turn cannot be torn down safely).
        if is_cancelled():
            progress(change_id, "cancelled", {})
            return {
                "change": link,
                "change_id": change_id,
                "gate_spawn_ok": False,
                "gate_error": "",
                "gate_verdict": "CANCELLED",
                "phase2_ran": False,
                "deep_spawn_ok": False,
                "deep_error": "",
                "deep_reviewed": False,
                "result_recorded": False,
                "design_block": False,
                "deep_rounds": 0,
                "cancelled": True,
                "skipped_reason": "cancelled",
            }

        # --- Single thorough review pass (design is ONE dimension, not a gate) ---
        # No separate gate turn and no convergence loop: ONE dispatch does the whole
        # review (design reasoning + all code dimensions) and writes the complete
        # record. Keeping it to review + post (rather than gate + deep + follow-ups +
        # post) minimizes exposure to per-turn timeout / backend-generation failures.
        progress(change_id, "reviewing", {})
        # A single-PR review is ONE long worker turn, so "reviewing" alone leaves
        # the UI with nothing to show for minutes. The pool reports each tool the
        # reviewer invokes; relay it as live activity on this change's phase.
        # Only the real pool dispatch accepts the reporter — test fakes and the
        # standalone CLI pass a plain (task, timeout) callable, so this is opt-in
        # by signature rather than by a TypeError retry that could mask a genuine
        # argument bug inside the dispatcher.

        def report(tool: str, step: int) -> None:
            # Guarded here as well as in the pool: activity is decoration, and a
            # progress writer that raises must never be able to fail a review
            # that is otherwise going fine.
            try:
                progress(change_id, "reviewing", {"activity": {"tool": tool, "step": step}})
            except Exception:
                pass

        def _refused(refused: str, reason: str = "review_failed") -> dict:
            progress(change_id, "failed", {"error": refused, "reason": reason})
            return {
                "change": link,
                "change_id": change_id,
                "gate_spawn_ok": False,
                "gate_error": refused,
                "gate_verdict": "UNKNOWN",
                "phase2_ran": False,
                "deep_spawn_ok": False,
                "deep_error": refused,
                "deep_reviewed": False,
                "result_recorded": False,
                "design_block": False,
                "deep_rounds": 0,
                "skipped_reason": reason,
            }

        if engine_refusal:
            return _refused(engine_refusal["error"], engine_refusal["reason"])

        # Prepare the work dir before dispatch, from this app's own code. The host
        # FAILS CLOSED first (`_confirmed_host` raises when the link's host does not
        # revalidate against `allowed_hosts()`): fetching an unconfirmed host would
        # read a same-slug public PR instead of the intended one.
        capability = secrets.token_urlsafe(32)
        try:
            _confirmed_host(link)
            work_dir, prepared = prepare(link, change_id, run_id=run_id, root=root)
        except pipeline.adapters.AdapterError as exc:
            return _refused(f"refusing to review: {exc}")
        except (discovery.GhError, workspace.WorkspaceError) as exc:
            return _refused(store.redact_text(f"the pull request could not be fetched: {exc}"))
        except Exception as exc:  # noqa: BLE001 - one change's failure never aborts the batch
            logger.warning("review work dir for %s failed", change_id, exc_info=True)
            return _refused(store.redact_text(f"the review could not be prepared: {exc}"))
        # Checked again: with more than one change in flight, another change's
        # dispatch may have met the engine refusal while this one was being prepared.
        if engine_refusal:
            return _refused(engine_refusal["error"], engine_refusal["reason"])
        review_prompt = build_review_task(link, change_id=change_id, capability=capability)
        # Keep THIS session (the deep review) resumable: the findings' reasoning
        # is in its context, so it is the only one worth asking about. The
        # follow-up pass is not kept.
        review_kwargs: dict[str, Any] = {}
        if _accepts_activity(dispatch):
            review_kwargs["on_activity"] = report
        if _accepts_kwarg(dispatch, "keep_session_key"):
            review_kwargs["keep_session_key"] = followup.chat_key(run_id or "", change_id)
        task_kwargs: dict[str, Any] = (
            {"work_dir": str(work_dir)} if _accepts_kwarg(dispatch, "work_dir") else {}
        )
        review_spawn = dispatch(review_prompt, timeout, **review_kwargs, **task_kwargs)
        if review_spawn.get("reason") == review_pool.ReviewEngineUnsupported.code:
            engine_refusal.update(
                error=str(review_spawn.get("error") or ""),
                reason=review_pool.ReviewEngineUnsupported.code,
            )
            return _refused(engine_refusal["error"], engine_refusal["reason"])
        # The accepted record comes back from the persist call, never from a
        # re-read. `read_result` validates the result contract, not who authored the
        # file, so the response envelope this dispatch answered, bound to its
        # capability, is the one source of the record.
        _target = prepared.get("target") or {}
        rev_rec, response_error = _persist_worker_response(
            review_spawn.get("output"),
            change_id=change_id,
            capability=capability,
            root=root,
            run_id=run_id,
            platform=_target.get("platform"),
            repo_identity=_target.get("repo_identity"),
        )
        verdict = str(((rev_rec or {}).get("phase1") or {}).get("gate_verdict", "")).upper()
        if rev_rec is not None:
            accepted_records[change_id] = json.loads(json.dumps(rev_rec))
            if (prepared.get("target") or {}).get("is_fix") is True:
                _stage_learning(review_spawn.get("output"), change_id, capability, root)

        # The gate_*/deep_* keys are kept for downstream compatibility — the run
        # summary, _record_reviewed, and the dashboard read them; with the
        # single-pass model they reflect the ONE review dispatch (there is no
        # distinct gate).
        rec: dict = {
            "change": link,
            "change_id": change_id,
            "gate_spawn_ok": review_spawn.get("ok", False),
            "gate_error": review_spawn.get("error", ""),
            "gate_verdict": verdict or "UNKNOWN",
            "phase2_ran": review_spawn.get("ok", False),
            "deep_spawn_ok": review_spawn.get("ok", False),
            "deep_error": review_spawn.get("error", ""),
            "deep_reviewed": bool((rev_rec or {}).get("deep_reviewed")),
            "result_recorded": rev_rec is not None,
            "design_block": (verdict == "BLOCK"),
            "deep_rounds": 1,
        }

        # Fail only when the turn failed OR nothing usable was recorded — never
        # discard a record that DID land, so a trailing abnormal stop cannot drop
        # already-written verdicts/findings.
        if not review_spawn.get("ok", False):
            rec["skipped_reason"] = "review_failed"
            progress(
                change_id,
                "failed",
                {"error": review_spawn.get("error", "review failed"), "reason": "review_failed"},
            )
            return rec
        if not rec["deep_reviewed"]:
            if rev_rec is None:
                # Turn completed but wrote no record at all — the residual case
                # (a genuinely empty review, or a worker whose commands ran no
                # Python). Kept as the ``no_review_recorded`` value existing
                # consumers key on; environment failures are discriminated by
                # the preflight before any dispatch.
                rec["skipped_reason"] = "no_review_recorded"
                # Name the reviewer session that produced nothing, so the run's
                # error entry can open the transcript that explains WHY the
                # record never landed -- not just that it is missing.
                rec["reviewer_session_key"] = followup.chat_key(run_id or "", change_id)
                progress(
                    change_id,
                    "failed",
                    {
                        "error": response_error or "review produced no result record",
                        "reason": "no_review_recorded",
                        "session_key": rec["reviewer_session_key"],
                    },
                )
            else:
                # A record landed but never marked the review complete: the
                # worker got far enough to write, then stopped short. Distinct
                # from "wrote nothing" so the two can be triaged apart.
                rec["skipped_reason"] = "review_record_incomplete"
                progress(
                    change_id,
                    "failed",
                    {
                        "error": "review wrote a result record but never completed the review",
                        "reason": "review_record_incomplete",
                    },
                )
            return rec

        # --- Bounded coverage backstop: AT MOST ONE targeted follow-up, and only
        # when the review self-reported incomplete file coverage — a single,
        # signal-driven pass; a failed follow-up keeps whatever the first pass
        # recorded.
        if (rev_rec or {}).get("coverage_complete") is False:
            progress(change_id, "reviewing", {"coverage": "followup"})
            base_record = json.loads(json.dumps(rev_rec))
            followup_capability = secrets.token_urlsafe(32)
            try:
                followup_prompt: str | None = build_review_followup_task(
                    link,
                    change_id=change_id,
                    capability=followup_capability,
                    base_digest=_record_digest(base_record),
                    base_record=base_record,
                )
            except pipeline.adapters.AdapterError as exc:
                followup_prompt = None
                followup_error = str(exc)
            second_pass = (
                dispatch(followup_prompt, timeout, **task_kwargs)
                if followup_prompt
                else {"ok": False, "output": ""}
            )
            if followup_prompt:
                followup_error = second_pass.get("error") or "coverage follow-up failed"
            if second_pass.get("ok", False):
                accepted, followup_error = _persist_worker_response(
                    second_pass.get("output"),
                    change_id=change_id,
                    capability=followup_capability,
                    root=root,
                    run_id=run_id,
                    base_record=base_record,
                    platform=_target.get("platform"),
                    repo_identity=_target.get("repo_identity"),
                )
                if not followup_error:
                    rev_rec = accepted or base_record
                    accepted_records[change_id] = json.loads(json.dumps(rev_rec))
                    rec["deep_rounds"] = 2
                    rec["deep_reviewed"] = bool((rev_rec or {}).get("deep_reviewed"))
                    _forget_followup(run_id or "", change_id)
            if followup_error:
                rec["followup_error"] = store.redact_text(followup_error)
                progress(
                    change_id,
                    "reviewing",
                    {"error": rec["followup_error"], "coverage": "followup_rejected"},
                )

        counts = (rev_rec or {}).get("counts") or {}
        red, yellow = counts.get("red", 0), counts.get("yellow", 0)
        if not auto_post:
            # Default path: the review is READ in the app. Nothing is written to
            # the pull request — publishing to someone else's PR is a side effect
            # the user opts into (``review.auto_post``), not a consequence of
            # looking at a review.
            #
            # ``posting_expected`` is 0 rather than red+yellow+1 so the durable
            # dedup index still accepts this change: _record_reviewed requires
            # posted >= expected, which is how it refuses to mark a PR reviewed
            # when a post half-failed. With posting off there is nothing to
            # deliver, so 0 >= 0 correctly means "this PR was reviewed".
            rec["posting_skipped"] = True
            rec["posted_comments"] = 0
            rec["posting_expected"] = 0
            rec["post_ok"] = True
            rec["design_comment_posted"] = False
            progress(
                change_id,
                "done",
                {
                    "counts": {"red": red, "yellow": yellow},
                    "design_block": rec.get("design_block", False),
                    "posted": 0,
                    "expected": 0,
                },
            )
            return rec
        # Opt-in path: the review only RECORDS findings; the driver builds the
        # Python-redacted comment bodies and a separate poster publishes them
        # verbatim — no LLM free-text reaches the CR (security control, unchanged).
        post = _post_pending(change_id, link)
        posted = post["posted_comments"]
        # What the poster was actually asked to deliver, not red+yellow+1: an
        # unanchored finding folds into the review body rather than becoming its
        # own inline comment, so the finding count over-states the payload. This
        # number gates `_record_reviewed` and `_all_delivered`, so over-stating it
        # left a fully-delivered review looking short in both.
        expected = int(post.get("expected_units") or 0)
        # Shared with the explicit-retry path in the backend, so a retry records
        # delivery exactly the way the first attempt would have.
        apply_post_outcome(rec, post)
        progress(
            change_id,
            "done",
            {
                "counts": {"red": red, "yellow": yellow},
                "design_block": rec.get("design_block", False),
                "posted": posted,
                "expected": expected,
            },
        )
        return rec

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        per_change = list(pool.map(_one, changes))

    design_blocked = [r for r in per_change if r.get("design_block")]
    cancelled_changes = [r for r in per_change if r.get("cancelled")]
    failures = [
        r
        for r in per_change
        if not r.get("cancelled") and (not r["gate_spawn_ok"] or r.get("deep_spawn_ok") is False)
    ]
    result_records = sum(1 for r in per_change if r["result_recorded"])
    summary = {
        "ok": True,
        "changes": len(per_change),
        "gate_spawns": len(per_change),  # every change is gated
        "deep_spawns": sum(1 for r in per_change if r["phase2_ran"]),
        "design_blocked": len(design_blocked),  # BLOCK verdicts (still deep-reviewed)
        "phase2_skipped_on_block": 0,  # BLOCK does not skip Phase 2
        "cancelled": len(cancelled_changes),
        "deep_reviewed": sum(1 for r in per_change if r["deep_reviewed"]),
        "deep_rounds": sum(r.get("deep_rounds", 0) for r in per_change),  # total Phase-2 rounds
        "design_comments_posted": sum(1 for r in per_change if r.get("design_comment_posted")),
        "result_records": result_records,
        "failures": failures,
        "per_change": per_change,
    }
    if generate_report and result_records > 0:
        # Worker-writable files cannot authenticate findings. Both the report
        # and its archive must use the same accepted in-memory snapshots.
        #
        # The report is written to the run's own dir FIRST and kept there
        # regardless of whether the artifact archive succeeds — the in-app report
        # view reads that file, so a failed archive does not mean "no report".
        try:
            rep = report.generate(
                root,
                run_id=run_id,
                records=[accepted_records[cid] for cid in sorted(accepted_records)],
            )
            summary["report"] = rep["index"]
            slug = archiver(rep.get("html", ""), root)
            if slug:
                report.set_report_slug(slug, root, run_id)
                summary["report_slug"] = slug
                # Records are only redundant once their content has actually been
                # DELIVERED. With posting deferred to an explicit action they are
                # the only source of the redacted comment payload, so clearing
                # them here would silently make "post comments" impossible.
                #
                # `auto_post` alone is NOT delivery evidence — it is the intent to
                # post. A run whose posts half-failed (network error, permission
                # loss, a partial batch) still reaches here, and deleting the
                # records then leaves the explicit posting retry with nothing to
                # send while the PR carries only some of the findings. Require the
                # same condition the durable dedup index enforces: every change
                # reported post_ok AND delivered at least what it expected.
                if auto_post and _all_delivered(per_change):
                    summary["results_cleaned"] = results.clear_results(root, run_id)
                elif auto_post:
                    summary["results_kept_undelivered"] = True
            else:
                summary["archive_error"] = "report not archived; result records kept"
        except Exception as e:  # pragma: no cover - defensive
            summary["report_error"] = str(e)
    return summary


def apply_post_outcome(rec: dict, post: dict) -> None:
    """Write a post result's delivery evidence onto a per-change record.

    The durable dedup index (``_record_reviewed``) and the run verdict
    (``_all_delivered``) both decide "was this actually delivered?" by reading
    exactly these four fields off the per-change record. Every path that delivers
    comments must therefore write them the SAME way, or the two readers disagree
    with reality: an explicit retry that succeeded but left the record showing the
    original failure keeps the PR out of the index, and the next repo review
    re-reviews and re-posts it.

    ``posting_expected`` comes from the payload units the poster was actually asked
    to deliver (``expected_units``), never from a finding count -- an unanchored
    finding folds into the review body instead of becoming its own inline comment.

    ``posted_keys`` names WHICH findings landed, which is what the UI needs rather
    than a count: it marks individual findings as sent, and it is the evidence the
    publish action requires before releasing the pending review. Omitting it here
    left the auto-post path delivering a draft the app then refused to publish,
    because the run carried no record of which change the draft belonged to.

    ``posted_review_id`` names WHICH DRAFT carries them. A later run replaces the
    draft by deleting and re-creating it, so without the id an earlier run's view
    cannot tell its own draft from that replacement -- and the publish action, which
    compares the two, has nothing to compare against.
    """
    rec["posted_comments"] = int(post.get("posted_comments") or 0)
    rec["posting_expected"] = int(post.get("expected_units") or 0)
    rec["post_ok"] = bool(post.get("post_ok"))
    rec["post_error"] = str(post.get("post_error") or "")
    rec["design_comment_posted"] = bool(post.get("design_comment_posted"))
    rec["posted_keys"] = list(post.get("posted_keys") or [])
    rec["posted_review_id"] = str(post.get("posted_review_id") or "")


def _all_delivered(per_change: list[dict]) -> bool:
    """True when every reviewed change delivered everything it expected to post.

    Mirrors the durable dedup index's own guard (posted >= expected) so the two
    cannot disagree about what "posted" means. A change that was cancelled, or
    that recorded no result, has nothing to deliver and does not block the
    verdict; anything that TRIED to post must have succeeded.
    """
    for rec in per_change:
        if rec.get("cancelled") or not rec.get("result_recorded"):
            continue
        if not rec.get("post_ok"):
            return False
        if int(rec.get("posted_comments") or 0) < int(rec.get("posting_expected") or 0):
            return False
    return True


def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Code Review Sage review driver")
    sub = ap.add_subparsers(dest="cmd", required=True)
    rp = sub.add_parser("run", help="Review each change on the reusable worker pool")
    rp.add_argument(
        "--changes", required=True, help="newline/comma-separated GitHub pull request links"
    )
    rp.add_argument(
        "--concurrency",
        type=int,
        default=0,
        help="parallel reviews; 0 = auto (worker pool concurrency cap)",
    )
    rp.add_argument("--timeout", type=int, default=DEFAULT_TASK_TIMEOUT)
    rp.add_argument("--no-report", dest="report", action="store_false")
    args = ap.parse_args(argv)
    if args.cmd == "run":
        changes = pipeline.parse_batch(args.changes)
        # Standalone CLI: a background event loop bridging the (synchronous) driver
        # to the pool, mirroring how the app backend wires it. Outside the gateway
        # there is no app context, so the preflight refuses every change with the
        # reason instead of starting anything.
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, daemon=True)
        thread.start()
        pool = review_pool.ReviewPool()
        dispatch = review_pool.make_sync_dispatch(loop, pool, default_timeout=args.timeout)
        try:
            out = run_review(
                changes,
                dispatch=dispatch,
                concurrency=args.concurrency,
                timeout=args.timeout,
                generate_report=args.report,
                preflight=review_pool.runtime_preflight,
            )
        finally:
            try:
                asyncio.run_coroutine_threadsafe(pool.shutdown(), loop).result(timeout=30)
            except Exception:
                pass
            loop.call_soon_threadsafe(loop.stop)
        print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
