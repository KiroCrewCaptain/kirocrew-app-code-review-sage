"""A review task's work dir: everything the reviewer reads, prepared by this app's code.

The reviewer runs unattended with a read and a search and nothing else
(``review_pool.REVIEW_TOOLS``), each approved only inside its work dir. So everything
a review needs is written into that folder BEFORE the task runs, by this app's own
code, and the reviewer runs no command at all:

* ``change.json``: the pull request as a ``ReviewTarget`` (``pipeline.prepare_target``):
  its identity, title, description, revision, the changed paths, the deterministic
  blast-radius signals and the adapter's warnings. Fetched through the gateway-run
  ``gh`` (``ctx.github_cli``), never a shell.
* ``change.diff``: every changed file's unified diff, one ``diff --git`` section per
  file, so the reviewer can read it in ranges and search it.
* ``learned-patterns.md``: the learned patterns of every active namespace.
* ``rule-pack.md``: the repository's rule pack, when ``config.json:rule_packs`` maps
  one.
* ``ruleset.md``: the ``sage-review`` skill, the review ruleset itself.

The folder lives under the run (``data/runs/<run_id>/work/<change_id>/``), so it is
removed with the run, and is rebuilt empty for every task: nothing a previous task
left there is read. It is inside the app's data directory and below its top, as an
unattended task's work dir must be.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from . import adapters, discovery, learning, pipeline, results, store

logger = logging.getLogger(__name__)

#: The files a review's work dir holds, by role.
CHANGE_FILE = "change.json"
DIFF_FILE = "change.diff"
PATTERNS_FILE = "learned-patterns.md"
RULE_PACK_FILE = "rule-pack.md"
RULESET_FILE = "ruleset.md"

#: The ruleset the reviewer follows, shipped with this app.
_RULESET = Path(__file__).resolve().parent.parent / "skills" / "sage-review" / "SKILL.md"
#: The largest rule pack this app copies in; a rule pack is a skill file.
_RULE_PACK_MAX_BYTES = 512 * 1024


class WorkspaceError(RuntimeError):
    """The work dir could not be prepared; the message says why."""


def work_dir(run_id: str | None, change_id: str, root: Path | None = None) -> Path:
    """Where *change_id*'s work dir lives for *run_id* (``None``: outside any run)."""
    safe = results.safe_change_id(change_id)
    if run_id:
        return store.run_dir(run_id, root) / "work" / safe
    return store.data_dir(root) / "review-work" / safe


def fetch_payload(link: str) -> dict:
    """The pull request *link* names, as ``adapters.normalize`` takes it.

    ``GET repos/{owner}/{repo}/pulls/{number}`` merged with its paginated ``files``,
    both through the gateway on the link's own host. Raises
    ``discovery.GhError`` (or its setup subclass) when either read fails.
    """
    host, owner, repo, number = adapters.github_pr_ref(link)
    pulls = discovery.run_gh_json(f"repos/{owner}/{repo}/pulls/{number}", host=host)
    if not pulls:
        raise discovery.GhError(f"GitHub returned no pull request for {link}")
    files = discovery.run_gh_json(
        f"repos/{owner}/{repo}/pulls/{number}/files", jq=".[]", paginate=True, host=host
    )
    return {**pulls[0], "files": files}


def _diff_text(files: list[dict]) -> str:
    """Every file's diff as one unified diff, one ``diff --git`` header per file."""
    parts: list[str] = []
    for f in files:
        path = str(f.get("path") or "")
        diff = str(f.get("diff") or "")
        parts.append(f"diff --git a/{path} b/{path}\n")
        parts.append(diff if diff.endswith("\n") or not diff else diff + "\n")
        if not diff:
            parts.append("(GitHub sent no diff for this file: binary, or too large to show)\n")
    return "".join(parts)


def _patterns_text(root: Path | None) -> str:
    patterns = learning.list_patterns_for_review(root)
    if not patterns:
        return "# Learned patterns\n\n(none yet)\n"
    lines = ["# Learned patterns", ""]
    for p in patterns:
        lines.append(f"## {p.get('title', '')} (impact: {p.get('impact', 'medium')})")
        lines.append(str(p.get("guidance") or p.get("body") or "").strip())
        lines.append("")
    return "\n".join(lines)


def _rule_pack_text(path: str | None) -> str | None:
    """The rule pack at *path*, read without following a link, or ``None``.

    A rule pack that cannot be read (a link, one over :data:`_RULE_PACK_MAX_BYTES`,
    not UTF-8, or a gateway without the no-follow read) is left out with a warning,
    so the review runs on the ruleset alone instead of failing.
    """
    if not path:
        return None
    if store.read_bytes_nofollow is None:
        logger.warning("workspace: the rule pack is skipped: this gateway has no no-follow read")
        return None
    within = store.crew_home() / "skills"
    try:
        raw = store.read_bytes_nofollow(
            path, within_root=str(within), max_bytes=_RULE_PACK_MAX_BYTES
        )
        return raw.decode("utf-8") if raw is not None else None
    except Exception:  # noqa: BLE001 - an unreadable rule pack never fails the review
        logger.warning("workspace: the rule pack %s could not be read; skipped", path,
                       exc_info=True)
        return None


def _write(directory: Path, name: str, text: str) -> None:
    store.atomic_write_locked(directory / name, text.encode("utf-8"))


def prepare(link: str, change_id: str, *, run_id: str | None = None,
            root: Path | None = None, payload: dict | None = None) -> tuple[Path, dict]:
    """Build *change_id*'s work dir for one review task; ``(work dir, prepared bundle)``.

    *payload* is the fetched pull request (:func:`fetch_payload` when ``None``). The
    folder is emptied first, so a task never reads what an earlier one left.
    Raises :class:`WorkspaceError` naming what failed, and lets
    ``discovery.GhError`` and ``adapters.AdapterError`` through for the caller's own
    wording.
    """
    raw = payload if payload is not None else fetch_payload(link)
    config = store.load_config(root)
    try:
        prepared = pipeline.prepare_target(link, raw, config)
    except adapters.AdapterError:
        raise
    except Exception as exc:
        raise WorkspaceError(f"the pull request could not be read: {exc}") from exc
    target: dict[str, Any] = dict(prepared.get("target") or {})
    files = list(target.get("files") or [])
    change = {
        "change_id": change_id,
        "link": link,
        "target": {**target, "files": [str(f.get("path") or "") for f in files]},
        "blast_radius": prepared.get("blast_radius") or {},
        "warnings": prepared.get("warnings") or [],
        "files": {
            "diff": DIFF_FILE,
            "learned_patterns": PATTERNS_FILE,
            "ruleset": RULESET_FILE,
        },
    }
    pack = _rule_pack_text(prepared.get("rule_pack"))
    if pack is not None:
        change["files"]["rule_pack"] = RULE_PACK_FILE
    directory = work_dir(run_id, change_id, root)
    try:
        if directory.exists() or store._is_link(directory):
            store.remove_tree(directory, retry_hint="Close what holds the review folder open.")
        store.mkdir_refusing_links(directory)
        _write(directory, CHANGE_FILE, json.dumps(change, indent=2, ensure_ascii=False))
        _write(directory, DIFF_FILE, _diff_text(files))
        _write(directory, PATTERNS_FILE, _patterns_text(root))
        _write(directory, RULESET_FILE, _RULESET.read_text(encoding="utf-8"))
        if pack is not None:
            _write(directory, RULE_PACK_FILE, pack)
    except OSError as exc:
        raise WorkspaceError(f"the review folder could not be prepared: {exc}") from exc
    return directory, change
