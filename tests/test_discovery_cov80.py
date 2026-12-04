"""``discovery.current_login`` — the one gh surface ``test_discovery.py`` skips.

It deliberately bypasses ``run_gh_json`` because ``--jq .login`` emits a BARE
STRING that the JSONL dict parser cannot represent, so it carries its own copy of
the error mapping. That copy is the thing under test here: "no gh", "not
authenticated" and a gateway refusal the person can clear must raise
:class:`~sage_lib.discovery.GhSetupError` (the UI offers setup instructions); a
non-zero exit, a timeout, an ``OSError`` and empty output must degrade to ``None``
rather than blocking the repo picker; and any other gateway refusal or run error
stays a :class:`~sage_lib.discovery.GhError` (the route answers 502), never "no
login".

Driven through the gateway's seam the same way as ``test_discovery.py``: a bound
:class:`tests.host_seam_fakes.FakeGithubCli`, so no real ``gh`` is required.
"""
import unittest

from code_review_sage.sage_lib import discovery

from .test_discovery import answering, bind_github_cli


class TestCurrentLogin(unittest.TestCase):
    def test_returns_the_bare_login_and_asks_the_gateway_for_it(self):
        cli = bind_github_cli(answering("octocat\n"))
        self.assertEqual(discovery.current_login(), "octocat")
        self.assertEqual(len(cli.calls), 1)
        self.assertEqual(cli.calls[0]["args"], ["api", "user", "--jq", ".login"])
        self.assertEqual(cli.calls[0]["command"], "GET user")
        self.assertEqual(cli.calls[0]["pin_host"], "")

    def test_empty_output_is_no_login_not_an_empty_string(self):
        bind_github_cli(answering("   \n"))
        self.assertIsNone(discovery.current_login())

    def test_an_unauthenticated_gh_is_a_setup_error_the_ui_can_act_on(self):
        bind_github_cli(answering(returncode=1, stderr="gh: To get started, run: gh auth login"))
        with self.assertRaises(discovery.GhSetupError) as ctx:
            discovery.current_login()
        self.assertIn("not authenticated", str(ctx.exception))

    def test_any_other_non_zero_exit_degrades_to_none(self):
        """A transient API failure must not be reported as a broken gh install."""
        bind_github_cli(answering(returncode=1, stderr="502 bad gateway"))
        self.assertIsNone(discovery.current_login())

    def test_no_gh_on_the_gateway_host_is_a_setup_error(self):
        bind_github_cli(answering(error="gh_unavailable"))
        with self.assertRaises(discovery.GhSetupError) as ctx:
            discovery.current_login()
        self.assertIn("not installed", str(ctx.exception))

    def test_a_timeout_degrades_to_none(self):
        bind_github_cli(answering(error="timeout"))
        self.assertIsNone(discovery.current_login())

    def test_an_os_error_degrades_to_none(self):
        def _raise(_args, _input):
            raise OSError("EAGAIN")

        bind_github_cli(_raise)
        self.assertIsNone(discovery.current_login())

    def test_a_refusal_the_person_can_clear_is_a_setup_error(self):
        for refused in ("not_enabled", "command_not_approved"):
            with self.subTest(refused=refused):
                bind_github_cli(answering(refused=refused))
                with self.assertRaises(discovery.GhSetupError):
                    discovery.current_login()

    def test_a_gateway_failure_is_an_error_not_no_login(self):
        for kwargs in ({"refused": "invalid_arguments"}, {"error": "audit_unavailable"}):
            with self.subTest(**kwargs):
                bind_github_cli(answering(**kwargs))
                with self.assertRaises(discovery.GhError) as ctx:
                    discovery.current_login()
                self.assertNotIsInstance(ctx.exception, discovery.GhSetupError)

    def test_no_seam_is_a_setup_error(self):
        # The autouse context declares no ``ctx.github_cli``.
        with self.assertRaises(discovery.GhSetupError):
            discovery.current_login()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
