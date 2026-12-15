#!/usr/bin/env python3
"""Repo discovery — so the user PICKS a pull request instead of pasting its URL.

Two jobs:

1. **Which repos does this user actually work on?** Answered from the GitHub
   event feed for the authenticated ``gh`` login (``list_contributed_repos``),
   newest contribution first. That is the same signal Issue Radar's connect
   dialog uses, deliberately reimplemented here rather than called across the
   app boundary: every Issue Radar route is gated on that app being *enabled*, so
   cross-calling would make Code Review Sage's PR picker break whenever a
   neighbouring builtin is toggled off. Sage owns its own discovery.

2. **Which repos has the user pinned here?** A tiny app-local list
   (``data/repos.json``) so the picker opens on the repos they care about instead
   of re-deriving from the feed on every visit.

Every ``gh`` call is run by the gateway (``ctx.github_cli``, App Kit level 32): it
holds the argv to one of the commands this app declares in
``permissions.githubCli`` and the owner approved, runs the trusted ``gh`` with
the person's login under a minimal environment, writes the Security Event Log
rows, and hands back only the exit code and the redacted output. The token never
reaches this app. Every call names its host: a ``--hostname`` where the command
takes one, else the ``pin_host`` the gateway checks against the operator's
``dashboard.github_hosts``, else github.com.
"""
from __future__ import annotations

import json
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from . import _host, adapters, store
from .store import redact_text as pipeline_redact

GH_TIMEOUT_SEC = 45.0
CONTRIB_WINDOW_DAYS = 30
MAX_WINDOW_DAYS = 365
# One page only: this feeds a picker, not an audit. GitHub's own feed is capped
# (roughly the last 90 days / 300 events) so pagination buys little and costs a
# lot of API budget.
_EVENT_PAGE_SIZE = 100
# Same reasoning for the repo list: the picker is searchable, so the newest 100
# by push date covers the realistic cases without paginating a 500-repo org.
_REPO_PAGE_SIZE = 100
_REPO_JQ = (
    ".[] | {owner: .owner.login, repo: .name, full_name: .full_name, "
    "pushed_at: .pushed_at, private: .private, archived: .archived, "
    "can_push: .permissions.push}"
)
_EVENT_JQ = ".[] | {type: .type, repo: .repo.name, created_at: .created_at}"
# Event types that mean "this person did work here", as opposed to merely
# watching or forking the repo.
_CONTRIB_EVENT_TYPES = {
    "PushEvent",
    "PullRequestEvent",
    "PullRequestReviewEvent",
    "PullRequestReviewCommentEvent",
    "IssuesEvent",
    "IssueCommentEvent",
    "CommitCommentEvent",
    "CreateEvent",
}

# Serializes the read-modify-write of repos.json so two concurrent adds can't
# clobber each other (the write itself is atomic; this guards read+merge).
_REPOS_LOCK = threading.Lock()
_PUBLIC_GITHUB_HOST = "github.com"


class GhError(RuntimeError):
    """A ``gh`` invocation failed (transient: not authed, network, 404)."""


class GhSetupError(GhError):
    """``gh`` is missing or unusable on this host — a setup problem the user must
    fix, distinct from a transient API failure, so the UI can offer instructions
    instead of an error toast."""


class HostTooOld(GhSetupError):
    """This Kiro Crew is below the App Kit level the gateway-run ``gh`` needs.

    Its text is this app's own (:func:`_host.too_old_message`), never a provider's,
    so a route may return it to the page.
    """


#: The host a ``gh`` call reaches when it names none: the gateway pins it, never
#: the default ``gh`` would pick from its own login or an ambient ``GH_HOST``.
DEFAULT_GH_HOST = _PUBLIC_GITHUB_HOST

#: Refusals the person can clear: the app is off, the owner has not approved the
#: command yet, or the operator has not listed the host. Anything else the gateway
#: refuses is this app's own mistake.
_SETUP_REFUSALS = {
    "not_declared": "this Kiro Crew does not run gh for this app",
    "not_enabled": "the app is not enabled",
    "command_not_approved": "the owner has not approved this gh command on the app's page yet",
    "host_not_allowed": (
        "the GitHub host is not in Kiro Crew's dashboard.github_hosts, so the "
        "gateway runs no gh against it"
    ),
}


def default_gh_host() -> str:
    """The host a ``gh api`` call that omits ``--hostname`` reaches: github.com.

    The gateway pins every call's host (``ctx.github_cli``), so discovery rows carry
    it and pinning one later does not lose which API produced it.
    """
    return DEFAULT_GH_HOST


def _github_cli():
    """The bound context's ``ctx.github_cli``; :class:`GhSetupError` without one."""
    ctx = _host.bound()
    if ctx is not None and _host.sdk_level(ctx) < _host.REQUIRED_SDK_LEVEL:
        raise HostTooOld(_host.too_old_message())
    cli = _host.seam("github_cli")
    if not callable(getattr(cli, "run", None)):
        raise GhSetupError(
            "this Kiro Crew runs no gh for this app: it needs App Kit level "
            f"{_host.REQUIRED_SDK_LEVEL} or later"
        )
    return cli


def _run_gh(args: list[str], *, timeout: float, input_text: str | None = None,
            pin_host: str = "") -> subprocess.CompletedProcess:
    """Run ``gh <args>`` through the gateway (``ctx.github_cli.run``).

    *args* is the argv after ``gh``. Answers a ``CompletedProcess`` for a call that
    ran to an exit code. A refusal the person can clear raises
    :class:`GhSetupError`, any other refusal :class:`GhError`; a missing ``gh``
    raises ``FileNotFoundError`` and a timeout ``subprocess.TimeoutExpired``, which
    each caller maps to its own wording. Blocking: callers on the event loop
    offload it.
    """
    result = _github_cli().run(
        list(args), timeout=timeout, input_text=input_text, pin_host=pin_host
    )
    refused = str(getattr(result, "refused", "") or "")
    error = str(getattr(result, "error", "") or "")
    # The declared command the gateway matched (``POST repos/{owner}/...``) names what
    # the owner approves; an argv it matched to none is named by its first words.
    label = str(getattr(result, "command", "") or "") or "gh " + " ".join(args[:2])
    if refused:
        if refused in _SETUP_REFUSALS:
            raise GhSetupError(f"`{label}`: {_SETUP_REFUSALS[refused]}")
        raise GhError(f"the gateway refused `{label}` ({refused})")
    if error == "gh_unavailable":
        raise FileNotFoundError("the `gh` CLI is not installed on this host")
    if error == "timeout":
        raise subprocess.TimeoutExpired(["gh", *args[:2]], timeout)
    if error:
        raise GhError(f"`{label}` could not run ({error})")
    return subprocess.CompletedProcess(
        ["gh", *args],
        int(getattr(result, "returncode", -1)),
        stdout=str(getattr(result, "stdout", "") or ""),
        stderr=str(getattr(result, "stderr", "") or ""),
    )


def _host_flag(host: str | None) -> str:
    """The host a caller named, as ``--hostname`` takes it ("" for none)."""
    h = (host or "").strip().lower()
    return "github.com" if h == "www.github.com" else h


def run_gh_json(path: str, jq: str | None = None, *,
                timeout: float = GH_TIMEOUT_SEC,
                paginate: bool = False, host: str | None = None) -> list[dict]:
    """Run ``gh api <path>`` and parse the result into a list of dicts.

    ``path`` is an API path, never a shell string, and the argv is a LIST (no
    ``shell=True``). A caller-supplied ``host`` is ALWAYS pinned explicitly via
    ``--hostname`` — including github.com — so the call can never drift to the
    ``gh`` CLI's configured default host (``GH_HOST`` / ``gh auth``): a public
    PR must not be read from an enterprise instance and vice versa. Callers
    derive the host from a URL that already passed the adapters'
    parsed-hostname allowlist; with no ``host`` the gateway runs the call against
    github.com (dashboard browsing calls). With
    ``jq`` the output is JSONL (one object per line); each unparseable line is
    skipped, but output that is entirely unparseable raises rather than
    masquerading as an empty result."""
    argv = ["api", path]
    h = _host_flag(host)
    if h:
        argv += ["--hostname", h]
    if paginate:
        argv.append("--paginate")
    if jq:
        argv += ["--jq", jq]
    try:
        proc = _run_gh(argv, timeout=timeout)
    except FileNotFoundError as exc:
        raise GhSetupError("the `gh` CLI is not installed on this host") from exc
    except subprocess.TimeoutExpired as exc:
        raise GhError(f"`gh api {path}` timed out") from exc
    if proc.returncode != 0:
        tail = " ".join((proc.stderr or "").strip().splitlines()[-3:])
        if "auth login" in tail or "not logged" in tail.lower():
            raise GhSetupError(f"`gh` is not authenticated: {tail}")
        raise GhError(f"`gh api {path}` failed (exit {proc.returncode}): {tail}")
    text = (proc.stdout or "").strip()
    if not text:
        return []
    if not jq:
        try:
            loaded = json.loads(text)
        except json.JSONDecodeError as exc:
            raise GhError(f"could not parse `gh api {path}` output") from exc
        if isinstance(loaded, list):
            return [r for r in loaded if isinstance(r, dict)]
        return [loaded] if isinstance(loaded, dict) else []
    out: list[dict] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    if not out:
        raise GhError(
            f"could not parse `gh api {path}` output "
            "(expected one JSON object per line)")
    return out


def _write(args: list[str], what: str, *, host: str, timeout: float,
           input_text: str | None = None) -> str:
    """Run one ``gh api`` write; its stdout, or :class:`GhError` naming *what* failed."""
    try:
        proc = _run_gh(args, timeout=timeout, input_text=input_text, pin_host=_host_flag(host))
    except FileNotFoundError as exc:
        raise GhSetupError("the `gh` CLI is not installed on this host") from exc
    except subprocess.TimeoutExpired as exc:
        raise GhError(f"{what} timed out") from exc
    if proc.returncode != 0:
        tail = " ".join((proc.stderr or "").strip().splitlines()[-3:])
        if "auth login" in tail or "not logged" in tail.lower():
            raise GhSetupError(f"`gh` is not authenticated: {tail}")
        raise GhError(f"{what} failed (exit {proc.returncode}): {tail}")
    return proc.stdout or ""


def delete_pending_review(host: str, owner: str, repo: str, number: str | int,
                          review_id: str | int, *, timeout: float = GH_TIMEOUT_SEC) -> None:
    """Delete one PENDING review on a pull request (``DELETE .../reviews/{id}``).

    GitHub deletes only a review that is still pending and the caller's own; a
    submitted one answers 422, which raises here. The caller picks which review:
    only this app's own stale draft (``pipeline.DRAFT_MARKER``).
    """
    path = f"repos/{owner}/{repo}/pulls/{number}/reviews/{int(review_id)}"
    _write(["api", "--method", "DELETE", path], "deleting the stale draft review",
           host=host, timeout=timeout)


def create_pending_review(host: str, owner: str, repo: str, number: str | int,
                          payload: dict, *, timeout: float = GH_TIMEOUT_SEC) -> dict:
    """Create ONE pending review from *payload* on stdin (``POST .../reviews``).

    *payload* carries no ``event`` key, so GitHub creates the review PENDING: it is
    not submitted, and only a person submits it. Refuses a payload that names one,
    before anything is sent. Answers the created review as GitHub returned it
    (``{}`` when its answer does not parse).
    """
    if "event" in payload:
        raise GhError("refusing to post a review that names an event: a draft is never submitted")
    path = f"repos/{owner}/{repo}/pulls/{number}/reviews"
    out = _write(["api", "--method", "POST", path, "--input", "-"],
                 "creating the draft review", host=host, timeout=timeout,
                 input_text=json.dumps(payload))
    try:
        created = json.loads(out) if out.strip() else {}
    except json.JSONDecodeError:
        return {}
    return created if isinstance(created, dict) else {}


def current_login(*, timeout: float = GH_TIMEOUT_SEC) -> str | None:
    """The authenticated ``gh`` login, or None when it can't be determined.

    Runs ``gh api user --jq .login`` directly rather than through
    ``run_gh_json``: ``--jq .login`` emits a BARE STRING, which the JSONL dict
    parser cannot represent. Raises :class:`GhSetupError` when ``gh`` itself is
    unusable, because "no login" and "no gh" need different UI treatment."""
    argv = ["api", "user", "--jq", ".login"]
    try:
        proc = _run_gh(argv, timeout=timeout)
    except FileNotFoundError as exc:
        raise GhSetupError("the `gh` CLI is not installed on this host") from exc
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        tail = " ".join((proc.stderr or "").strip().splitlines()[-3:])
        if "auth login" in tail or "not logged" in tail.lower():
            raise GhSetupError(f"`gh` is not authenticated: {tail}")
        return None
    login = (proc.stdout or "").strip()
    return login or None


def list_user_repos(*, limit: int = _REPO_PAGE_SIZE,
                    timeout: float = GH_TIMEOUT_SEC) -> tuple[list[dict], bool]:
    """Repos the authenticated user can actually reach, newest push first.

    Complements :func:`list_contributed_repos`: the event feed only knows what
    you touched in the last ~90 days, so a repo you own but have not pushed to
    recently is invisible there. This asks GitHub directly for everything you own
    or collaborate on.

    Returns ``(rows, truncated)`` where a row is ``{owner, repo, full_name,
    pushed_at, private, archived, can_push}``. ``truncated`` is True when the page
    came back full, meaning repos beyond the newest ``limit`` were not listed —
    the picker must say so rather than implying the list is exhaustive, and a
    manual-entry field must always remain available for what it omits."""
    n = max(1, min(int(limit), _REPO_PAGE_SIZE))
    path = (
        f"user/repos?per_page={n}&sort=pushed&direction=desc"
        "&affiliation=owner,collaborator,organization_member"
    )
    rows = run_gh_json(path, _REPO_JQ, timeout=timeout, paginate=False)
    truncated = len(rows) >= n
    host = default_gh_host()
    out: list[dict] = []
    for r in rows:
        owner = r.get("owner")
        repo = r.get("repo")
        if not isinstance(owner, str) or not isinstance(repo, str) or not owner or not repo:
            continue
        out.append({
            "host": host,
            "owner": owner,
            "repo": repo,
            "full_name": r.get("full_name") or f"{owner}/{repo}",
            "pushed_at": r.get("pushed_at") or "",
            "private": bool(r.get("private")),
            "archived": bool(r.get("archived")),
            "can_push": bool(r.get("can_push")),
        })
    return out, truncated


def _parse_ts(value: object) -> datetime | None:
    """Parse a GitHub ISO-8601 UTC stamp to an aware datetime, else None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def list_contributed_repos(login: str, *, within_days: int = CONTRIB_WINDOW_DAYS,
                           timeout: float = GH_TIMEOUT_SEC) -> tuple[list[dict], bool]:
    """Repos ``login`` personally contributed to within ``within_days``.

    Returns ``(rows, truncated)`` where a row is ``{owner, repo, full_name,
    last_contributed_at, contribution_count}``, newest contribution first.
    ``truncated`` is True when the event page came back full — meaning older
    activity was not examined and the list may be MISSING repos. The UI must not
    present a truncated list as exhaustive; a picker that looks complete leads the
    user to conclude they never worked on a repo. ``within_days=0`` disables the
    window."""
    path = f"users/{quote(login, safe='')}/events?per_page={_EVENT_PAGE_SIZE}"
    events = run_gh_json(path, _EVENT_JQ, timeout=timeout, paginate=False)
    truncated = len(events) >= _EVENT_PAGE_SIZE

    days = max(0, min(int(within_days), MAX_WINDOW_DAYS))
    cutoff = datetime.now(timezone.utc) - timedelta(days=days) if days else None
    host = default_gh_host()

    by_repo: dict[str, dict] = {}
    for ev in events:
        if ev.get("type") not in _CONTRIB_EVENT_TYPES:
            continue
        full_name = ev.get("repo")
        if not isinstance(full_name, str) or full_name.count("/") != 1:
            continue
        when = _parse_ts(ev.get("created_at"))
        if when is None or (cutoff is not None and when < cutoff):
            continue
        row = by_repo.get(full_name)
        if row is None:
            owner, _, repo = full_name.partition("/")
            by_repo[full_name] = {
                "host": host, "owner": owner, "repo": repo, "full_name": full_name,
                "last_contributed_at": ev.get("created_at") or "",
                "contribution_count": 1, "_when": when,
            }
        else:
            row["contribution_count"] += 1
            # The feed is newest-first, but don't rely on it — keep the max.
            if when > row["_when"]:
                row["_when"] = when
                row["last_contributed_at"] = ev.get("created_at") or ""

    rows = sorted(by_repo.values(), key=lambda r: r["_when"], reverse=True)
    for r in rows:
        del r["_when"]
    return rows, truncated


_QUEUE_LIMIT = 100
_QUEUE_FIELDS = "number,title,url,repository,author,updatedAt,isDraft,labels"
# Each retained field is bounded, not just the row count: the rows come from an
# external provider and live in the gateway process until the response is sent.
_QUEUE_MAX_TEXT = 500
_QUEUE_MAX_LABELS = 100  # GitHub caps labels at 100 per PR, so this drops nothing


def _clip(value: object) -> str:
    return value[:_QUEUE_MAX_TEXT] if isinstance(value, str) else ""


def list_review_requested(*, timeout: float = GH_TIMEOUT_SEC) -> tuple[list[dict], bool]:
    """Open PRs that request the ``gh`` user's review, newest update first, in
    the repo PR list's row shape. Search results carry no head SHA, so a row is
    never marked reviewed. Returns ``(rows, truncated)``: one row past the cap is
    fetched, so ``truncated`` means requests really were left out."""
    argv = ["search", "prs", "--review-requested=@me", "--state=open",
            "--sort=updated", "--json", _QUEUE_FIELDS, "--limit", str(_QUEUE_LIMIT + 1)]
    try:
        proc = _run_gh(argv, timeout=timeout)
    except FileNotFoundError as exc:
        raise GhSetupError("the `gh` CLI is not installed on this host") from exc
    except subprocess.TimeoutExpired as exc:
        raise GhError("`gh search prs` timed out") from exc
    except OSError as exc:  # the gateway could not start gh
        raise GhError("`gh search prs` could not start") from exc
    if proc.returncode != 0:
        tail = " ".join((proc.stderr or "").strip().splitlines()[-3:])
        if "auth login" in tail or "not logged" in tail.lower():
            raise GhSetupError(f"`gh` is not authenticated: {tail}")
        raise GhError(f"`gh search prs` failed (exit {proc.returncode}): {tail}")
    try:
        loaded = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise GhError("could not parse `gh search prs` output") from exc
    hits = [r for r in loaded if isinstance(r, dict) and _clip(r.get("url"))] if isinstance(loaded, list) else []
    rows = [{
        "url": _clip(r["url"]), "number": r.get("number") if isinstance(r.get("number"), int) else 0,
        "title": _clip(r.get("title")),
        "repo": _clip((r.get("repository") or {}).get("nameWithOwner")),
        "author": _clip((r.get("author") or {}).get("login")),
        "updated_at": _clip(r.get("updatedAt")), "draft": bool(r.get("isDraft")),
        "labels": [_clip(lb.get("name")) for lb in (r.get("labels") or [])[:_QUEUE_MAX_LABELS]
                   if isinstance(lb, dict)],
        "head_sha": "", "reviewed": False, "reviewed_stale": False,
    } for r in hits[:_QUEUE_LIMIT]]
    return rows, len(hits) > _QUEUE_LIMIT


# --- Pinned repos ------------------------------------------------------------

def repos_path(root: Path | None = None) -> Path:
    return store.data_dir(root) / "repos.json"


def read_repos(root: Path | None = None) -> list[dict]:
    """The user's pinned repos, newest-added first. ``[]`` when unset/unreadable.

    Read through the no-link guard and scrubbed on the way out, because this file
    sits in a directory a review worker can reach and `GET /repos` renders the
    result in the sidebar. Two distinct exposures, so two defences: a prompt-injected
    worker can plant a symlink at the path (the guard refuses to dereference it), and
    it can write a credential into a field of a legitimate file (redaction removes
    it). Values are read for display only, so scrubbing them changes nothing a caller
    depends on -- `owner`/`repo` are re-validated by the write path, and a real
    owner/repo never matches a credential shape.
    """
    within = store.data_dir(root)
    data = store.read_json_nolink(repos_path(root), within)
    if data is None:
        return []
    repos = data.get("repos")
    if not isinstance(repos, list):
        return []
    out: list[dict] = []
    for row in repos:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("owner"), str)
            or not row["owner"]
            or not isinstance(row.get("repo"), str)
            or not row["repo"]
        ):
            continue
        raw_host = row.get("host", _PUBLIC_GITHUB_HOST)
        if not isinstance(raw_host, str) or not raw_host.strip():
            continue
        normalized = {
            **row,
            "host": adapters.canonical_host(raw_host),
            "full_name": f"{row['owner']}/{row['repo']}",
        }
        out.append(_redact_repo(normalized))
    return out


def _redact_repo(row: dict) -> dict:
    """Scrub every string in a pinned-repo row -- keys as well as values.

    A worker writing this file controls key names too, so a credential can ride in
    either half; the report path learned the same lesson one module over. Non-string
    scalars pass through, and nested containers are walked so a value that is a dict
    or list cannot smuggle a string past an `isinstance(v, str)` test.
    """
    return {_redact_any(k): _redact_any(v) for k, v in row.items()}


def _redact_any(value: object) -> object:
    if isinstance(value, str):
        return pipeline_redact(value) if value else value
    if isinstance(value, dict):
        return {_redact_any(k): _redact_any(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_any(v) for v in value]
    return value


def _write_repos(repos: list[dict], root: Path | None = None) -> Path:
    store.ensure_layout(root)
    path = repos_path(root)
    payload = json.dumps({"repos": repos}, indent=2).encode("utf-8")
    store.atomic_write_locked(path, payload)
    return path


def repo_identity(owner: object, repo: object, host: object = _PUBLIC_GITHUB_HOST) -> str:
    """A case-insensitive, host-qualified key for one GitHub repository."""
    canonical = adapters.canonical_host(str(host or _PUBLIC_GITHUB_HOST))
    return f"{canonical}/{owner}/{repo}".lower()


def _same(a: dict, b_owner: str, b_repo: str, b_host: str) -> bool:
    """Repository identity is case-insensitive and includes its GitHub host."""
    return repo_identity(a.get("owner"), a.get("repo"), a.get("host")) == repo_identity(
        b_owner, b_repo, b_host
    )


def add_repo(
    owner: str,
    repo: str,
    root: Path | None = None,
    *,
    host: str = _PUBLIC_GITHUB_HOST,
) -> list[dict]:
    """Pin a repo (idempotent, most-recent first). Returns the new list."""
    canonical_host = adapters.canonical_host(host or _PUBLIC_GITHUB_HOST)
    with _REPOS_LOCK:
        repos = [
            row
            for row in read_repos(root)
            if not _same(row, owner, repo, canonical_host)
        ]
        repos.insert(0, {
            "host": canonical_host,
            "owner": owner,
            "repo": repo,
            "full_name": f"{owner}/{repo}",
            "added_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        })
        _write_repos(repos, root)
        return repos


def remove_repo(
    owner: str,
    repo: str,
    root: Path | None = None,
    *,
    host: str = _PUBLIC_GITHUB_HOST,
) -> list[dict]:
    """Unpin a repo. Returns the new list."""
    canonical_host = adapters.canonical_host(host or _PUBLIC_GITHUB_HOST)
    with _REPOS_LOCK:
        repos = [
            row
            for row in read_repos(root)
            if not _same(row, owner, repo, canonical_host)
        ]
        _write_repos(repos, root)
        return repos
