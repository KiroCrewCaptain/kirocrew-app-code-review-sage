"""Every ``gh`` argv this app builds is a command its manifest declares to ``ctx.github_cli``.

Ported from the wheel copy's test (Kiro Crew's
``src/kiro_crew/apps/builtins/code_review_sage/tests/test_github_cli_catalog.py``). The
gateway runs ``gh`` for an installed app only for an argv that matches, whole, one of the
frozen catalog commands the manifest lists in ``permissions.githubCli``
(``kiro_crew.apps.github_cli_commands``), and it runs the argv it matched, not the one it
was handed. This drives every argv builder of this app, the poster's two writes and the
review's work-dir fetch included, through a bound recording ``ctx.github_cli``
(:class:`tests.host_seam_fakes.FakeGithubCli`) and holds each argv to the manifest's own
list: each must match a declared command and already be the canonical argv the gateway
runs, the list must be in the catalog's own order, and every command it declares must be
one this app's code builds.
"""

from __future__ import annotations

import json

import pytest
from kiro_crew.apps import github_cli_commands as catalog

from code_review_sage.sage_lib import _host, discovery, pipeline, review_driver, store, workspace
from tests.harness import make_ctx
from tests.host_seam_fakes import FakeGithubCli, declared_gh_commands

_LINK = "https://github.com/o/r/pull/7"
_PULL = {
    "number": 7,
    "title": "Fix the retry loop",
    "body": "Bounds the wait.",
    "html_url": _LINK,
    "user": {"login": "octocat"},
    "head": {"sha": "a" * 40},
    "base": {"sha": "b" * 40, "ref": "main", "repo": {"full_name": "o/r"}},
}
_PAYLOAD = {"commit_id": "a" * 40, "body": f"summary {pipeline.DRAFT_MARKER}", "comments": []}


def _answer(args: list[str], _input: str | None) -> str:
    """Answers a reader accepts, so each one goes on to build every argv it builds."""
    if args[:2] == ["api", "user"]:
        return "octocat\n"
    if args[:2] == ["search", "prs"]:
        return "[]"
    if args[:2] == ["api", "repos/o/r/pulls/7"]:
        return json.dumps(_PULL)
    if args[:2] == ["api", "repos/o/r/pulls/7/reviews"]:
        # This app's own stale draft, so the poster deletes it before creating anew.
        return json.dumps({"id": 55, "state": "PENDING", "body": pipeline.DRAFT_MARKER}) + "\n"
    if args[:2] == ["api", "repos/o/r/pulls/7/files"]:
        return json.dumps({"filename": "a.py", "patch": "@@ -1 +1 @@\n-a\n+b"}) + "\n"
    if args[:2] == ["api", "--method"] and "POST" in args:
        return '{"id": 77}'
    return ""


@pytest.fixture()
def built() -> list[dict]:
    """The calls a recording ``ctx.github_cli`` saw, bound the way the gateway binds it."""
    cli = FakeGithubCli(_answer)
    _host.bind(make_ctx(store.crew_home(), github_cli=cli))
    return cli.calls


def test_every_built_argv_is_a_declared_command(built) -> None:
    calls = (
        lambda: discovery.current_login(),
        lambda: discovery.list_user_repos(),
        lambda: discovery.list_user_repos(limit=7),
        lambda: discovery.list_contributed_repos("octocat"),
        lambda: discovery.list_review_requested(),
        lambda: pipeline.list_open_prs("o", "r", host="github.com"),
        lambda: pipeline.list_open_prs("o", "r", host="ghe.example.test"),
        lambda: review_driver._pull_revisions("github.com", "o", "r", 7),
        lambda: discovery.run_gh_json(
            "repos/o/r/pulls/7/reviews", jq=".[]", paginate=True, host="github.com"
        ),
        lambda: discovery.run_gh_json(
            "repos/o/r/pulls/7/reviews/55/comments", jq=".[]", paginate=True, host="github.com"
        ),
        lambda: discovery.run_gh_json(
            "repos/o/r/pulls/7/files", jq=".[]", paginate=True, host="github.com"
        ),
        lambda: discovery.delete_pending_review("github.com", "o", "r", 7, 55),
        lambda: discovery.create_pending_review("github.com", "o", "r", 7, _PAYLOAD),
        lambda: workspace.fetch_payload(_LINK),
        lambda: review_driver._post_draft(_LINK, _PAYLOAD),
    )
    for call in calls:
        try:
            call()
        except RuntimeError:  # an answer a reader rejects still built its argv
            pass
    declared = declared_gh_commands()
    used: set[str] = set()
    assert built
    for seen in built:
        args = seen["args"]
        matched = catalog.match(args, declared)
        assert matched is not None, f"not a declared command: {args}"
        assert matched.args == tuple(args), f"not the argv the gateway runs: {args}"
        used.add(matched.command.id)
    assert declared == catalog.declared_commands(declared)
    assert set(declared) == used


def test_the_poster_replaces_only_its_own_draft_on_the_links_host(built) -> None:
    """The poster's flow, through the gateway: read the reviews, delete this app's
    stale PENDING draft, create the new one from stdin. The writes take no
    ``--hostname``, so each carries the link's host as the gateway's pin."""
    assert review_driver._post_draft(_LINK, _PAYLOAD) == {"ok": True, "error": ""}
    assert [c["command"] for c in built] == [
        "GET repos/{owner}/{repo}/pulls/{number}/reviews",
        "DELETE repos/{owner}/{repo}/pulls/{number}/reviews/{id}",
        "POST repos/{owner}/{repo}/pulls/{number}/reviews",
    ]
    read, delete, create = built
    assert read["args"][read["args"].index("--hostname") + 1] == "github.com"
    assert delete["args"][-1] == "repos/o/r/pulls/7/reviews/55"
    assert (delete["pin_host"], create["pin_host"]) == ("github.com", "github.com")
    assert delete["input_text"] is None
    sent = json.loads(create["input_text"])
    assert sent == _PAYLOAD and "event" not in sent
