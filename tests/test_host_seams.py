"""Every host seam this app reads, and what it does on a gateway without it.

The App Kit seams (``ctx.require_owner``, ``ctx.sdk_level``, ``ctx.audit``,
``ctx.turns``, ``ctx.github_cli``, ``ctx.chat_launch``, ``ctx.data_home``) are read
off the bound context with ``getattr``; the file guards and the redaction come from
the backend SDK, looked up by name (``sage_lib/_host.py``). For each one this pins
the fallback, and that the fallback is never MORE permissive than the host: no owner
gate refuses every write, no redaction withholds the text, no no-follow read refuses
the read, no file lock refuses the consolidation, no turn pool refuses the review.
"""

from __future__ import annotations

import asyncio
import json
import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from code_review_sage.backend import _host, routes
from code_review_sage.sage_lib import _host as lib_host
from code_review_sage.sage_lib import learning, report, review_pool, store
from tests.fixtures import OwnerRequest
from tests.harness import make_ctx


def _body(resp) -> dict:
    return json.loads(resp.body)


class TestTheOwnerGate(unittest.IsolatedAsyncioTestCase):
    async def test_the_host_gate_gets_the_bare_operation_name(self) -> None:
        seen: list[str] = []

        async def gate(request, operation):
            seen.append(operation)
            return None

        _host.bind(SimpleNamespace(require_owner=gate))
        self.assertIsNone(await routes.require_owner_dashboard_request(object(), "code_review_sage.review"))
        self.assertEqual(seen, ["review"])

    async def test_the_host_refusal_is_returned_unchanged(self) -> None:
        refusal = object()

        async def gate(request, operation):
            return refusal

        _host.bind(SimpleNamespace(require_owner=gate))
        self.assertIs(await routes.require_owner_dashboard_request(object(), "x"), refusal)

    async def test_no_seam_refuses_everyone_the_owner_included(self) -> None:
        for ctx in (SimpleNamespace(), None):
            with self.subTest(ctx=ctx):
                _host.unbind()
                if ctx is not None:
                    _host.bind(ctx)
                resp = await routes.require_owner_dashboard_request(OwnerRequest(), "review")
                self.assertEqual(resp.status, 403)
                self.assertEqual(_body(resp)["code"], "owner_only")

    async def test_the_real_host_gate_admits_the_owner_and_audits_as_the_app(self) -> None:
        # The autouse context is the host's own AppContext.
        self.assertIsNone(await routes.require_owner_dashboard_request(OwnerRequest(), "review"))
        stranger = OwnerRequest()
        stranger["user"] = "someone-else"
        resp = await routes.require_owner_dashboard_request(stranger, "code_review_sage.review")
        self.assertEqual(resp.status, 403)


class TestTheAuditSeam(unittest.TestCase):
    def test_sel_writes_through_ctx_audit(self) -> None:
        sink = mock.Mock()
        _host.bind(SimpleNamespace(audit=sink))
        routes.sel().log_api_access(
            caller="code-review-sage", operation="update_review_settings",
            outcome="success", resources="config.json#review(effort)",
        )
        sink.record.assert_called_once_with(
            "update_review_settings", "success",
            resources="config.json#review(effort)", error="",
        )

    def test_no_seam_raises_so_the_caller_logs_it(self) -> None:
        _host.bind(SimpleNamespace())
        with self.assertRaises(_host.HostCapabilityMissing):
            routes.sel()


class TestTheCapabilityReport(unittest.TestCase):
    def test_a_level_0_gateway_without_seams_is_reported_degraded(self) -> None:
        health = mock.Mock()
        ctx = SimpleNamespace(data_dir=None, health=health)
        with self.assertLogs("kirocrew.app.code-review-sage", logging.WARNING):
            routes.register_routes(ctx)
        issues = [c.args[0] for c in health.mark_degraded.call_args_list]
        self.assertTrue(any("App Kit level 0" in i for i in issues), issues)
        self.assertTrue(any("ctx.require_owner" in i for i in issues), issues)
        self.assertTrue(any("ctx.audit" in i for i in issues), issues)
        self.assertTrue(any(f"needs {lib_host.REQUIRED_SDK_LEVEL}" in i for i in issues), issues)

    def test_a_current_gateway_reports_only_the_seams_it_lacks(self) -> None:
        from tests.host_seam_fakes import FakeGithubCli, FakeTurns

        bare = make_ctx(Path(tempfile.mkdtemp()))
        issues = _host.capability_issues(bare)
        self.assertTrue(any("ctx.turns" in i for i in issues), issues)
        self.assertTrue(any("ctx.github_cli" in i for i in issues), issues)
        full = make_ctx(Path(tempfile.mkdtemp()), turns=FakeTurns(), github_cli=FakeGithubCli())
        self.assertEqual(_host.capability_issues(full), [])

    def test_a_context_naming_another_data_dir_is_logged(self) -> None:
        ctx = make_ctx(Path(tempfile.mkdtemp()))
        ctx.data_dir = Path(tempfile.mkdtemp()) / "elsewhere"
        with self.assertLogs("kirocrew.app.code-review-sage", logging.WARNING) as logs:
            routes.register_routes(ctx)
        self.assertTrue(any("is not the library's data directory" in m for m in logs.output))


class TestRedactionFailsClosed(unittest.TestCase):
    def test_the_host_pass_is_used(self) -> None:
        from kiro_crew.apps import backend_sdk
        from kiro_crew.testing.synthetic_credentials import github_classic

        self.assertIs(store.scrub_outbound, backend_sdk.scrub_outbound)
        # A token in its published format (a valid checksum): the host's rule table
        # masks nothing else.
        token = github_classic(seed=119)
        self.assertNotIn(token, store.redact_text("token " + token))

    def test_no_host_pass_withholds_the_text(self) -> None:
        with mock.patch.object(store, "scrub_outbound", None):
            self.assertEqual(store.redact_text("anything at all"), store.REDACTION_UNAVAILABLE)
            self.assertEqual(store.redact_text(""), "")
            # Every other module's redactor is this one.
            self.assertEqual(learning._redact("x"), store.REDACTION_UNAVAILABLE)
            from code_review_sage.sage_lib import pipeline, review_driver

            self.assertEqual(pipeline._redact("x"), store.REDACTION_UNAVAILABLE)
            self.assertEqual(review_driver._redact("x"), store.REDACTION_UNAVAILABLE)

    def test_a_pass_that_fails_withholds_the_text(self) -> None:
        def _boom(_text):
            raise RuntimeError("no policy")

        with mock.patch.object(store, "scrub_outbound", _boom):
            self.assertEqual(store.redact_text("anything"), store.REDACTION_UNAVAILABLE)


class TestNoFollowReadsFailClosed(unittest.TestCase):
    def test_no_host_reader_refuses_even_a_real_file(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        target = tmp / "rec.json"
        target.write_text('{"ok": true}', encoding="utf-8")
        self.assertEqual(store.read_json_nolink(target, tmp), {"ok": True})
        with mock.patch.object(store, "read_bytes_nofollow", None):
            self.assertIsNone(store.read_json_nolink(target, tmp))
            self.assertIsNone(store.read_text_nolink(target, tmp))


class TestTheSdkLookup(unittest.TestCase):
    def test_a_missing_name_is_none_and_a_published_one_is_the_sdks(self) -> None:
        from kiro_crew.apps import backend_sdk

        self.assertIsNone(lib_host.sdk("no_such_name_here"))
        self.assertIs(lib_host.sdk("atomic_write"), backend_sdk.atomic_write)
        with self.assertRaises(lib_host.HostCapabilityMissing):
            lib_host.require_sdk("no_such_name_here")

    def test_an_sdk_older_than_the_app_requires_reads_as_absent(self) -> None:
        with mock.patch.object(lib_host, "_sdk_module", lambda: SimpleNamespace(
                SDK_LEVEL=lib_host.REQUIRED_SDK_LEVEL - 1, atomic_write=object())):
            self.assertIsNone(lib_host.sdk("atomic_write"))

    def test_a_seam_below_the_level_reads_as_absent(self) -> None:
        old = SimpleNamespace(sdk_level=lib_host.REQUIRED_SDK_LEVEL - 1, turns=object())
        lib_host.bind(old)
        self.assertIsNone(lib_host.seam("turns"))
        new = SimpleNamespace(sdk_level=lib_host.REQUIRED_SDK_LEVEL, turns=object())
        lib_host.bind(new)
        self.assertIs(lib_host.seam("turns"), new.turns)

    def test_the_data_home_is_the_gateways(self) -> None:
        from kiro_crew.config.paths import config_dir

        self.assertEqual(store.crew_home(), Path(config_dir()))

    def test_the_slug_grammar_restatement_is_the_hosts(self) -> None:
        from kiro_crew.artifact_store.rules import _SLUG_RE

        self.assertEqual(report._SLUG_RE.pattern, _SLUG_RE.pattern)


class TestTheConsolidationLockFailsClosed(unittest.TestCase):
    def test_no_host_lock_helpers_refuse_the_lock(self) -> None:
        with mock.patch.object(learning, "_file_lock", None):
            with self.assertRaises(OSError):
                learning._lock_helpers()

    def test_the_slug_reporter_matches_the_hosts(self) -> None:
        from kiro_crew.slugs import refused_slug_char

        for typed in ("ok-name", "Отчет", "İstanbul", "a\u202eb", "u\u0308", "a b", ".x"):
            with self.subTest(typed=typed):
                self.assertEqual(learning.refused_slug_char(typed), refused_slug_char(typed))


class TestTheReviewFailsClosed(unittest.IsolatedAsyncioTestCase):
    async def test_no_turn_pool_refuses_the_review(self) -> None:
        _host.bind(make_ctx(Path(tempfile.mkdtemp())))
        pool = review_pool.ReviewPool()
        with self.assertRaises(review_pool.ReviewRuntimeUnavailable):
            await pool.send("t", work_dir=tempfile.mkdtemp())
        with self.assertRaises(review_pool.ReviewRuntimeUnavailable):
            await pool.begin_batch()


class TestTheLoopBoundLock(unittest.TestCase):
    def test_one_lock_serves_successive_loops(self) -> None:
        lock = _host.LoopBoundLock()

        async def _use() -> bool:
            async with lock:
                return lock.locked()

        self.assertTrue(asyncio.run(_use()))
        self.assertTrue(asyncio.run(_use()))
        self.assertFalse(lock.locked())


class TestTheFallbackWrite(unittest.TestCase):
    def test_it_publishes_whole_and_owner_only(self) -> None:
        import os
        import stat

        tmp = Path(tempfile.mkdtemp())
        target = tmp / "runs.json"
        _host._fallback_atomic_write(target, "[]", restrict_to_owner=True)
        self.assertEqual(target.read_text(encoding="utf-8"), "[]")
        self.assertEqual(sorted(p.name for p in tmp.iterdir()), ["runs.json"])
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        self.assertEqual(_host._fallback_read_bytes_with_retry(target), b"[]")
        self.assertEqual(_host.loads_user_json("\ufeff[1]"), [1])


if __name__ == "__main__":
    unittest.main()
