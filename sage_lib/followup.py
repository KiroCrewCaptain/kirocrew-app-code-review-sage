#!/usr/bin/env python3
"""Follow-up sessions: ask the reviewer about its findings later, in the person's chat.

A review's reasoning lives in its session context, not in its report. The report
carries the *conclusions* (observation / consequence / suggestion); "why did you
decide that?" is answerable only by the session that decided it.

So the reviewer's session is not kept RESIDENT, it is kept RESUMABLE, by the
gateway and only as this app's own turn (App Kit level 40):

  * ``ReviewPool.send(..., keep_session_key=...)`` runs the review with
    ``keep_transcript=True``. When the turn answered, the gateway keeps its
    transcript and records it as this app's own pooled turn, and answers the
    record's id (``PooledTurn.resume``). Only a session the engine keeps where a
    later resume loads it gets one; on any other engine there is no id, and no
    follow-up is offered for that review.
  * This module keeps that id beside the run (:func:`write_resume`). It is an
    opaque pointer: the gateway checks the record again on every use, so a value
    that is not one of this app's own records resumes nothing.
  * Asking a follow-up readies the person's chat through ``ctx.chat_launch.prepare``
    (the key, the declared folder, and the record), and the page's ``createChat``
    carries the id, which the gateway seeds as the new chat's resume, once.

Asking is the rare case (most reports are read without questions), so nothing is
held hot on the chance that it happens. A follow-up pays a cold resume instead, and
from the first turn on it is an ordinary session in the person's chat.

Nothing here reads or deletes a transcript: the gateway owns them, and its record of
one expires after 14 days.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from pathlib import Path

from . import results, store

logger = logging.getLogger(__name__)

#: An ancestor of the run's ``chat/`` directory is a link, so writing would land
#: outside the run.
ERR_LINKED_DIR = "chat_transcript_dir_unsafe"

#: The run this follow-up belongs to does not exist.
ERR_RUN_GONE = "chat_run_deleted"

#: No resume was recorded for this review (it predates the gateway's own record,
#: its engine keeps no transcript, or its turn ended abnormally).
ERR_NO_DESCRIPTOR = "followup_not_recorded"

#: A review whose run has not finished. Its findings are still moving, and a
#: second coverage pass may retire the descriptor the panel is looking at.
ERR_RUN_LIVE = "followup_run_live"

#: The pointer is there but the gateway's record of the transcript is gone or
#: expired, so there is nothing to load and a chat would answer without the review.
ERR_TRANSCRIPT_GONE = "followup_transcript_gone"

#: How long a follow-up offer survives: the gateway keeps its record of a kept
#: transcript 14 days, so an older pointer names nothing it could resume.
OFFER_MAX_IDLE_SECS = 14 * 24 * 3600.0

#: Slot title cap. The sidebar truncates anyway; this bounds what is persisted.
TITLE_MAX = 120

#: The folder every follow-up session is filed under.
FOLDER_NAME = "Sage Review"

#: The gateway's resume record ids are opaque and bounded. Anything outside this
#: shape is refused rather than sanitized.
_RESUME_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")


def chat_key(run_id: str, change_id: str) -> str:
    """Identity of one follow-up: the review that produced the findings.

    Scoped to (run, change) rather than change alone because re-reviewing a pull
    request produces different reasoning, and a follow-up must belong to the
    report the user is actually looking at.
    """
    return f"{run_id}:{change_id}"


def slot_key(run_id: str, change_id: str) -> str:
    """Chat-slot key for this review's follow-up.

    Derived rather than minted so a second click reopens the existing session
    instead of creating a rival one, and short-hashed because the key becomes part
    of a session key and a persisted filename.
    """
    digest = hashlib.sha256(chat_key(run_id, change_id).encode()).hexdigest()
    return f"sage-followup-{digest[:12]}"


def slot_title(change_id: str, change_title: str = "") -> str:
    """Sidebar title for a follow-up session.

    Names the pull request rather than the run so the session is recognizable a
    week later, next to unrelated chats. A change id with no trailing number
    (a code review rather than a pull request) is used whole.
    """
    number = ""
    tail = (change_id or "").rsplit("-", 1)
    if len(tail) == 2 and tail[1].isdigit():
        number = tail[1]
    subject = f"pr#{number}" if number else (change_id or "review")
    title = f"followup-{subject}"
    if change_title.strip():
        title = f"{title}-{change_title.strip()}"
    return title[:TITLE_MAX]


def followup_dir(run_id: str, root: "Path | None" = None) -> "Path":
    """The run's ``chat/`` directory, refusing ANY linked ancestor.

    Guarding the pointer FILE against symlinks is not enough: these paths are
    predictable, so a link planted at ``chat``, or at the RUN directory holding it,
    would have ``mkdir(exist_ok=True)`` followed by ``mkstemp(dir=...)`` create and
    replace a file outside the app's data tree entirely.

    Containment is anchored at the RUNS ROOT, not at each component's own parent.
    Checking ``chat`` against ``run`` is vacuous when ``run`` is itself the link —
    both sides move together and the comparison passes while everything is
    outside.

    Order matters: the anchor is checked for being a link BEFORE its path is
    resolved. Resolving first is what makes containment attacker-relative — a link
    planted at ``runs`` is followed by ``resolve()``, the anchor moves to the
    attacker's directory, and every child underneath then compares as legitimately
    "inside" it. Once the chain is known to be link-free the lexical path IS the
    real path, which is what makes the resolved comparison meaningful rather than
    circular.

    "Link" here means the gateway's ``is_link_or_junction`` (SDK level 7), not
    ``Path.is_symlink``. A Windows directory JUNCTION needs no privilege to
    create, answers False to ``is_symlink``, and is followed by ``resolve()``
    exactly like a symlink — so checking only for a symlink lets the plant
    through the pre-resolve guard and hands the anchor to the attacker anyway.
    These three paths are the only link check in this module where that
    matters: the others guard FILE paths, and a junction is directory-only.
    """
    runs = store.runs_root(root)
    run = store.run_dir(run_id, root)
    d = run / "chat"
    # The runs root is FIRST, and unresolved: a link here would otherwise carry
    # the anchor with it.
    for part in (runs, run, d):
        if store._is_link(part):
            raise FileNotFoundError(ERR_LINKED_DIR)
    try:
        anchor = runs.resolve()
    except (OSError, ValueError):  # pragma: no cover - defensive
        raise FileNotFoundError(ERR_LINKED_DIR) from None
    for part in (run, d):
        if not part.exists():
            continue
        try:
            inside = part.resolve().is_relative_to(anchor)
        except (OSError, ValueError):  # pragma: no cover - defensive
            raise FileNotFoundError(ERR_LINKED_DIR) from None
        if not inside:
            raise FileNotFoundError(ERR_LINKED_DIR)
    return d


def resume_path(run_id: str, change_id: str,
                root: "Path | None" = None) -> "Path":
    """Where one review's resume pointer lives.

    ``change_id`` is routed through ``results.safe_change_id`` because it arrives
    from a request and lands in a filename. The suffix keeps it out of the way of the
    legacy question histories in the same directory.
    """
    safe = results.safe_change_id(change_id)
    return followup_dir(run_id, root) / f"{safe}.resume.json"


def transcript_path(run_id: str, change_id: str,
                    root: "Path | None" = None) -> "Path":
    """Where a follow-up's own question history lived when the app stored it.

    Read-only: history is the chat session's, and these files are rendered so a
    review discussed before that stays readable.
    """
    safe = results.safe_change_id(change_id)
    return followup_dir(run_id, root) / f"{safe}.json"


def write_resume(run_id: str, change_id: str, *, resume: str, agent: str = "",
                 root: "Path | None" = None) -> bool:
    """Keep the gateway's resume record id for this review. False when refused.

    *resume* is ``PooledTurn.resume``, the id of the gateway's own record of the
    review turn's transcript. It is kept as given, bounded in shape, and the gateway
    checks it again before any chat resumes it.
    """
    if not isinstance(resume, str) or not _RESUME_RE.match(resume):
        logger.warning("followup: refusing a resume id of an unexpected shape")
        return False
    try:
        path = resume_path(run_id, change_id, root)
    except FileNotFoundError:
        logger.warning("followup: resume path is unsafe; not recording")
        return False
    # Do NOT create the run dir: a review whose run was deleted mid-flight must not
    # resurrect the directory that deletion just removed.
    if not path.parent.parent.is_dir():
        return False
    payload = {"resume": resume, "agent": agent, "created_at": time.time()}
    try:
        # ``followup_dir`` has already refused a link at the runs root, the run
        # directory or ``chat``, anchored at the runs root; the shared guard covers
        # the components above that root, and the write is staged and published
        # through a descriptor for the parent (``store.atomic_write_locked``).
        store.mkdir_refusing_links(path.parent)
        store.atomic_write_locked(path, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    except Exception:
        logger.warning("followup: could not record the resume id", exc_info=True)
        return False
    return True


def read_resume(run_id: str, change_id: str,
                root: "Path | None" = None) -> dict | None:
    """The kept resume pointer, or None when there is none worth offering.

    Read through the app's no-follow chokepoint and re-validated field by field. A
    descriptor the built-in kept (a kiro-cli session id, no ``resume``) names no
    record of the gateway's, so it reads as none: the gateway resumes only a turn it
    recorded itself.
    """
    try:
        path = resume_path(run_id, change_id, root)
    except FileNotFoundError:
        return None
    if not path.exists():
        return None
    try:
        raw = store.read_text_nolink(path, store.run_dir(run_id, root))
    except Exception:  # pragma: no cover - defensive
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    resume = data.get("resume")
    if not isinstance(resume, str) or not _RESUME_RE.match(resume):
        return None
    agent = data.get("agent")
    created = data.get("created_at")
    return {
        "resume": resume,
        "agent": agent if isinstance(agent, str) else "",
        "created_at": float(created) if isinstance(created, (int, float)) else 0.0,
        "opened": data.get("opened") is True,
    }


def mark_opened(run_id: str, change_id: str, root: "Path | None" = None) -> bool:
    """Record that this review's follow-up chat was readied; False when refused.

    The panel reads it as "the conversation exists", so it offers to go back to it
    instead of starting one. A follow-up start is the only writer.
    """
    desc = read_resume(run_id, change_id, root)
    if desc is None:
        return False
    try:
        path = resume_path(run_id, change_id, root)
        payload = {
            "resume": desc["resume"],
            "agent": desc["agent"],
            "created_at": desc["created_at"],
            "opened": True,
        }
        store.atomic_write_locked(path, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    except Exception:
        logger.warning("followup: could not mark the follow-up opened", exc_info=True)
        return False
    return True


def resumable(run_id: str, change_id: str,
              root: "Path | None" = None) -> tuple[dict | None, str]:
    """The resume pointer plus "" when a follow-up can be offered, else the reason.

    Whether the transcript is still kept is the gateway's to answer, when the chat
    is prepared (``ctx.chat_launch.prepare``); its record expires after
    :data:`OFFER_MAX_IDLE_SECS`, so an older pointer is not offered either.
    """
    desc = read_resume(run_id, change_id, root)
    if desc is None:
        return None, ERR_NO_DESCRIPTOR
    if desc["created_at"] and time.time() - desc["created_at"] >= OFFER_MAX_IDLE_SECS:
        return None, ERR_TRANSCRIPT_GONE
    return desc, ""


def forget(run_id: str, change_id: str, root: "Path | None" = None) -> None:
    """Stop offering a follow-up for this review, by dropping its pointer.

    Called when a review is superseded within its own run, so the panel does not
    offer a session whose findings the run has since replaced. The gateway's record
    of the transcript is its own, and expires on its own.
    """
    try:
        resume_path(run_id, change_id, root).unlink(missing_ok=True)
    except (OSError, FileNotFoundError):  # pragma: no cover - defensive
        logger.debug("followup: could not remove the resume pointer", exc_info=True)


def prune(max_idle_secs: float = OFFER_MAX_IDLE_SECS,
          root: "Path | None" = None) -> int:
    """Retire follow-up offers past the gateway's record lifetime. Returns how many.

    Only this app's pointer is removed, and only once it is older than the record
    it names can live, so an offer never outlives what it points at.
    """
    now = time.time()
    dropped = 0
    for run_id in store.list_run_ids(root):
        try:
            d = followup_dir(run_id, root)
        except FileNotFoundError:
            continue
        if not d.is_dir():
            continue
        for path in sorted(d.glob("*.resume.json")):
            raw = store.read_text_nolink(path, store.run_dir(run_id, root))
            created_at = 0.0
            if raw:
                try:
                    data = json.loads(raw)
                except ValueError:
                    data = None
                created = data.get("created_at") if isinstance(data, dict) else None
                created_at = float(created) if isinstance(created, (int, float)) else 0.0
            if created_at and now - created_at < max_idle_secs:
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:  # pragma: no cover - defensive
                logger.debug("followup: could not remove an idle pointer", exc_info=True)
                continue
            dropped += 1
    return dropped


# --- legacy question history -------------------------------------------------
# Read-only. A follow-up's questions now live in its chat session, but a review
# discussed before that has its exchanges in the run's own ``chat/`` directory,
# and the panel still renders them.

_LEGACY_ROLES = ("user", "reviewer")


def _coerce_turn(item: object) -> dict | None:
    """Normalize one stored turn into the shape the panel renders, or reject it.

    Every string here is model-written or model-influenced, and the reviewer can
    write this file itself, so each one is re-scrubbed rather than trusted. The
    role is restricted to the two values the UI renders: a planted role must not
    reach a branch nobody designed.
    """
    if not isinstance(item, dict):
        return None
    role = item.get("role")
    if role not in _LEGACY_ROLES:
        return None

    def _scrub(text: object) -> str:
        if not isinstance(text, str):
            return ""
        try:
            return store.redact_text(text)
        except Exception:  # pragma: no cover - defensive
            # Fail CLOSED: an unscrubbable string is dropped rather than emitted.
            logger.debug("followup redaction failed", exc_info=True)
            return ""

    def _scrub_all(value: object) -> list[str]:
        if not isinstance(value, list):
            return []
        return [_scrub(v) for v in value if isinstance(v, str)]

    raw_ts = item.get("ts")
    return {
        "role": str(role),
        "text": _scrub(item.get("text")),
        "thinking": _scrub(item.get("thinking")),
        "tools": _scrub_all(item.get("tools")),
        "refusals": _scrub_all(item.get("refusals")),
        "ts": float(raw_ts) if isinstance(raw_ts, (int, float)) else 0.0,
    }


def read_transcript(run_id: str, change_id: str,
                    root: "Path | None" = None) -> list[dict]:
    """Stored question history for a review, or ``[]`` when there is none.

    Tolerant by design: a missing, unreadable or malformed file reads as "no
    history" so the panel still renders. Read through the app's no-follow
    chokepoint, which confines the resolved inode to the run directory and caps
    size — a plain read would follow a link planted at this predictable path and
    copy an arbitrary file into a transcript the dashboard renders.
    """
    try:
        path = transcript_path(run_id, change_id, root)
    except FileNotFoundError:
        return []
    try:
        raw = store.read_text_nolink(path, store.run_dir(run_id, root))
    except Exception:
        return []
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(items, list):
        return []
    return [t for t in (_coerce_turn(i) for i in items) if t is not None]
