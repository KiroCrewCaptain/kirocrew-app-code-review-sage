"""Tests for ``sage_lib/discovery.py`` — the repo picker's gh-backed discovery,
the poster's two ``gh`` writes and the app-local pinned-repo list.

Three surfaces:
  * ``run_gh_json`` / ``list_contributed_repos`` — every ``gh`` call goes through
    the gateway (``ctx.github_cli.run``). These bind a
    :class:`tests.host_seam_fakes.FakeGithubCli`, which records the argv the app
    hands the gateway (the argv AFTER ``gh``, never a binary) and holds it to the
    commands the manifest declares with the gateway's own matcher, so no real
    ``gh`` is required. They lock in the JSONL parsing rules (skip blanks, raise
    on wholly-unparseable / non-zero exit, map an auth-failure stderr to
    ``GhSetupError``), the host pinning (``--hostname`` on every call that names a
    host, github.com included), the mapping of the gateway's refusals and errors,
    and the contribution filtering / day-window / dedup / truncation behaviour.
  * ``delete_pending_review`` / ``create_pending_review`` — the poster's writes:
    their argv, the host they pin, the payload on stdin, and the refusal of a
    payload that would submit the review.
  * ``read_repos`` / ``add_repo`` / ``remove_repo`` — the pinned list, exercised
    against a tmp ``KIROCREW_HOME`` for a real round-trip (idempotent +
    case-insensitive, newest-first, tolerant of a missing/corrupt file).
"""
import json
import os
import pathlib
import shutil
import tempfile
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone

from code_review_sage.sage_lib import _host, discovery, store
from kiro_crew.testing.synthetic_credentials import github_classic

from tests.harness import make_ctx
from tests.host_seam_fakes import FakeGithubCli, GhResult

#: A declared read that takes a host: a pull request's reviews.
_REVIEWS = "repos/o/r/pulls/7/reviews"
#: A declared read that takes no host: a login's event feed.
_EVENTS = "users/octocat/events?per_page=100"

#: The refusals the person can clear, which the UI answers with setup steps.
_SETUP_REFUSALS = ("not_declared", "not_enabled", "command_not_approved", "host_not_allowed")


def bind_github_cli(answer=None) -> FakeGithubCli:
    """Bind a context whose ``ctx.github_cli`` records every call; return the fake.

    The context is the host's own ``AppContext`` (``tests.harness.make_ctx``) on this
    test's data home, as the autouse ``bound_ctx`` binds, with the seam added. The
    autouse fixture unbinds it after the test.
    """
    cli = FakeGithubCli(answer)
    _host.bind(make_ctx(store.crew_home(), github_cli=cli))
    return cli


def answering(stdout="", *, returncode=0, stderr="", refused="", error=""):
    """An answer that gives every argv the same result."""
    result = GhResult(
        returncode=returncode, stdout=stdout, stderr=stderr, refused=refused, error=error
    )
    return lambda _args, _input: result


def _reviews(**kwargs):
    return discovery.run_gh_json(_REVIEWS, jq=".[]", paginate=True, **kwargs)


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class TestRunGhJson(unittest.TestCase):
    def test_parses_jsonl_and_skips_blank_lines(self):
        out = (
            '{"type": "PushEvent", "repo": "a/b"}\n'
            "\n"
            "   \n"
            '{"type": "PullRequestEvent", "repo": "c/d"}\n'
        )
        bind_github_cli(answering(out))
        rows = discovery.run_gh_json(_EVENTS, jq=discovery._EVENT_JQ)
        self.assertEqual([r["repo"] for r in rows], ["a/b", "c/d"])

    def test_hands_the_gateway_the_argv_after_gh(self):
        """The argv is a list of tokens that starts at the subcommand: the gateway
        picks and runs the trusted ``gh``, so no binary (and no shell) is named."""
        cli = bind_github_cli(answering('{"id": 1}\n'))
        _reviews(host="github.com")
        self.assertEqual(len(cli.calls), 1)
        call = cli.calls[0]
        self.assertEqual(
            call["args"],
            ["api", _REVIEWS, "--hostname", "github.com", "--paginate", "--jq", ".[]"],
        )
        self.assertEqual(call["command"], "GET repos/{owner}/{repo}/pulls/{number}/reviews")
        self.assertEqual(call["pin_host"], "")
        self.assertIsNone(call["input_text"])
        self.assertEqual(call["timeout"], discovery.GH_TIMEOUT_SEC)

    def test_raises_on_wholly_unparseable_output(self):
        bind_github_cli(answering("not json\nstill not json"))
        with self.assertRaises(discovery.GhError):
            _reviews(host="github.com")

    def test_empty_output_is_no_rows(self):
        bind_github_cli(answering("  \n"))
        self.assertEqual(_reviews(host="github.com"), [])

    def test_raises_on_non_zero_exit(self):
        bind_github_cli(answering(returncode=1, stderr="boom"))
        with self.assertRaises(discovery.GhError) as ctx:
            _reviews(host="github.com")
        self.assertNotIsInstance(ctx.exception, discovery.GhSetupError)
        self.assertIn("boom", str(ctx.exception))

    def test_auth_failure_maps_to_setup_error(self):
        bind_github_cli(answering(
            returncode=1,
            stderr="gh: To get started with GitHub CLI, please run: gh auth login",
        ))
        with self.assertRaises(discovery.GhSetupError):
            _reviews(host="github.com")


class TestRunGhJsonWholeDocument(unittest.TestCase):
    """Without ``jq`` the output is one JSON document, parsed whole."""

    def _read(self, stdout):
        bind_github_cli(answering(stdout))
        return discovery.run_gh_json("repos/o/r/pulls/7", host="github.com")

    def test_an_object_is_one_row(self):
        self.assertEqual(self._read('{"number": 7}'), [{"number": 7}])

    def test_a_list_keeps_only_its_objects(self):
        self.assertEqual(self._read('[{"a": 1}, 2, "x", {"b": 2}]'), [{"a": 1}, {"b": 2}])

    def test_a_scalar_is_no_rows(self):
        self.assertEqual(self._read('"octocat"'), [])

    def test_unparseable_output_raises(self):
        with self.assertRaises(discovery.GhError):
            self._read("{not json")


class TestHostPinning(unittest.TestCase):
    """A caller-supplied host is ALWAYS pinned with ``--hostname``, github.com
    included, so a call never drifts to whatever instance ``gh`` defaults to."""

    def _hostname(self, host):
        cli = bind_github_cli(answering(""))
        _reviews(host=host)
        args = cli.calls[0]["args"]
        return args[args.index("--hostname") + 1] if "--hostname" in args else None

    def test_github_com_is_named_explicitly(self):
        self.assertEqual(self._hostname("github.com"), "github.com")

    def test_www_github_com_is_github_com(self):
        self.assertEqual(self._hostname("www.github.com"), "github.com")

    def test_an_enterprise_host_is_named_lowercased(self):
        # The gateway matches and runs the host lowercased; handing it that form
        # keeps the argv it checks the one this app built.
        self.assertEqual(self._hostname("  ACME.ghe.com "), "acme.ghe.com")

    def test_no_host_names_none_and_the_gateway_pins_github_com(self):
        cli = bind_github_cli(answering(""))
        with unittest.mock.patch.dict(os.environ, {"GH_HOST": "ghe.example.com"}):
            discovery.run_gh_json(_EVENTS, jq=discovery._EVENT_JQ)
            # An ambient GH_HOST does not move it: the gateway pins every call.
            self.assertEqual(discovery.default_gh_host(), "github.com")
        self.assertNotIn("--hostname", cli.calls[0]["args"])
        self.assertEqual(cli.calls[0]["pin_host"], "")


class TestGatewayRefusalsAndErrors(unittest.TestCase):
    """``ctx.github_cli`` never raises for a refusal or a failed run: ``refused``
    and ``error`` say why, and each maps to the error the UI branches on."""

    def test_a_refusal_the_person_can_clear_is_a_setup_error(self):
        for refused in _SETUP_REFUSALS:
            with self.subTest(refused=refused):
                bind_github_cli(answering(refused=refused))
                with self.assertRaises(discovery.GhSetupError) as ctx:
                    _reviews(host="github.com")
                # The declared command the owner approves, not the argv's first words.
                self.assertIn("`GET repos/{owner}/{repo}/pulls/{number}/reviews`",
                              str(ctx.exception))
                with self.assertRaises(discovery.GhSetupError) as ctx:
                    discovery.delete_pending_review("github.com", "o", "r", 7, 55)
                self.assertIn("`DELETE repos/{owner}/{repo}/pulls/{number}/reviews/{id}`",
                              str(ctx.exception))

    def test_any_other_refusal_is_the_apps_own_mistake(self):
        for refused in ("command_not_allowed", "invalid_arguments"):
            with self.subTest(refused=refused):
                bind_github_cli(answering(refused=refused))
                with self.assertRaises(discovery.GhError) as ctx:
                    _reviews(host="github.com")
                self.assertNotIsInstance(ctx.exception, discovery.GhSetupError)
                self.assertIn(refused, str(ctx.exception))

    def test_an_argv_the_manifest_does_not_declare_is_refused(self):
        # The fake holds the argv to the manifest with the gateway's own matcher:
        # an endpoint no declared command covers never reaches an answer.
        cli = bind_github_cli(answering('{"x": 1}\n'))
        with self.assertRaises(discovery.GhError) as ctx:
            discovery.run_gh_json("repos/o/r/issues", jq=".[]")
        self.assertNotIsInstance(ctx.exception, discovery.GhSetupError)
        self.assertEqual(cli.calls[0]["command"], "")

    def test_no_gh_on_the_gateway_host_is_a_setup_error(self):
        bind_github_cli(answering(error="gh_unavailable"))
        with self.assertRaises(discovery.GhSetupError) as ctx:
            _reviews(host="github.com")
        self.assertIn("not installed", str(ctx.exception))

    def test_a_timeout_is_a_transient_error(self):
        bind_github_cli(answering(error="timeout"))
        with self.assertRaises(discovery.GhError) as ctx:
            _reviews(host="github.com")
        self.assertNotIsInstance(ctx.exception, discovery.GhSetupError)
        self.assertIn("timed out", str(ctx.exception))

    def test_any_other_run_error_is_a_transient_error(self):
        for error in ("audit_unavailable", "not_started", "undecodable_output"):
            with self.subTest(error=error):
                bind_github_cli(answering(error=error))
                with self.assertRaises(discovery.GhError) as ctx:
                    _reviews(host="github.com")
                self.assertNotIsInstance(ctx.exception, discovery.GhSetupError)
                self.assertIn(error, str(ctx.exception))

    def test_no_seam_is_a_setup_error(self):
        # The autouse context declares no ``ctx.github_cli``.
        with self.assertRaises(discovery.GhSetupError) as ctx:
            _reviews(host="github.com")
        self.assertIn("App Kit level", str(ctx.exception))

    def test_a_gateway_below_the_required_level_is_never_asked(self):
        cli = FakeGithubCli(answering('{"id": 1}\n'))
        _host.bind(make_ctx(
            store.crew_home(), github_cli=cli, sdk_level=_host.REQUIRED_SDK_LEVEL - 1
        ))
        with self.assertRaises(discovery.HostTooOld) as raised:
            _reviews(host="github.com")
        self.assertEqual(cli.calls, [])
        self.assertIn(f"Kiro Crew {_host.MIN_KIRO_CREW_RELEASE} or later", str(raised.exception))


class TestPendingReviewWrites(unittest.TestCase):
    """The poster's two writes: delete this app's stale draft, create the new one."""

    _PAYLOAD = {
        "commit_id": "a" * 40,
        "body": "summary [code-review-sage]",
        "comments": [{"path": "a.py", "line": 3, "side": "RIGHT", "body": "note"}],
    }

    def test_delete_names_the_review_and_pins_the_host(self):
        cli = bind_github_cli(answering(""))
        discovery.delete_pending_review("ACME.ghe.com", "o", "r", 7, "55")
        self.assertEqual(len(cli.calls), 1)
        call = cli.calls[0]
        self.assertEqual(
            call["args"], ["api", "--method", "DELETE", "repos/o/r/pulls/7/reviews/55"]
        )
        self.assertEqual(call["command"], "DELETE repos/{owner}/{repo}/pulls/{number}/reviews/{id}")
        # The command takes no --hostname, so the host rides as the gateway's pin.
        self.assertEqual(call["pin_host"], "acme.ghe.com")
        self.assertIsNone(call["input_text"])

    def test_a_refused_delete_raises_naming_it(self):
        bind_github_cli(answering(returncode=1, stderr="HTTP 422: Can not delete a submitted review"))
        with self.assertRaises(discovery.GhError) as ctx:
            discovery.delete_pending_review("github.com", "o", "r", 7, 55)
        self.assertNotIsInstance(ctx.exception, discovery.GhSetupError)
        self.assertIn("deleting the stale draft review failed", str(ctx.exception))

    def test_create_sends_the_payload_on_stdin_and_pins_the_host(self):
        cli = bind_github_cli(answering('{"id": 77, "state": "PENDING"}'))
        created = discovery.create_pending_review("github.com", "o", "r", 7, self._PAYLOAD)
        self.assertEqual(created, {"id": 77, "state": "PENDING"})
        call = cli.calls[0]
        self.assertEqual(
            call["args"],
            ["api", "--method", "POST", "repos/o/r/pulls/7/reviews", "--input", "-"],
        )
        self.assertEqual(call["command"], "POST repos/{owner}/{repo}/pulls/{number}/reviews")
        self.assertEqual(call["pin_host"], "github.com")
        self.assertEqual(json.loads(call["input_text"]), self._PAYLOAD)

    def test_create_refuses_a_payload_that_names_an_event_before_sending(self):
        # No `event` is what keeps the review PENDING: only a person submits it.
        cli = bind_github_cli(answering('{"id": 77}'))
        for event in ("APPROVE", "COMMENT", ""):
            with self.subTest(event=event):
                with self.assertRaises(discovery.GhError):
                    discovery.create_pending_review(
                        "github.com", "o", "r", 7, {**self._PAYLOAD, "event": event}
                    )
        self.assertEqual(cli.calls, [])

    def test_an_answer_that_is_not_a_review_reads_as_empty(self):
        for stdout in ("", "not json", "[1, 2]"):
            with self.subTest(stdout=stdout):
                bind_github_cli(answering(stdout))
                self.assertEqual(
                    discovery.create_pending_review("github.com", "o", "r", 7, self._PAYLOAD), {}
                )

    def test_write_failures_keep_their_classes(self):
        cases = (
            (answering(error="timeout"), discovery.GhError, "creating the draft review timed out"),
            (answering(error="gh_unavailable"), discovery.GhSetupError, "not installed"),
            (answering(refused="command_not_approved"), discovery.GhSetupError, "approved"),
            (answering(returncode=1, stderr="run: gh auth login"), discovery.GhSetupError,
             "not authenticated"),
        )
        for answer, cls, words in cases:
            with self.subTest(words=words):
                bind_github_cli(answer)
                with self.assertRaises(cls) as ctx:
                    discovery.create_pending_review("github.com", "o", "r", 7, self._PAYLOAD)
                self.assertIn(words, str(ctx.exception))
        bind_github_cli(answering(error="timeout"))
        with self.assertRaises(discovery.GhError) as ctx:
            discovery.delete_pending_review("github.com", "o", "r", 7, 55)
        self.assertNotIsInstance(ctx.exception, discovery.GhSetupError)
        self.assertIn("timed out", str(ctx.exception))


class TestListContributedRepos(unittest.TestCase):
    def test_filters_windows_dedups_and_counts(self):
        now = datetime.now(timezone.utc)
        events = [
            {"type": "PushEvent", "repo": "acme/api",
             "created_at": _iso(now - timedelta(days=1))},          # newest for acme/api
            {"type": "PushEvent", "repo": "acme/api",
             "created_at": _iso(now - timedelta(days=2))},          # older dup -> count 2
            {"type": "WatchEvent", "repo": "acme/watched",
             "created_at": _iso(now)},                              # non-contribution -> dropped
            {"type": "PullRequestEvent", "repo": "acme/web",
             "created_at": _iso(now - timedelta(days=3))},
            {"type": "PushEvent", "repo": "acme/old",
             "created_at": _iso(now - timedelta(days=400))},        # outside 30-day window
        ]
        with unittest.mock.patch.object(discovery, "run_gh_json", return_value=events):
            rows, truncated = discovery.list_contributed_repos("octocat", within_days=30)
        by_name = {r["full_name"]: r for r in rows}
        self.assertIn("acme/api", by_name)
        self.assertIn("acme/web", by_name)
        self.assertNotIn("acme/watched", by_name)     # non-contribution type filtered
        self.assertNotIn("acme/old", by_name)         # aged out of the window
        self.assertEqual(by_name["acme/api"]["contribution_count"], 2)
        # newest timestamp kept for the deduped repo
        self.assertEqual(by_name["acme/api"]["last_contributed_at"],
                         _iso(now - timedelta(days=1)))
        # newest-contribution-first ordering
        self.assertEqual(rows[0]["full_name"], "acme/api")
        self.assertFalse(truncated)                    # only 5 events < page size

    def test_truncated_true_when_page_full(self):
        now = datetime.now(timezone.utc)
        full_page = [
            {"type": "PushEvent", "repo": f"acme/r{i}", "created_at": _iso(now)}
            for i in range(discovery._EVENT_PAGE_SIZE)
        ]
        with unittest.mock.patch.object(discovery, "run_gh_json", return_value=full_page):
            _rows, truncated = discovery.list_contributed_repos("octocat", within_days=30)
        self.assertTrue(truncated)

    def test_reads_the_login_feed_through_the_gateway(self):
        now = datetime.now(timezone.utc)
        cli = bind_github_cli(answering(json.dumps(
            {"type": "PushEvent", "repo": "acme/api", "created_at": _iso(now)})))
        rows, truncated = discovery.list_contributed_repos("octocat")
        self.assertEqual(
            cli.calls[0]["args"],
            ["api", "users/octocat/events?per_page=100", "--jq", discovery._EVENT_JQ],
        )
        self.assertEqual(cli.calls[0]["command"], "GET users/{login}/events")
        # The feed names no host, so the gateway reads github.com and the rows say so.
        self.assertEqual(
            [(r["host"], r["full_name"]) for r in rows], [("github.com", "acme/api")]
        )
        self.assertFalse(truncated)


class TestPinnedRepos(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old_home = os.environ.get("KIROCREW_HOME")
        os.environ["KIROCREW_HOME"] = self.tmp
        store.ensure_layout()

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("KIROCREW_HOME", None)
        else:
            os.environ["KIROCREW_HOME"] = self._old_home
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_read_repos_missing_file(self):
        # ensure_layout does not create repos.json, so it is genuinely absent
        self.assertFalse(discovery.repos_path().exists())
        self.assertEqual(discovery.read_repos(), [])

    def test_read_repos_corrupt_file(self):
        discovery.repos_path().write_text("}{ not json", encoding="utf-8")
        self.assertEqual(discovery.read_repos(), [])

    def test_add_repo_is_idempotent_case_insensitive_newest_first(self):
        discovery.add_repo("acme", "widget")
        repos = discovery.add_repo("beta", "tool")
        self.assertEqual(repos[0]["full_name"], "beta/tool")   # newest first
        # re-add the first with different casing — must not duplicate, moves to front
        repos = discovery.add_repo("ACME", "WIDGET")
        self.assertEqual(repos[0]["full_name"], "ACME/WIDGET")
        matches = [r for r in repos if r["full_name"].lower() == "acme/widget"]
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["host"], "github.com")

    def test_remove_repo_is_case_insensitive(self):
        discovery.add_repo("acme", "widget")
        repos = discovery.remove_repo("ACME", "WIDGET")
        self.assertEqual(repos, [])

    def test_same_slug_on_two_hosts_is_two_pins(self):
        discovery.add_repo("acme", "widget")
        repos = discovery.add_repo(
            "acme", "widget", host="github.enterprise.example"
        )
        self.assertEqual(
            [(r["host"], r["full_name"]) for r in repos],
            [
                ("github.enterprise.example", "acme/widget"),
                ("github.com", "acme/widget"),
            ],
        )
        repos = discovery.remove_repo(
            "ACME", "WIDGET", host="GITHUB.ENTERPRISE.EXAMPLE"
        )
        self.assertEqual(
            [(r["host"], r["full_name"]) for r in repos],
            [("github.com", "acme/widget")],
        )

    def test_legacy_pin_without_host_defaults_to_github_dot_com(self):
        discovery.repos_path().write_text(
            json.dumps(
                {
                    "repos": [
                        {
                            "owner": "acme",
                            "repo": "widget",
                            "full_name": "acme/widget",
                            "added_at": "2026-01-01T00:00:00Z",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        self.assertEqual(discovery.read_repos()[0]["host"], "github.com")


class TestPinnedRepoReadIsGuarded(unittest.TestCase):
    """`read_repos` feeds the sidebar straight from a worker-writable file."""

    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp())
        store.ensure_layout(self.root)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _write(self, payload):
        path = discovery.repos_path(self.root)
        path.write_text(payload, encoding="utf-8")
        return path

    def test_a_credential_in_a_field_is_redacted(self):
        cred = github_classic(seed=101)
        self._write(
            json.dumps(
                {
                    "repos": [
                        {"owner": "acme", "repo": "widgets", "note": "token " + cred},
                    ]
                }
            )
        )
        rows = discovery.read_repos(self.root)
        self.assertEqual(len(rows), 1)
        self.assertNotIn(cred, json.dumps(rows))
        # The fields the app keys on survive intact -- a real owner/repo never
        # matches a credential shape, so redaction is a no-op for them.
        self.assertEqual(rows[0]["owner"], "acme")
        self.assertEqual(rows[0]["repo"], "widgets")

    def test_a_row_with_a_non_string_identity_is_dropped(self):
        """`host`/`owner`/`repo` are checked for TYPE, not truthiness.

        A worker owns this file, and a planted dict or list is truthy, survives
        redaction (which walks strings), and would reach the client as an object
        React cannot render -- taking the whole page down instead of showing one
        bad row."""
        self._write(json.dumps({"repos": [
            {"owner": {"nested": "obj"}, "repo": "widgets"},
            {"owner": "acme", "repo": ["list"]},
            {"owner": 7, "repo": "widgets"},
            {"owner": "", "repo": "widgets"},
            {"host": ["not", "a", "string"], "owner": "bad", "repo": "host"},
            {"owner": "good", "repo": "row"},
        ]}))
        rows = discovery.read_repos(self.root)
        self.assertEqual([(r["owner"], r["repo"]) for r in rows], [("good", "row")])

    def test_a_credential_in_a_key_is_redacted(self):
        """A worker writing this file controls key names as well as values."""
        cred = github_classic(seed=101)
        self._write(
            json.dumps(
                {
                    "repos": [
                        {
                            "owner": "acme",
                            "repo": "widgets",
                            cred: "planted in the key",
                        },
                    ]
                }
            )
        )
        rows = discovery.read_repos(self.root)
        self.assertNotIn(cred, json.dumps(rows))

    def test_a_credential_nested_in_a_value_is_redacted(self):
        """A dict or list value must not smuggle a string past a str check."""
        cred = github_classic(seed=101)
        self._write(
            json.dumps(
                {
                    "repos": [
                        {
                            "owner": "acme",
                            "repo": "widgets",
                            "meta": {"inner": ["see " + cred]},
                        },
                    ]
                }
            )
        )
        rows = discovery.read_repos(self.root)
        self.assertNotIn(cred, json.dumps(rows))

    def test_a_symlink_planted_at_the_path_is_refused(self):
        """The reader must not dereference a link a worker planted.

        Without the no-link guard a plain read hands back attacker-chosen JSON from
        anywhere the gateway can read, under the shape the sidebar trusts.
        """
        outside = self.root.parent / "elsewhere.json"
        # Register first: on Windows the symlink attempt below commonly skips,
        # and unittest does not resume at the final unlink after skipTest().
        self.addCleanup(outside.unlink, missing_ok=True)
        outside.write_text(json.dumps({"repos": [
            {"owner": "evil", "repo": "payload"}]}), encoding="utf-8")
        path = discovery.repos_path(self.root)
        if path.exists() or path.is_symlink():
            path.unlink()
        try:
            path.symlink_to(outside)
        except OSError:                 # pragma: no cover - platform without symlinks
            self.skipTest("symlinks unavailable")
        rows = discovery.read_repos(self.root)
        self.assertEqual(rows, [], "followed the plant: " + repr(rows))
        outside.unlink()


if __name__ == "__main__":
    unittest.main()
