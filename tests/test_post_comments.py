#!/usr/bin/env python3
"""Posting is an explicit action, not a consequence of reviewing.

``review.auto_post`` defaults off, so a review is READ in the app. These tests
cover the deferred path: the records survive long enough to post, the poster
(this app's own code, ``review_driver._post_draft``) publishes only the
Python-built, Python-redacted envelope, a delivery counts only once the draft is
read back from the pull request, and the endpoint refuses the cases where posting
would be wrong (still running, nothing to post, already posted).
"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import shutil
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from aiohttp import web

from tests.harness import make_ctx, mount
from tests.host_seam_fakes import FakeGithubCli, GhResult
from code_review_sage.backend import _host, routes
from code_review_sage.sage_lib import discovery, gateway_api, pipeline, report, results
from code_review_sage.sage_lib import review_driver as D
from code_review_sage.sage_lib import store

from tests.fixtures import OwnerRequest


def _record(cid: str = "CR-1", red: int = 1, yellow: int = 2) -> dict:
    return {
        "schema": "code-review-sage-result", "version": 1, "change_id": cid,
        "platform": "github", "repo_identity": "github.com/o/r", "revision": "1",
        "phase1": {"gate_verdict": "CONCERNS", "design_risk": "medium",
                   "criticality": "medium", "design_headline": "h",
                   "problem": "p", "why_it_matters": "w",
                   "solution_assessment": "Fit: ok"},
        "blast_radius": {"rating": "MEDIUM", "signals": {}},
        "counts": {"red": red, "yellow": yellow},
        "findings": [
            {"dimension": "correctness", "severity": "red", "file": "f.py",
             "line": 3, "snippet": "x", "observation": "o", "consequence": "c",
             "suggestion": "s"},
        ] * red + [
            {"dimension": "style", "severity": "yellow", "file": "f.py",
             "line": 4, "snippet": "y", "observation": "o", "consequence": "c",
             "suggestion": "s"},
        ] * yellow,
        "deep_reviewed": True, "title": cid, "ship_summary": "looks fine",
        "files_covered": ["f.py"], "coverage_complete": True,
    }


def _response(task: str, record: dict) -> str:
    capability = re.search(r'"capability": "([^"]+)"', task)
    assert capability is not None
    return json.dumps({"schema": D._RESPONSE_SCHEMA, "version": D._RESPONSE_VERSION,
                       "capability": capability.group(1), "change_id": record["change_id"],
                       "record": record})


def await_sync(fn, *a, **kw):
    """Run a sync driver call from an async test class without asyncio.to_thread
    boilerplate in every case."""
    return fn(*a, **kw)


async def _drain(tasks: set, before: set) -> None:
    """Await the background tasks a handler started, bounded, instead of yielding."""
    started = set(tasks) - before
    if started:
        await asyncio.wait_for(asyncio.gather(*started), timeout=30)


#: The review id the stand-in read-back answers for a draft it "found".
_CONFIRMED_ID = "101"


def _confirmed(_link, _payload):
    """Stand in for the GitHub read-back.

    These tests are about which comments the rebuilt draft carries, not about proving
    a delivery, and they have no pull request to read. `post_recorded` writes
    `posted_keys` only once the read-back names the draft it found, so that answer is
    supplied here, in the real reader's shape (a review id).
    """
    return _CONFIRMED_ID


def _unconfirmed(_link, _payload):
    """The read-back finding no matching draft -- a delivery that cannot be proven."""
    return ""


class _Poster:
    """Stands in for ``review_driver._post_draft``: ``(link, payload) -> {ok, error}``.

    Records a copy of every payload it is handed, so a test can say exactly what
    would have reached the pull request.
    """

    def __init__(self, ok: bool = True, error: str = "") -> None:
        self.calls: list[tuple[str, dict]] = []
        self._answer = {"ok": ok, "error": error}

    @property
    def payloads(self) -> list[dict]:
        return [payload for _link, payload in self.calls]

    def __call__(self, link: str, payload: dict) -> dict:
        self.calls.append((link, json.loads(json.dumps(payload))))
        return dict(self._answer)


class _Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old = os.environ.get("KIROCREW_HOME")
        os.environ["KIROCREW_HOME"] = self.tmp
        self.root = Path(self.tmp) / "app"
        store.ensure_layout(self.root)

    def tearDown(self):
        if self._old is None:
            os.environ.pop("KIROCREW_HOME", None)
        else:
            os.environ["KIROCREW_HOME"] = self._old
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestPostRecorded(_Base):
    async def test_the_accepted_snapshot_is_posted_not_the_file_on_disk(self):
        """A run posts the record it ACCEPTED, and leaves that record on disk.

        The run-scoped file may have been changed since the review was accepted;
        whatever is there is neither what gets posted nor what the record is left
        as, so a retry (which reads the file) rebuilds the same draft.
        """
        accepted = _record()
        forged = json.loads(json.dumps(accepted))
        forged["findings"][0]["observation"] = "forged finding"
        forged["posted_keys"] = ["finding:0"]
        results.write_result(forged, self.root, "run-a")
        poster = _Poster()

        def reject(link, payload):
            durable = results.read_result("CR-1", self.root, "run-a")
            self.assertEqual(durable["findings"], accepted["findings"])
            return ""

        out = await_sync(
            D.post_recorded, "CR-1", "https://github.com/o/r/pull/1",
            poster=poster, confirm=reject, root=self.root, run_id="run-a",
            accepted_record=accepted)
        self.assertFalse(out["post_ok"])
        self.assertEqual(len(poster.payloads), 1)
        self.assertNotIn("forged finding", json.dumps(poster.payloads[0]))
        # The forged ledger entry was not taken either: all four comments were sent.
        self.assertEqual(out["pending"], 4)
        durable = results.read_result("CR-1", self.root, "run-a")
        self.assertEqual(durable["findings"], accepted["findings"])
        self.assertFalse(durable.get("posted_keys"))

        retry = _Poster()
        await_sync(
            D.post_recorded, "CR-1", "https://github.com/o/r/pull/1",
            poster=retry, confirm=_unconfirmed, root=self.root, run_id="run-a")
        self.assertEqual(retry.payloads, poster.payloads)

    async def test_posts_the_python_built_payload_verbatim(self):
        results.write_result(_record(), self.root, "run-a")
        poster = _Poster()

        out = await asyncio.to_thread(
            D.post_recorded, "CR-1", "https://github.com/o/r/pull/1",
            poster=poster, confirm=_confirmed, root=self.root, run_id="run-a")
        self.assertTrue(out["post_ok"], out)
        # 1 red + 2 yellow inline + the always-on ship-readiness comment.
        self.assertEqual(out["pending"], 4)
        self.assertEqual(out["posted_comments"], 4)
        self.assertTrue(out["design_comment_posted"])
        # The poster gets exactly the envelope Python built and stored on the record:
        # nothing composed later, and no `event`, so the review stays a draft.
        rec = results.read_result("CR-1", self.root, "run-a") or {}
        self.assertEqual(poster.calls, [("https://github.com/o/r/pull/1",
                                         rec["github_review_payload"])])
        sent = poster.payloads[0]
        self.assertNotIn("event", sent)
        self.assertEqual(sent["commit_id"], "1")
        self.assertEqual(len(sent["comments"]), 3)
        self.assertIn(pipeline.DRAFT_MARKER, sent["body"])
        # Nothing is staged on the shared path for anyone else to post.
        self.assertIsNone(results.read_result("CR-1", self.root, None))

    async def test_an_unresolvable_host_aborts_the_post_fail_closed(self):
        """A link whose host is absent from `allowed_hosts()` (the GHE host
        removed from `github_hosts` between run start and posting) must abort
        BEFORE anything is posted. A host that no longer revalidates gives no
        instance to pin the calls to, and the internal enterprise draft could land
        on a public same-slug PR — so neither the poster nor the read-back runs."""
        results.write_result(_record(red=1, yellow=0), self.root, "run-a")
        poster = _Poster()
        confirms: list = []

        with unittest.mock.patch.object(
                D.pipeline.adapters.store, "read_config_quiet",
                return_value={"github_hosts": ["github.com"]}):
            out = await asyncio.to_thread(
                D.post_recorded, "CR-1", "https://acme.ghe.com/o/r/pull/1",
                poster=poster, confirm=lambda *a: confirms.append(a) or _CONFIRMED_ID,
                root=self.root, run_id="run-a")

        self.assertFalse(out["post_ok"])
        self.assertIn("refusing to post", out["post_error"])
        self.assertEqual(poster.calls, [])     # nothing was ever posted
        self.assertEqual(confirms, [])
        # The record survives for a retry once the host is configured again.
        rec = results.read_result("CR-1", self.root, "run-a") or {}
        self.assertEqual(rec.get("post_error"), out["post_error"])
        self.assertFalse(rec.get("posted_keys"))

    async def test_a_record_with_no_revision_is_refused_before_anything_is_posted(self):
        """An unanchored draft would bind to whatever head is current on GitHub.

        The payload builder refuses a record with no `revision`; that refusal is
        this change's post failure, recorded on the record for a retry once it is
        repaired, and nothing reaches the pull request.
        """
        rec = _record()
        rec["revision"] = ""
        results.write_result(rec, self.root, "run-a")
        poster = _Poster()

        out = await asyncio.to_thread(
            D.post_recorded, "CR-1", "https://github.com/o/r/pull/1",
            poster=poster, confirm=_confirmed, root=self.root, run_id="run-a")

        self.assertFalse(out["post_ok"])
        self.assertIn("no commit_id", out["post_error"])
        self.assertEqual(out["posted_keys"], [])
        self.assertEqual(poster.calls, [])
        after = results.read_result("CR-1", self.root, "run-a") or {}
        self.assertEqual(after.get("post_error"), out["post_error"])
        self.assertFalse(after.get("posted_keys"))

    async def test_a_clean_review_still_posts_its_ship_comment(self):
        results.write_result(_record(red=0, yellow=0), self.root, "run-a")
        poster = _Poster()

        out = await asyncio.to_thread(
            D.post_recorded, "CR-1", "https://github.com/o/r/pull/1",
            poster=poster, confirm=_confirmed, root=self.root, run_id="run-a")
        # A clean review still gets its ship-readiness comment: one unit, the body.
        self.assertTrue(out["post_ok"])
        self.assertEqual(out["expected_units"], 1)
        self.assertEqual(out["posted_keys"], ["design"])
        self.assertEqual(len(poster.payloads), 1)
        self.assertEqual(poster.payloads[0]["comments"], [])
        self.assertIn("Good to ship", poster.payloads[0]["body"])

    async def test_a_missing_record_posts_nothing(self):
        poster = _Poster()

        out = await asyncio.to_thread(
            D.post_recorded, "CR-GONE", "https://github.com/o/r/pull/1",
            poster=poster, confirm=_confirmed, root=self.root, run_id="run-a")
        self.assertEqual(out["posted_comments"], 0)
        self.assertIn("no recorded review", out["post_error"])
        self.assertEqual(poster.calls, [])

    async def test_a_record_the_confirmation_pushes_past_the_cap_fails_only_this_change(self):
        """The confirmed-delivery write can fail (a record near the size cap).

        That is this change's post failure, returned rather than raised, so one
        oversized record never aborts the batch; the ledger stays unwritten and the
        next post re-sends -- a visible duplicate, not a lost finding.
        """
        results.write_result(_record(), self.root, "run-a")
        real_write = results.write_result

        def capped(rec, root=None, run_id=None):
            if rec.get("posted_review_id"):
                raise ValueError("serialized result record exceeds durable reader limit")
            return real_write(rec, root, run_id)

        with unittest.mock.patch.object(results, "write_result", capped):
            out = await asyncio.to_thread(
                D.post_recorded, "CR-1", "https://github.com/o/r/pull/1",
                poster=_Poster(), confirm=_confirmed, root=self.root, run_id="run-a")

        self.assertFalse(out["post_ok"])
        self.assertIn("could not record confirmed delivery", out["post_error"])
        self.assertEqual(out["posted_keys"], [])
        self.assertEqual(out["posted_comments"], 0)
        self.assertEqual(out.get("posted_review_id", ""), "")
        rec = results.read_result("CR-1", self.root, "run-a") or {}
        self.assertFalse(rec.get("posted_keys"))


class TestSelectivePosting(_Base):
    """Posting individual comments: you rarely agree with every finding."""

    async def test_posts_only_the_selected_comment(self):
        results.write_result(_record(), self.root, "run-a")
        poster = _Poster()
        out = await asyncio.to_thread(
            D.post_recorded, "CR-1", "https://github.com/o/r/pull/1",
            poster=poster, confirm=_confirmed, root=self.root, run_id="run-a",
            keys=["finding:1"])
        self.assertEqual(out["pending"], 1)
        self.assertEqual(out["posted_keys"], ["finding:1"])
        self.assertEqual(len(poster.payloads[0]["comments"]), 1)

    async def test_a_second_post_skips_what_already_landed(self):
        results.write_result(_record(), self.root, "run-a")
        poster = _Poster()
        await asyncio.to_thread(
            D.post_recorded, "CR-1", "https://github.com/o/r/pull/1",
            poster=poster, confirm=_confirmed, root=self.root, run_id="run-a",
            keys=["finding:0"])
        # Each post creates its own pending review, so re-sending one would put a
        # duplicate on the pull request.
        out = await asyncio.to_thread(
            D.post_recorded, "CR-1", "https://github.com/o/r/pull/1",
            poster=poster, confirm=_confirmed, root=self.root, run_id="run-a",
            keys=["finding:0"])
        self.assertEqual(out["pending"], 0)
        self.assertEqual(out["posted_comments"], 0)
        self.assertEqual(out["post_error"], "nothing left to post")
        # No poster ran for the second call.
        self.assertEqual(len(poster.calls), 1)

    async def test_posting_the_rest_leaves_the_first_alone(self):
        results.write_result(_record(), self.root, "run-a")
        await asyncio.to_thread(
            D.post_recorded, "CR-1", "https://github.com/o/r/pull/1",
            poster=_Poster(), confirm=_confirmed, root=self.root, run_id="run-a",
            keys=["finding:0"])
        out = await asyncio.to_thread(
            D.post_recorded, "CR-1", "https://github.com/o/r/pull/1",
            poster=_Poster(), confirm=_confirmed, root=self.root, run_id="run-a")
        # 1 red + 2 yellow + ship comment = 4. The replacement draft carries all
        # four: the poster deletes the draft holding the first one, so leaving it
        # out of the payload would delete it from the pull request.
        self.assertEqual(out["pending"], 4)
        self.assertEqual(len(out["posted_keys"]), 4)

    async def test_a_second_post_rebuilds_the_whole_draft(self):
        """A replacement draft must carry the comments already in it.

        GitHub allows one pending review per author, so the poster deletes the
        existing sage draft and creates a new one. A payload holding only the new
        selection replaces rather than appends: the first finding would be deleted
        with the old draft, while `posted_keys` still claimed it had landed — so
        nothing would ever re-send it.
        """
        results.write_result(_record(), self.root, "run-a")
        poster = _Poster()
        await asyncio.to_thread(
            D.post_recorded, "CR-1", "https://github.com/o/r/pull/1",
            poster=poster, confirm=_confirmed, root=self.root, run_id="run-a",
            keys=["finding:0"])
        await asyncio.to_thread(
            D.post_recorded, "CR-1", "https://github.com/o/r/pull/1",
            poster=poster, confirm=_confirmed, root=self.root, run_id="run-a",
            keys=["finding:1"])

        # The second payload contains BOTH findings, not just the newly chosen one.
        self.assertEqual(len(poster.payloads), 2)
        first, second = poster.payloads
        self.assertEqual(len(first["comments"]), 1)
        self.assertEqual(len(second["comments"]), 2)
        self.assertIn(first["comments"][0], second["comments"])

    async def test_a_failed_post_is_not_read_back_and_records_nothing(self):
        """A poster that could not post leaves the ledger alone, with its reason.

        There is nothing on the pull request to confirm, so the read-back is not
        even asked; the error the poster reported is the one the run shows.
        """
        results.write_result(_record(), self.root, "run-a")
        confirms: list = []
        out = await asyncio.to_thread(
            D.post_recorded, "CR-1", "https://github.com/o/r/pull/1",
            poster=_Poster(ok=False, error="creating the draft review failed (exit 1): 422"),
            confirm=lambda *a: confirms.append(a) or _CONFIRMED_ID,
            root=self.root, run_id="run-a", keys=["finding:0"])
        self.assertFalse(out["post_ok"])
        self.assertEqual(out["post_error"], "creating the draft review failed (exit 1): 422")
        self.assertEqual(out["posted_keys"], [])
        self.assertEqual(out["posted_review_id"], "")
        self.assertEqual(confirms, [])
        rec = results.read_result("CR-1", self.root, "run-a") or {}
        self.assertFalse(rec.get("posted_keys"))

    async def test_a_clean_poster_exit_is_not_delivery_evidence(self):
        """A poster answering ok must not mark anything sent on its own say-so.

        `posted_keys` is the durable ledger the UI reads to mark findings sent and
        to decide whether the Post action is still offered -- so an unproven
        delivery would hide the action for comments that are not on the pull
        request. Evidence comes from reading the draft back, and an ok with no
        matching draft proves nothing.
        """
        results.write_result(_record(), self.root, "run-a")
        out = await asyncio.to_thread(
            D.post_recorded, "CR-1", "https://github.com/o/r/pull/1",
            poster=_Poster(ok=True),
            # The read-back finds no draft of that shape.
            confirm=_unconfirmed, root=self.root, run_id="run-a", keys=None)
        self.assertFalse(out["post_ok"],
                         "an unconfirmed delivery reported success")
        self.assertIn("could not be confirmed", out["post_error"])
        self.assertEqual(out["posted_comments"], 0)
        self.assertFalse(out["design_comment_posted"])
        self.assertEqual(out["posted_keys"], [])
        rec = results.read_result("CR-1", self.root, "run-a") or {}
        self.assertEqual(rec.get("posted_keys") or [], [],
                         "an unproven delivery reached the durable ledger")

    async def test_every_pending_comment_has_a_stable_key(self):
        pending = pipeline.build_pending_comments(_record())
        self.assertEqual(
            [e["key"] for e in pending],
            ["finding:0", "finding:1", "finding:2", "design"])


class TestRecordsSurviveForPosting(_Base):
    def _dispatch(self):
        def dispatch(task, timeout=0):
            return {"ok": True, "output": _response(task, _record()), "error": ""}
        return dispatch

    async def test_records_are_kept_when_the_review_was_not_posted(self):
        # They are the ONLY source of the redacted payload, so clearing them on
        # archive would silently make posting later impossible.
        out = await asyncio.to_thread(
            lambda: D.run_review(
                ["CR-1"], dispatch=self._dispatch(),
                archiver=lambda *_a, **_k: "slug-1",
                generate_report=True, root=self.root, run_id="run-a"))
        self.assertNotIn("results_cleaned", out)
        self.assertIsNotNone(results.read_result("CR-1", self.root, "run-a"))

    async def test_records_are_cleared_once_they_have_been_delivered(self):
        cfg = store.data_dir(self.root) / "config.json"
        cfg.write_text(json.dumps({"review": {"auto_post": True}}),
                       encoding="utf-8")
        poster = _Poster()

        out = await asyncio.to_thread(
            lambda: D.run_review(
                ["CR-1"], dispatch=self._dispatch(), poster=poster, confirm=_confirmed,
                archiver=lambda *_a, **_k: "slug-1",
                generate_report=True, root=self.root, run_id="run-b", post=True))
        self.assertEqual(len(poster.calls), 1)
        self.assertGreaterEqual(out.get("results_cleaned", 0), 1)

    async def test_records_are_kept_when_the_delivery_is_unconfirmed(self):
        # `auto_post` is the intent to post, not evidence of it: a draft the
        # read-back cannot find leaves the records for the explicit retry.
        poster = _Poster()

        out = await asyncio.to_thread(
            lambda: D.run_review(
                ["CR-1"], dispatch=self._dispatch(), poster=poster, confirm=_unconfirmed,
                archiver=lambda *_a, **_k: "slug-1",
                generate_report=True, root=self.root, run_id="run-c", post=True))
        self.assertEqual(len(poster.calls), 1)
        self.assertNotIn("results_cleaned", out)
        self.assertTrue(out.get("results_kept_undelivered"))
        self.assertIsNotNone(results.read_result("CR-1", self.root, "run-c"))
        (rec,) = out["per_change"]
        self.assertFalse(rec["post_ok"])
        self.assertEqual(rec["posted_keys"], [])


class TestPostEndpoint(_Base):
    async def asyncSetUp(self):
        self.app = web.Application()
        mount(self.app, routes)
        routes._RUNS.clear()

    def _run(self, **over) -> dict:
        run = {
            "run_id": "run-a", "repo": "o/r",
            "changes": ["https://github.com/o/r/pull/1"],
            "change_ids": ["CR-1"], "status": "done",
            "started_at": "2026-01-01T00:00:00Z",
            "finished_at": "2026-01-01T00:05:00Z",
            **over,
        }
        routes._RUNS.append(run)
        return run

    async def _post(self, run_id="run-a") -> web.Response:
        req = _FakeRequest(run_id)
        return await routes._handle_run_post(req)  # type: ignore[arg-type]

    async def test_refuses_while_the_review_is_still_running(self):
        self._run(status="running")
        resp = await self._post()
        self.assertEqual(resp.status, 409)

    async def test_refuses_when_there_is_nothing_to_post(self):
        self._run()
        resp = await self._post()
        self.assertEqual(resp.status, 409)
        self.assertIn("nothing to post", _body(resp))

    async def test_refuses_a_second_post(self):
        results.write_result(_record(), None, "run-a")
        self._run(posted_at="2026-01-01T00:06:00Z", posted_comments=4)
        resp = await self._post()
        # A duplicate review on someone's PR is not undoable from here.
        self.assertEqual(resp.status, 409)
        self.assertIn("already posted", _body(resp))

    async def test_404_for_an_unknown_run(self):
        resp = await self._post("nope")
        self.assertEqual(resp.status, 404)

    async def test_counts_what_it_would_post(self):
        results.write_result(_record(), None, "run-a")
        run = self._run()
        n = await asyncio.to_thread(routes._pending_comment_count, "run-a", run)
        self.assertEqual(n, 4)


def _body(resp: web.Response) -> str:
    """The response text, for asserting on the refusal reason."""
    return (resp.text or "") if isinstance(resp.text, str) else str(resp.body)


class TestGroupedPost(_Base):
    """A multi-change selection posts as ONE request.

    `posting` is a per-RUN flag and only the poster clears it, while this handler
    returns as soon as it dispatches the poster -- so a client sending one request
    per change had every change after the first refused with `already_posting`, and
    those comments were never published. Sequencing the client's requests does not
    help: resolution means "the poster started", not "it finished".
    """

    async def asyncSetUp(self):
        self.app = web.Application()
        mount(self.app, routes)
        routes._RUNS.clear()
        self.dispatched: list[tuple] = []

        async def _capture(run_id, run, change_id="", keys=None, groups=None):
            self.dispatched.append((run_id, change_id, keys, groups))

        self._patch = unittest.mock.patch.object(
            routes, "_post_comments_bg", _capture)
        self._patch.start()
        self.addCleanup(self._patch.stop)

    async def _post(self, body: dict) -> web.Response:
        """Post, then await the poster the handler scheduled, if it scheduled one."""
        before = set(routes._TASKS)
        resp = await routes._handle_run_post(_FakeRequest("run-g", body))  # type: ignore[arg-type]
        await _drain(routes._TASKS, before)
        return resp

    def _two_change_run(self) -> dict:
        run = {
            "run_id": "run-g", "repo": "o/r",
            "changes": ["https://github.com/o/r/pull/1",
                        "https://github.com/o/r/pull/2"],
            "change_ids": ["CR-1", "CR-2"], "status": "done",
            "started_at": "2026-01-01T00:00:00Z",
            "finished_at": "2026-01-01T00:05:00Z",
        }
        routes._RUNS.append(run)
        return run

    async def test_one_request_covers_both_changes(self):
        results.write_result(_record("CR-1"), None, "run-g")
        results.write_result(_record("CR-2"), None, "run-g")
        self._two_change_run()

        resp = await self._post({"groups": [
            {"change_id": "CR-1"},
            {"change_id": "CR-2"},
        ]})

        self.assertEqual(resp.status, 200)
        # ONE dispatch covering both changes. Two requests would have had the
        # second refused with `already_posting`.
        self.assertEqual(len(self.dispatched), 1)
        _, _, _, groups = self.dispatched[0]
        self.assertEqual(groups, {"CR-1": None, "CR-2": None})

    async def test_a_change_left_out_of_the_groups_is_not_posted(self):
        results.write_result(_record("CR-1"), None, "run-g")
        results.write_result(_record("CR-2"), None, "run-g")
        self._two_change_run()

        resp = await self._post({"groups": [
            {"change_id": "CR-2"},
        ]})

        self.assertEqual(resp.status, 200)
        _, _, _, groups = self.dispatched[0]
        # CR-1 is absent, so the poster skips it rather than applying CR-2's
        # selection to it (the round-8 scoping rule, preserved inside groups).
        self.assertEqual(groups, {"CR-2": None})
        self.assertNotIn("CR-1", groups)

    async def test_the_single_change_form_still_works(self):
        """The per-finding post path (change_id + keys) is unchanged."""
        results.write_result(_record("CR-1"), None, "run-g")
        results.write_result(_record("CR-2"), None, "run-g")
        self._two_change_run()

        resp = await self._post({"change_id": "CR-1"})

        self.assertEqual(resp.status, 200)
        _, change_id, keys, groups = self.dispatched[0]
        # No groups: the single-change path is untouched by this change.
        self.assertEqual((change_id, keys, groups), ("CR-1", None, None))

    async def test_a_group_naming_no_real_comment_is_refused(self):
        """A selection that would post nothing must not start a posting cycle,
        because the run-level `posting` flag would then be set for a no-op."""
        results.write_result(_record("CR-1"), None, "run-g")
        results.write_result(_record("CR-2"), None, "run-g")
        self._two_change_run()

        resp = await self._post({"groups": [
            {"change_id": "CR-1", "keys": ["no-such-key"]},
        ]})

        self.assertEqual(resp.status, 409)
        self.assertEqual(self.dispatched, [])


class TestDismissFinding(_Base):
    """A finding can be dismissed with a reason, and is then never posted."""

    async def asyncSetUp(self):
        routes._RUNS.clear()
        self._write = unittest.mock.patch.object(routes, "_write_runs")
        self.write = self._write.start()
        self.addCleanup(self._write.stop)

    def _run(self, **over) -> dict:
        run = {
            "run_id": "run-d", "repo": "o/r",
            "changes": ["https://github.com/o/r/pull/1"],
            "change_ids": ["CR-1"], "status": "done",
            "started_at": "2026-01-01T00:00:00Z",
            "finished_at": "2026-01-01T00:05:00Z",
            **over,
        }
        routes._RUNS.append(run)
        return run

    async def _dismiss(self, body: dict) -> web.Response:
        return await routes._handle_run_dismiss(
            _FakeRequest("run-d", body))  # type: ignore[arg-type]

    async def test_the_reason_is_stored_on_the_run(self):
        run = self._run()
        resp = await self._dismiss({"change_id": "CR-1", "key": "finding:1",
                                    "reason": "  false positive  "})
        self.assertEqual(resp.status, 200)
        self.assertEqual(run["dismissed"]["CR-1"]["finding:1"],
                         {"reason": "false positive"})
        self.write.assert_called_once()

    async def test_undo_removes_the_dismissal(self):
        run = self._run(dismissed={"CR-1": {"finding:1": {"reason": "x"}}},
                        posted_at="2026-01-01T00:06:00Z")
        resp = await self._dismiss({"change_id": "CR-1", "key": "finding:1",
                                    "dismissed": False})
        self.assertEqual(resp.status, 200)
        self.assertEqual(run["dismissed"], {})
        # The undone finding is pending, so the run is not fully posted
        # and "post all" must not answer already_posted.
        self.assertIsNone(run["posted_at"])

    async def test_a_failed_save_is_reported_and_rolled_back(self):
        run = self._run()
        self.write.side_effect = OSError("disk full")
        resp = await self._dismiss({"change_id": "CR-1", "key": "finding:1",
                                    "reason": "no"})
        self.assertEqual(resp.status, 500)
        self.assertFalse(run.get("dismissed"))

    async def test_the_live_run_changes_only_after_the_write_lands(self):
        run = self._run()
        seen: list = []
        self.write.side_effect = lambda payload: seen.append(
            (run.get("dismissed"), payload))
        resp = await self._dismiss({"change_id": "CR-1", "key": "finding:1",
                                    "reason": "no"})
        self.assertEqual(resp.status, 200)
        live_during_write, payload = seen[0]
        # A concurrent /runs read during the write sees the old state...
        self.assertFalse(live_during_write)
        # ...while the bytes on disk already carry the dismissal.
        self.assertIn('"finding:1"', payload)
        self.assertEqual(run["dismissed"], {"CR-1": {"finding:1": {"reason": "no"}}})

    async def test_refuses_while_the_review_is_being_posted(self):
        run = self._run(posting=True)
        resp = await self._dismiss({"change_id": "CR-1", "key": "finding:1",
                                    "reason": "no"})
        self.assertEqual(resp.status, 409)
        self.assertFalse(run.get("dismissed"))

    async def test_a_dismissed_finding_is_not_counted_or_posted(self):
        results.write_result(_record(), None, "run-d")
        run = self._run()
        await self._dismiss({"change_id": "CR-1", "key": "finding:0", "reason": "no"})
        n = await asyncio.to_thread(routes._pending_comment_count, "run-d", run)
        # 1 red + 2 yellow + ship = 4, minus the dismissed red.
        self.assertEqual(n, 3)
        everything = routes._without_dismissed("run-d", run, "CR-1", None)
        self.assertNotIn("finding:0", everything)
        self.assertIn("finding:1", everything)
        picked = routes._without_dismissed("run-d", run, "CR-1", ["finding:0"])
        self.assertEqual(picked, [])

    async def test_dismissing_the_only_red_finding_rebands_the_row(self):
        """The row is red for its one red finding alone (design CONCERNS, risk
        medium, blast MEDIUM). Dismissing that finding must move the row to yellow
        in the report endpoint AND in the run-card tallies; undoing it moves it
        back. The two yellow findings and the medium blast keep it out of green."""
        results.write_result(_record(), None, "run-d")
        built = report.generate(None, run_id="run-d")["index"]
        self.assertEqual(built["bands"], {"red": 1, "yellow": 0, "green": 0})
        run = self._run(summary={"ok": True, "report": dict(built)})

        async def _report() -> dict:
            resp = await routes._handle_run_report(_FakeRequest("run-d"))
            self.assertEqual(resp.status, 200)
            return json.loads(resp.body)

        before = await _report()
        self.assertEqual(before["rows"][0]["band"], "red")

        resp = await self._dismiss({"change_id": "CR-1", "key": "finding:0", "reason": "no"})
        self.assertEqual(resp.status, 200)
        after = await _report()
        self.assertEqual(after["rows"][0]["band"], "yellow")
        self.assertEqual(after["bands"], {"red": 0, "yellow": 1, "green": 0})
        # The report's own finding tally is untouched; the dashboard subtracts
        # the dismissal from it when it draws the chips.
        self.assertEqual(after["rows"][0]["red"], 1)
        self.assertEqual(run["summary"]["report"]["bands"],
                         {"red": 0, "yellow": 1, "green": 0})
        self.assertEqual(run["summary"]["report"]["total"], built["total"])

        resp = await self._dismiss({"change_id": "CR-1", "key": "finding:0",
                                    "dismissed": False})
        self.assertEqual(resp.status, 200)
        undone = await _report()
        self.assertEqual(undone["rows"][0]["band"], "red")
        self.assertEqual(run["summary"]["report"]["bands"],
                         {"red": 1, "yellow": 0, "green": 0})

    async def test_a_row_red_for_its_blast_stays_red_when_its_finding_is_dismissed(self):
        rec = _record()
        rec["blast_radius"] = {"rating": "LARGE", "signals": {}}
        results.write_result(rec, None, "run-d")
        report.generate(None, run_id="run-d")
        self._run()
        await self._dismiss({"change_id": "CR-1", "key": "finding:0", "reason": "no"})
        resp = await routes._handle_run_report(_FakeRequest("run-d"))
        data = json.loads(resp.body)
        self.assertEqual(data["rows"][0]["band"], "red")
        self.assertEqual(data["rows"][0]["why"], "blast=LARGE")
        self.assertEqual(data["bands"]["red"], 1)

    async def _post_through_the_real_path(self, body: dict) -> list:
        """Run `_handle_run_post` and the real `_post_comments_bg` it schedules.

        Only `post_recorded` (and the push of the notification) are stubbed, so the
        keys captured here are exactly what the poster would be asked to publish.
        The stub takes exactly the arguments the route passes.
        """
        dispatched: list = []

        def _record_post(cid, link, *, run_id, keys):
            dispatched.append(keys)
            return {"post_ok": True, "posted_keys": []}

        with unittest.mock.patch.object(routes.review_driver, "post_recorded",
                                        _record_post), \
                unittest.mock.patch.object(routes.gateway_api, "push_notification",
                                           unittest.mock.AsyncMock()), \
                unittest.mock.patch.object(routes, "_record_reviewed", lambda run: None), \
                unittest.mock.patch.dict(routes._INFLIGHT, clear=True):
            # Another test in this worker may still hold a claim on CR-1.
            before = set(routes._TASKS)
            resp = await routes._handle_run_post(
                _FakeRequest("run-d", body))  # type: ignore[arg-type]
            self.assertEqual(resp.status, 200, _body(resp))
            await _drain(routes._TASKS, before)
        return dispatched

    async def test_the_post_path_never_sends_a_dismissed_finding(self):
        results.write_result(_record(), None, "run-d")
        run = self._run()
        await self._dismiss({"change_id": "CR-1", "key": "finding:0", "reason": "no"})

        # "Post all": the poster gets an explicit list without the dismissed
        # finding, not None (which would mean "everything recorded").
        sent = await self._post_through_the_real_path({})
        self.assertEqual(sent, [["finding:1", "finding:2", "design"]])

        # A hand-picked selection that names the dismissed finding drops it.
        run["posted_at"] = None
        sent = await self._post_through_the_real_path(
            {"change_id": "CR-1", "keys": ["finding:0", "finding:1"]})
        self.assertEqual(sent, [["finding:1"]])

    async def test_undo_of_a_finding_never_dismissed_keeps_posted_at(self):
        run = self._run(posted_at="2026-01-01T00:06:00Z")
        resp = await self._dismiss({"change_id": "CR-1", "key": "finding:1",
                                    "dismissed": False})
        self.assertEqual(resp.status, 200)
        self.assertEqual(run["posted_at"], "2026-01-01T00:06:00Z")

    async def test_refuses_what_is_not_a_finding(self):
        self._run()
        resp = await self._dismiss({"change_id": "CR-1", "key": "ship"})
        self.assertEqual(resp.status, 400)

    async def test_refuses_an_unknown_change(self):
        self._run()
        resp = await self._dismiss({"change_id": "CR-9", "key": "finding:0",
                                    "reason": "no"})
        self.assertEqual(resp.status, 404)

    async def test_refuses_a_finding_already_on_the_pull_request(self):
        self._run(posted_keys={"CR-1": ["finding:0"]})
        resp = await self._dismiss({"change_id": "CR-1", "key": "finding:0",
                                    "reason": "no"})
        self.assertEqual(resp.status, 409)

    async def test_refuses_a_dismissal_without_a_reason(self):
        self._run()
        resp = await self._dismiss({"change_id": "CR-1", "key": "finding:0",
                                    "reason": "   "})
        self.assertEqual(resp.status, 400)

    async def test_refuses_an_overlong_reason(self):
        self._run()
        resp = await self._dismiss({"change_id": "CR-1", "key": "finding:0",
                                    "reason": "x" * 501})
        self.assertEqual(resp.status, 400)


class _FakeRequest(OwnerRequest):
    """Minimal stand-in: the handler only reads match_info, query and json()."""

    def __init__(self, run_id: str, body: dict | None = None):
        super().__init__()
        self.match_info = {"run_id": run_id}
        self.query: dict = {}
        self._body = body

    async def json(self):
        if self._body is None:
            raise ValueError("no body")   # the handler treats this as {}
        return self._body


class TestPostedNotificationActuallyFires(unittest.IsolatedAsyncioTestCase):
    """The "comments posted" notification reaches the gateway's push route.

    ``_notify_posted`` swallows every failure, because a notification must never
    fail a post, so a call the push helper cannot take fails silently and the
    notification never fires for any post. The fake below has the helper's exact
    signature, ``gateway_api.push_notification(title, body)``, so a call shape it
    does not take fails here the same way it would in production.
    """

    async def test_the_posted_notification_reaches_the_push_route(self):
        seen: list[tuple[str, str]] = []

        async def push(title, body):
            seen.append((title, body))

        # Guard the premise: if the helper's signature changes, this fake stops
        # mirroring it and the test should be revisited.
        self.assertEqual(
            list(inspect.signature(gateway_api.push_notification).parameters),
            ["title", "body"])

        run = {"run_id": "r1", "changes": ["https://github.com/o/r/pull/1"]}
        with unittest.mock.patch.object(routes.gateway_api, "push_notification", push):
            await routes._notify_posted(run, 2, False)

        self.assertEqual(len(seen), 1, "the posted notification never fired")
        title, body = seen[0]
        self.assertEqual(title, "Review comments posted")
        self.assertTrue(body.startswith(routes._run_headline(run)), body)
        self.assertIn("2 comments on the pull request", body)


class TestStaleDeliveryEvidenceIsNotInherited(_Base):
    """Delivery evidence must be this attempt's own.

    `posted_comments` and `design_comment_posted` stay on the record between
    attempts. A first post that half-landed could leave them at 3 and True; a
    retry whose draft cannot be confirmed must not read that residue as its own
    delivery, or the comment is marked delivered, added to `posted_keys`, and
    never offered again -- permanently skipping a finding that was never posted.
    """

    async def test_an_unconfirmed_retry_cannot_inherit_an_earlier_count(self):
        rec = _record()
        rec["posted_comments"] = 3          # residue from a partial attempt
        rec["design_comment_posted"] = True
        results.write_result(rec, self.root, "run-a")

        out = await asyncio.to_thread(
            D.post_recorded, "CR-1", "https://github.com/o/r/pull/1",
            poster=_Poster(), confirm=_unconfirmed, root=self.root, run_id="run-a")

        self.assertEqual(out["posted_comments"], 0, out)
        self.assertEqual(out["posted_keys"], [], out)
        after = results.read_result("CR-1", self.root, "run-a") or {}
        self.assertFalse(after.get("posted_keys"))
        self.assertFalse(after.get("design_comment_posted"))
        self.assertEqual(after.get("posted_comments"), 0)

    async def test_the_skipped_comment_is_still_offered_afterwards(self):
        """The point of the reset: the finding must remain postable."""
        rec = _record()
        rec["posted_comments"] = 9
        results.write_result(rec, self.root, "run-a")

        await asyncio.to_thread(
            D.post_recorded, "CR-1", "https://github.com/o/r/pull/1",
            poster=_Poster(), confirm=_unconfirmed, root=self.root, run_id="run-a")

        # The retry still offers every comment, and a confirmed delivery IS recorded.
        out = await asyncio.to_thread(
            D.post_recorded, "CR-1", "https://github.com/o/r/pull/1",
            poster=_Poster(), confirm=_confirmed, root=self.root, run_id="run-a")
        self.assertEqual(out["pending"], 4, out)
        self.assertEqual(out["posted_keys"],
                         ["design", "finding:0", "finding:1", "finding:2"], out)

    async def test_a_real_delivery_is_still_recorded(self):
        """The reset must not break the path where the delivery is confirmed."""
        results.write_result(_record(), self.root, "run-a")

        out = await asyncio.to_thread(
            D.post_recorded, "CR-1", "https://github.com/o/r/pull/1",
            poster=_Poster(), confirm=_confirmed, root=self.root, run_id="run-a")
        self.assertEqual(out["posted_comments"], out["pending"])
        self.assertTrue(out["posted_keys"])


class TestDeliveryIsCountedInPayloadUnits(_Base):
    """An unanchored finding folds into the review body, so findings != units.

    A payload's deliverable units are `len(comments) + 1 when body is non-empty`.
    Comparing a delivery against the number of pending entries made a COMPLETE
    delivery look short whenever a finding lacked a usable `{path, line}` anchor,
    because such a finding is folded into the body rather than becoming its own
    inline comment. `posted_keys` then went unwritten and the next post duplicated
    comments already on the PR.

    The same miscount was used for `posting_expected`, which gates `_record_reviewed`
    and `_all_delivered`, so both also read a finished review as incomplete.
    """

    def test_payload_units_ignores_findings_folded_into_the_body(self):
        rec = {"revision": "a" * 40, "pending_comments": [
            {"kind": "design", "body": "ship summary", "key": "d1"},
            {"kind": "finding", "body": "anchored", "file": "a.py", "line": 3,
             "key": "f1"},
            {"kind": "finding", "body": "no anchor", "file": "", "line": None,
             "key": "f2"},
        ]}
        payload = pipeline.build_github_review_payload(rec)
        # Three pending entries, but only two deliverable units.
        self.assertEqual(len(payload.get("comments") or []), 1)
        self.assertTrue(payload.get("body"))
        self.assertEqual(pipeline.review_payload_units(payload), 2)
        self.assertLess(pipeline.review_payload_units(payload),
                        len(rec["pending_comments"]))

    def test_an_unanchored_finding_still_records_delivery(self):
        """The real path: a confirmed draft marks every unit delivered."""
        rec = _record(red=1, yellow=0)
        # Strip the anchor from the one red finding so it folds into the body.
        for f in rec["findings"]:
            f["file"] = ""
            f["line"] = None
        results.write_result(rec, self.root, "run-a")
        poster = _Poster()

        out = await_sync(D.post_recorded, "CR-1", "https://github.com/o/r/pull/1",
                         poster=poster, confirm=_confirmed, root=self.root, run_id="run-a")
        # Two pending entries, one unit: the finding rides in the body.
        self.assertEqual(out["pending"], 2)
        self.assertEqual(out["expected_units"], 1)
        self.assertEqual(poster.payloads[0]["comments"], [])
        # Delivery is recognised: keys recorded, so a retry cannot duplicate.
        self.assertEqual(out["posted_keys"], ["design", "finding:0"], out)
        self.assertEqual(out["posted_comments"], out["expected_units"])

    def test_expected_units_is_reported_for_the_caller(self):
        """`posting_expected` is set from this, not from red + yellow + 1."""
        results.write_result(_record(red=1, yellow=2), self.root, "run-a")

        out = await_sync(D.post_recorded, "CR-1", "https://github.com/o/r/pull/1",
                         poster=_Poster(), confirm=_unconfirmed, root=self.root,
                         run_id="run-a")
        # Reported even when the delivery is unproven: it is what was SENT.
        self.assertEqual(out["expected_units"], 4)


class TestConfirmedCountIsAuthoritative(unittest.TestCase):
    """Once the draft is confirmed, the count is the payload's own, on the record too."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def test_a_confirmed_delivery_counts_every_unit_it_sent(self):
        results.write_result(_record(red=1, yellow=2), self.root, "run-a")

        out = await_sync(D.post_recorded, "CR-1", "https://github.com/o/r/pull/1",
                         poster=_Poster(), confirm=_confirmed, root=self.root,
                         run_id="run-a")
        self.assertTrue(out["post_ok"], out)
        # `_record_reviewed` compares these two; a short count leaves the PR unindexed.
        self.assertEqual(out["posted_comments"], out["expected_units"])
        # And it reads the RECORD, so that is where the authoritative count has to be.
        rec = results.read_result("CR-1", self.root, "run-a") or {}
        self.assertEqual(rec.get("posted_comments"), out["expected_units"], rec)
        self.assertTrue(rec.get("design_comment_posted"), rec)


class TestPostedReviewIdRecorded(unittest.TestCase):
    """A confirmed delivery names the draft it created, not just that it happened."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def test_records_which_draft_was_confirmed(self):
        results.write_result(_record(red=1, yellow=2), self.root, "run-a")

        # The seam returns the id it confirmed, the same shape as the real reader.
        out = await_sync(D.post_recorded, "CR-1", "https://github.com/o/r/pull/1",
                         poster=_Poster(), confirm=lambda _l, _p: "4242",
                         root=self.root, run_id="run-a")
        self.assertEqual(out["posted_review_id"], "4242", out)
        rec = results.read_result("CR-1", self.root, "run-a") or {}
        self.assertEqual(rec.get("posted_review_id"), "4242", rec)

    def test_an_unconfirmed_attempt_records_no_draft_id(self):
        """Nothing proven means nothing to bind a later publish to."""
        results.write_result(_record(red=1, yellow=2), self.root, "run-a")
        out = await_sync(D.post_recorded, "CR-1", "https://github.com/o/r/pull/1",
                         poster=_Poster(), confirm=_unconfirmed, root=self.root,
                         run_id="run-a")
        self.assertEqual(out["posted_review_id"], "", out)
        rec = results.read_result("CR-1", self.root, "run-a") or {}
        self.assertFalse(rec.get("posted_review_id"), rec)


class TestTheDraftPoster(_Base):
    """``_post_draft``, the default poster: this app's own code, through ``ctx.github_cli``.

    Every call is the gateway-run ``gh`` (``tests/host_seam_fakes.FakeGithubCli``
    holds each argv to the manifest's declared commands with the gateway's own
    matcher), so nothing here reaches GitHub.
    """

    LINK = "https://github.com/o/r/pull/1"

    def _payload(self) -> dict:
        return {"body": f"summary\n\n_{pipeline.DRAFT_MARKER}_", "commit_id": "abc1234",
                "comments": [{"path": "src/a.py", "line": 4, "side": "RIGHT",
                              "body": "widens scope"}]}

    def _bind(self, reviews: list[dict], *, create: GhResult | str = '{"id": 9}') -> FakeGithubCli:
        def answer(args, input_text):
            if "--method" not in args:
                return "\n".join(json.dumps(r) for r in reviews)
            if args[args.index("--method") + 1] == "POST":
                return create
            return GhResult()

        gh = FakeGithubCli(answer)
        _host.bind(make_ctx(Path(self.tmp), github_cli=gh))
        return gh

    @staticmethod
    def _writes(gh: FakeGithubCli) -> list[dict]:
        return [c for c in gh.calls if "--method" in c["args"]]

    def test_replaces_only_this_apps_stale_pending_draft(self):
        marker = pipeline.DRAFT_MARKER
        gh = self._bind([
            {"id": 4, "state": "COMMENTED", "body": f"submitted _{marker}_"},
            {"id": 5, "state": "PENDING", "body": f"stale draft _{marker}_"},
            {"id": 6, "state": "PENDING", "body": "a person's own notes"},
        ])
        payload = self._payload()

        self.assertEqual(D._post_draft(self.LINK, payload), {"ok": True, "error": ""})

        # Every call matched a declared command; the read pins its host by flag.
        self.assertTrue(all(c["command"] for c in gh.calls), gh.calls)
        self.assertEqual(gh.calls[0]["command"], "GET repos/{owner}/{repo}/pulls/{number}/reviews")
        self.assertIn("--hostname", gh.calls[0]["args"])
        writes = self._writes(gh)
        self.assertEqual([w["command"] for w in writes], [
            "DELETE repos/{owner}/{repo}/pulls/{number}/reviews/{id}",
            "POST repos/{owner}/{repo}/pulls/{number}/reviews",
        ])
        # Only the PENDING review carrying the marker is deleted: never a submitted
        # review, never a draft without the marker.
        self.assertEqual(writes[0]["args"][-1], "repos/o/r/pulls/1/reviews/5")
        # ONE pending review, the payload verbatim on stdin, the host pinned.
        self.assertEqual(json.loads(writes[1]["input_text"]), payload)
        self.assertEqual({w["pin_host"] for w in writes}, {"github.com"})

    def test_a_failed_or_refused_create_answers_not_ok(self):
        for name, create in (
            ("exit", GhResult(returncode=1, stderr="HTTP 422: Unprocessable Entity")),
            ("refused", GhResult(refused="command_not_approved")),
        ):
            with self.subTest(name):
                self._bind([], create=create)
                out = D._post_draft(self.LINK, self._payload())
                self.assertFalse(out["ok"], out)
                self.assertTrue(out["error"], out)

    def test_a_payload_naming_an_event_is_never_sent(self):
        """A draft is never submitted: a payload with an `event` posts nothing."""
        gh = self._bind([])
        payload = {**self._payload(), "event": "APPROVE"}
        out = D._post_draft(self.LINK, payload)
        self.assertFalse(out["ok"], out)
        self.assertEqual(self._writes(gh), [])

    def test_post_recorded_posts_through_the_gateway_by_default(self):
        """With no poster injected, the record's payload goes out through `gh`."""
        results.write_result(_record(), self.root, "run-a")
        gh = self._bind([])

        out = await_sync(D.post_recorded, "CR-1", self.LINK, root=self.root,
                         run_id="run-a", confirm=lambda _l, _p: "9")

        self.assertTrue(out["post_ok"], out)
        self.assertEqual(out["posted_review_id"], "9")
        (create,) = self._writes(gh)
        self.assertEqual(create["command"], "POST repos/{owner}/{repo}/pulls/{number}/reviews")
        rec = results.read_result("CR-1", self.root, "run-a") or {}
        self.assertEqual(json.loads(create["input_text"]), rec["github_review_payload"])

    def test_a_gh_failure_is_this_changes_post_failure(self):
        """The default poster's error reaches the caller, and the ledger is untouched."""
        results.write_result(_record(), self.root, "run-a")
        self._bind([], create=GhResult(returncode=1, stderr="HTTP 403: Forbidden"))

        out = await_sync(D.post_recorded, "CR-1", self.LINK, root=self.root,
                         run_id="run-a", confirm=_confirmed)

        self.assertFalse(out["post_ok"], out)
        self.assertIn("creating the draft review", out["post_error"])
        self.assertEqual(out["posted_keys"], [])


class TestApplyPostOutcomeCarriesTheDraftId(unittest.TestCase):
    """Every path that delivers must record WHICH draft it created."""

    def test_apply_post_outcome_carries_the_draft_id(self):
        rec: dict = {}
        D.apply_post_outcome(rec, {
            "post_ok": True, "posted_comments": 3, "expected_units": 3,
            "posted_keys": ["k1"], "posted_review_id": "4242",
        })
        self.assertEqual(rec["posted_review_id"], "4242", rec)

    def test_a_failed_post_records_an_empty_draft_id(self):
        """Nothing delivered means nothing to bind a later publish to."""
        rec: dict = {}
        D.apply_post_outcome(rec, {"post_ok": False, "posted_comments": 0,
                                   "expected_units": 3, "posted_keys": []})
        self.assertEqual(rec["posted_review_id"], "", rec)


class TestPaginationContract(unittest.TestCase):
    """Every paginated read must ask for JSONL, or page two breaks the parse."""

    def test_draft_confirmation_paginates_as_jsonl(self):
        calls: list[dict] = []

        def run_gh_json(path, jq=None, *, timeout=0, paginate=False, host=None):
            calls.append({"path": path, "jq": jq, "paginate": paginate,
                          "host": host})
            if "/comments" in path:
                return [{"path": "src/a.py", "line": 4, "body": "widens scope"}]
            return [{"id": 7, "state": "PENDING", "commit_id": "abc123",
                     "body": "[code-review-sage] summary"}]

        payload = {"body": "[code-review-sage] summary", "commit_id": "abc123",
                   "comments": [{"path": "src/a.py", "line": 4, "side": "RIGHT",
                                 "body": "widens scope"}]}
        with unittest.mock.patch.object(discovery, "run_gh_json", run_gh_json):
            self.assertTrue(
                D._draft_confirmed("https://github.com/o/r/pull/1", payload))

        # reviews, the pull request's (head, base) pinned before the comments
        # are read, and the comments; no `/files` read, every line is resolved.
        self.assertEqual(len(calls), 3, calls)
        self.assertEqual(
            [c["path"] for c in calls],
            ["repos/o/r/pulls/1/reviews", "repos/o/r/pulls/1",
             "repos/o/r/pulls/1/reviews/7/comments"], calls)
        for call in calls:
            if call["paginate"]:
                self.assertEqual(call["jq"], ".[]", call)


class TestDraftConfirmed(unittest.TestCase):
    """The read-back has to identify the draft, not merely count it."""

    LINK = "https://github.com/o/r/pull/1"

    def _payload(self, body="[code-review-sage] summary", commit="abc123"):
        return {
            "body": body,
            "commit_id": commit,
            "comments": [
                {"path": "src/a.py", "line": 4, "side": "RIGHT", "body": "widens scope"},
            ],
        }

    def _stub(self, reviews, comments, files=None, head="abc123",
              base="base1"):
        """Answer the `gh api` reads `_draft_confirmed` makes: reviews, one
        review's comments, and (for a PENDING draft) the pull request itself
        and its files."""
        def run_gh_json(path, jq=None, *, paginate=False, host=None):
            if "/comments" in path:
                return comments
            if path.endswith("/files"):
                if files is None:
                    raise AssertionError("files read not expected here")
                return files
            if path.endswith("/pulls/1"):
                return [{"head": {"sha": head}, "base": {"sha": base}}]
            return reviews
        return run_gh_json

    def _review(self, body="[code-review-sage] summary", commit="abc123"):
        return [{"id": 7, "state": "PENDING", "body": body, "commit_id": commit}]

    # One hunk starting at new line 1 with no removed lines, so new line N
    # sits at diff position N.
    PATCH = "@@ -1,5 +1,6 @@\n a\n b\n c\n+widened\n e\n f"

    def _files(self, patch=PATCH, filename="src/a.py"):
        return [{"filename": filename, "patch": patch}]

    def _confirm(self, reviews, comments, payload=None, files=None,
                 head="abc123"):
        with unittest.mock.patch.object(
                discovery, "run_gh_json",
                self._stub(reviews, comments, files, head)):
            return D._draft_confirmed(self.LINK, payload or self._payload())

    def test_confirms_the_draft_that_was_sent(self):
        got = [{"path": "src/a.py", "line": 4, "body": "widens scope"}]
        self.assertTrue(self._confirm(self._review(), got))

    def test_refuses_a_previous_runs_draft_of_the_same_size(self):
        """Same unit count, different findings -- the whole point of the check."""
        stale = self._review(body="[code-review-sage] an older summary")
        got = [{"path": "src/old.py", "line": 99, "body": "a finding from last time"}]
        self.assertFalse(self._confirm(stale, got))

    def test_refuses_same_comments_but_a_different_summary(self):
        """One part varied: the inline comments match, the body does not."""
        other = self._review(body="[code-review-sage] a different summary")
        got = [{"path": "src/a.py", "line": 4, "body": "widens scope"}]
        self.assertFalse(self._confirm(other, got))

    def test_refuses_same_body_and_count_but_a_different_comment(self):
        """One part varied: same size, same summary, different thing said."""
        got = [{"path": "src/a.py", "line": 4, "body": "a different finding"}]
        self.assertFalse(self._confirm(self._review(), got))

    def test_refuses_the_same_comment_on_a_different_line(self):
        """Where a comment lands is part of what the review says."""
        got = [{"path": "src/a.py", "line": 9, "body": "widens scope"}]
        self.assertFalse(self._confirm(self._review(), got))

    def test_confirms_a_pending_draft_whose_lines_are_still_unresolved(self):
        """GitHub resolves `line` and `side` only once a review is submitted;
        a PENDING review's comments carry null for both and only a diff
        `position`. The anchor is then checked through the pull request's
        diff: the payload's (path, line) occupies one position, and the
        comment has to sit there."""
        got = [{"path": "src/a.py", "line": None, "original_line": None,
                "side": None, "position": 4, "original_position": 4,
                "body": "widens scope"}]
        self.assertEqual(
            self._confirm(self._review(), got, files=self._files()), "7")

    def test_pending_shape_refuses_a_stale_draft_anchored_elsewhere(self):
        """Same words, same commit, different position: a draft the poster
        failed to replace, not the one just sent."""
        got = [{"path": "src/a.py", "line": None, "original_line": None,
                "position": 2, "body": "widens scope"}]
        self.assertFalse(self._confirm(self._review(), got, files=self._files()))
        no_position = [{"path": "src/a.py", "line": None, "original_line": None,
                        "position": None, "body": "widens scope"}]
        self.assertFalse(
            self._confirm(self._review(), no_position, files=self._files()))

    def test_pending_shape_refuses_when_the_diff_cannot_place_the_anchor(self):
        """No patch for the file (binary or too large), or a diff read that
        fails, leaves the anchor unprovable, so the draft stays unconfirmed."""
        got = [{"path": "src/a.py", "line": None, "original_line": None,
                "position": 4, "body": "widens scope"}]
        withheld = [{"filename": "src/a.py", "patch": None}]
        self.assertFalse(self._confirm(self._review(), got, files=withheld))

        def failing(path, jq=None, *, paginate=False, host=None):
            if path.endswith("/files"):
                raise RuntimeError("gh timed out")
            if path.endswith("/pulls/1"):
                return [{"head": {"sha": "abc123"}, "base": {"sha": "base1"}}]
            return got if "/comments" in path else self._review()
        with unittest.mock.patch.object(discovery, "run_gh_json", failing):
            self.assertFalse(D._draft_confirmed(self.LINK, self._payload()))

    def test_pending_shape_refuses_when_the_head_moved_during_posting(self):
        """`/files` serves the CURRENT head's diff. A push that lands while the
        draft is being posted would place the payload's lines in a diff the
        draft is not anchored to, so a head other than the draft's commit
        leaves the anchors unprovable."""
        got = [{"path": "src/a.py", "line": None, "original_line": None,
                "position": 4, "body": "widens scope"}]
        self.assertFalse(self._confirm(self._review(), got, files=self._files(),
                                       head="def456"))
        self.assertFalse(self._confirm(self._review(), got, files=self._files(),
                                       head=""))

    def test_pending_shape_refuses_a_push_between_the_head_and_files_reads(self):
        """The head is checked again after `/files` is read, so a push that
        lands between the two reads is caught: the diff that came back is the
        new head's, and the anchors cannot be trusted."""
        got = [{"path": "src/a.py", "line": None, "original_line": None,
                "position": 4, "body": "widens scope"}]
        heads = iter(["abc123", "def456"])
        files = self._files()

        def run_gh_json(path, jq=None, *, paginate=False, host=None):
            if "/comments" in path:
                return got
            if path.endswith("/files"):
                return files
            if path.endswith("/pulls/1"):
                return [{"head": {"sha": next(heads)}, "base": {"sha": "base1"}}]
            return self._review()
        with unittest.mock.patch.object(discovery, "run_gh_json", run_gh_json):
            self.assertFalse(D._draft_confirmed(self.LINK, self._payload()))

    def test_pending_shape_refuses_a_head_that_only_matches_after_the_files_read(self):
        """The head is checked BEFORE `/files` too: a head that reads as
        another commit first and as the draft's commit afterwards means the
        diff that came back may be the other commit's, so the second read
        agreeing is not enough."""
        got = [{"path": "src/a.py", "line": None, "original_line": None,
                "position": 4, "body": "widens scope"}]
        files = self._files()
        files_read = []

        def run_gh_json(path, jq=None, *, paginate=False, host=None):
            if "/comments" in path:
                return got
            if path.endswith("/files"):
                files_read.append(path)
                return files
            if path.endswith("/pulls/1"):
                # Keyed on whether the diff has been read, not on how many
                # head reads came first, so only the pre-read check can refuse.
                return [{"head": {"sha": "abc123" if files_read else "def456"},
                         "base": {"sha": "base1"}}]
            return self._review()
        with unittest.mock.patch.object(discovery, "run_gh_json", run_gh_json):
            self.assertFalse(D._draft_confirmed(self.LINK, self._payload()))

    def test_pending_shape_refuses_a_base_retarget_with_the_head_unchanged(self):
        """`/files` is the diff between the CURRENT base and head, so a base
        retarget moves which line a position names even while the head stays
        the draft's commit. The (head, base) pair is pinned before the
        comments are read and must read the same after `/files`: a retarget
        anywhere in that window leaves the anchors unprovable. Each case is
        keyed on how far the read-back has got, so only the base changes."""
        got = [{"path": "src/a.py", "line": None, "original_line": None,
                "position": 4, "body": "widens scope"}]
        files = self._files()

        def reads(base_at):
            seen = []

            def run_gh_json(path, jq=None, *, paginate=False, host=None):
                if "/comments" in path:
                    seen.append("comments")
                    return got
                if path.endswith("/files"):
                    seen.append("files")
                    return files
                if path.endswith("/pulls/1"):
                    return [{"head": {"sha": "abc123"},
                             "base": {"sha": base_at(seen)}}]
                return self._review()
            return run_gh_json

        cases = {
            "between the comments and files reads":
                lambda seen: "base2" if "comments" in seen else "base1",
            "after the files read":
                lambda seen: "base2" if "files" in seen else "base1",
            "no base reported": lambda seen: "",
        }
        for name, base_at in cases.items():
            with self.subTest(name), unittest.mock.patch.object(
                    discovery, "run_gh_json", reads(base_at)):
                self.assertFalse(D._draft_confirmed(self.LINK, self._payload()))
        # The same reads with the base held still confirm, so the refusals
        # above are the base moving and nothing else.
        with unittest.mock.patch.object(
                discovery, "run_gh_json", reads(lambda seen: "base1")):
            self.assertEqual(D._draft_confirmed(self.LINK, self._payload()), "7")

    def test_pending_shape_still_refuses_a_different_path_or_body(self):
        """Position checking widens nothing else: path and body still identify."""
        other_path = [{"path": "src/b.py", "line": None, "original_line": None,
                       "position": 4, "body": "widens scope"}]
        other_body = [{"path": "src/a.py", "line": None, "original_line": None,
                       "position": 4, "body": "a different finding"}]
        files = self._files()
        self.assertFalse(self._confirm(self._review(), other_path, files=files))
        self.assertFalse(self._confirm(self._review(), other_body, files=files))

    def test_pending_shape_refuses_a_missing_or_extra_comment(self):
        payload = self._payload()
        payload["comments"].append(
            {"path": "src/c.py", "line": 12, "side": "RIGHT", "body": "second"})
        one = [{"path": "src/a.py", "line": None, "original_line": None,
                "position": 4, "body": "widens scope"}]
        files = self._files()
        self.assertFalse(
            self._confirm(self._review(), one, payload=payload, files=files))
        extra = one + [{"path": "src/c.py", "line": None, "original_line": None,
                        "position": 9, "body": "second"},
                       {"path": "src/d.py", "line": None, "original_line": None,
                        "position": 1, "body": "third"}]
        self.assertFalse(
            self._confirm(self._review(), extra, payload=payload, files=files))

    def test_pending_shape_matches_same_body_comments_by_anchor_not_order(self):
        """Two pending comments with the same path and body sort as a tie
        (neither has a resolved line), so pairing them with the payload by
        position in a sorted list depends on the order GitHub returns them.
        Each comment's position is resolved to its line through the diff
        instead, and the two sides compare as multisets of anchors: the
        draft is confirmed in either return order, and refused when one of
        the two sits on a line the payload never named."""
        payload = self._payload()
        payload["comments"] = [
            {"path": "src/a.py", "line": 2, "side": "RIGHT", "body": "same"},
            {"path": "src/a.py", "line": 4, "side": "RIGHT", "body": "same"},
        ]
        at_2 = {"path": "src/a.py", "line": None, "original_line": None,
                "position": 2, "body": "same"}
        at_4 = {"path": "src/a.py", "line": None, "original_line": None,
                "position": 4, "body": "same"}
        at_5 = {"path": "src/a.py", "line": None, "original_line": None,
                "position": 5, "body": "same"}
        files = self._files()
        for got in ([at_2, at_4], [at_4, at_2]):
            self.assertEqual(self._confirm(self._review(), got,
                                           payload=payload, files=files), "7")
        for got in ([at_2, at_5], [at_5, at_2], [at_4, at_4]):
            self.assertFalse(self._confirm(self._review(), got,
                                           payload=payload, files=files))

    def test_mixed_resolved_and_pending_same_body_comments_confirm(self):
        """One same-body comment with a resolved line and one still pending
        pair by anchor, whichever the resolved one's line is."""
        payload = self._payload()
        payload["comments"] = [
            {"path": "src/a.py", "line": 2, "side": "RIGHT", "body": "same"},
            {"path": "src/a.py", "line": 4, "side": "RIGHT", "body": "same"},
        ]
        resolved_4 = {"path": "src/a.py", "line": 4, "position": 4,
                      "body": "same"}
        pending_2 = {"path": "src/a.py", "line": None, "original_line": None,
                     "position": 2, "body": "same"}
        self.assertEqual(self._confirm(self._review(), [resolved_4, pending_2],
                                       payload=payload, files=self._files()),
                         "7")

    def test_patch_positions_follow_githubs_counting(self):
        """Position counts every line below the first `@@`, including later
        hunk headers and removed lines, and maps only lines the new file has."""
        patch = ("@@ -1,3 +1,3 @@\n a\n-b\n+B\n c\n"
                 "@@ -10,2 +10,3 @@\n j\n+K\n k\n\\ No newline at end of file")
        got = D._patch_positions(patch)
        self.assertEqual(got, {1: 1, 2: 3, 3: 4, 10: 6, 11: 7, 12: 8})

    def test_refuses_a_matching_body_anchored_to_another_revision(self):
        """Right words about the wrong code is not the review that was sent."""
        got = [{"path": "src/a.py", "line": 4, "body": "widens scope"}]
        self.assertFalse(self._confirm(self._review(commit="deadbee"), got))

    def test_refuses_when_an_inline_comment_is_missing(self):
        self.assertFalse(self._confirm(self._review(), []))

    def test_refuses_a_payload_with_no_commit_id(self):
        """An unanchored draft cannot be identified, so it is never confirmed."""
        got = [{"path": "src/a.py", "line": 4, "body": "widens scope"}]
        self.assertFalse(self._confirm(self._review(), got,
                                       payload=self._payload(commit="")))

    def test_tolerates_crlf_in_the_body_github_echoes_back(self):
        """Line-ending form is not a difference in what the review says."""
        got = [{"path": "src/a.py", "line": 4, "body": "widens scope"}]
        crlf = self._review(body="[code-review-sage] summary\r\n")
        self.assertTrue(self._confirm(crlf, got))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
