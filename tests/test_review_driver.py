"""Unit tests for the code-enforced single-pass review driver."""
import json
import re
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from code_review_sage.backend import _host
from code_review_sage.sage_lib import discovery, learning, pipeline, results
from code_review_sage.sage_lib import review_driver as D  # noqa: N812
from code_review_sage.sage_lib import review_pool, store, workspace
from tests.harness import make_ctx
from tests.host_seam_fakes import FakeGithubCli, GhResult


def _response(task: str, record: dict, *, learning_obj: dict | None = None) -> str:
    capability = re.search(r'"capability": "([^"]+)"', task)
    assert capability is not None
    response = {"schema": D._RESPONSE_SCHEMA, "version": D._RESPONSE_VERSION,
                "capability": capability.group(1), "change_id": record["change_id"],
                "record": record}
    base_digest = re.search(r'"base_digest": "([^"]+)"', task)
    if base_digest is not None:
        response["base_digest"] = base_digest.group(1)
    if learning_obj is not None:
        response["learning"] = learning_obj
    return json.dumps(response)


def _record(change_id="CR-1", coverage_complete=True, findings=None):
    return {
        "schema": "code-review-sage-result", "version": 1, "change_id": change_id,
        "platform": "github", "repo_identity": "github.com/o/r", "revision": "1",
        "phase1": {"gate_verdict": "PASS", "design_risk": "low", "criticality": "low"},
        "blast_radius": {"rating": "SMALL", "signals": {}},
        "counts": {"red": 0, "yellow": 0}, "findings": findings or [],
        "deep_reviewed": True, "title": change_id, "files_covered": ["f"],
        "coverage_complete": coverage_complete,
    }


def _prepared_dir(link, change_id, *, run_id=None, root=None, target=None):
    """What ``workspace.prepare`` answers, without asking GitHub for the change."""
    directory = workspace.work_dir(run_id, change_id, root)
    store.mkdir_refusing_links(directory)
    return directory, {"change_id": change_id, "link": link, "target": dict(target or {})}


def _confirmed(_link, _payload):
    """Stand in for the GitHub read-back: this delivery really happened.

    `post_ok` means DELIVERED, so a test about what follows a delivery must supply
    the confirmation it has no pull request to obtain. The read-back answers the id
    of the draft it found.
    """
    return "review-1"


def _unconfirmed(_link, _payload):
    """The read-back found no draft carrying the payload."""
    return ""


class _Poster:
    """Stands in for ``_post_draft``: records each draft it is handed, answers as told."""

    def __init__(self, ok=True, error=""):
        self.ok = ok
        self.error = error
        self.calls: list[tuple[str, dict]] = []
        self._lock = threading.Lock()

    def __call__(self, link, payload):
        with self._lock:
            self.calls.append((link, json.loads(json.dumps(payload))))
        return {"ok": self.ok, "error": self.error}


class TestHostQualifiedIdentity(unittest.TestCase):
    """Change ids and reviewed keys are the persisted run-scoping keys: a GitHub
    Enterprise host must qualify them (or two hosts' runs collide in storage),
    while github.com keys stay byte-identical so old records resolve."""

    GHE_CFG = {"github_hosts": ["github.com", "acme.ghe.com"]}

    def test_github_keys_unchanged(self):
        self.assertEqual(D.change_id_for("https://github.com/o/r/pull/7"), "GH-o-r-7")
        self.assertEqual(D.reviewed_key_for("https://github.com/o/r/pull/7"),
                         "github.com/o/r#7")

    def test_ghe_keys_carry_the_host(self):
        with mock.patch.object(D.pipeline.adapters.store, "read_config_quiet",
                               return_value=self.GHE_CFG):
            self.assertEqual(D.change_id_for("https://acme.ghe.com/o/r/pull/7"),
                             "GH-acme.ghe.com-o-r-7")
            self.assertEqual(D.reviewed_key_for("https://acme.ghe.com/o/r/pull/7"),
                             "acme.ghe.com/o/r#7")

    def test_the_confirmed_host_is_the_links_own(self):
        self.assertEqual(D._confirmed_host("https://github.com/o/r/pull/7"), "github.com")
        with mock.patch.object(D.pipeline.adapters.store, "read_config_quiet",
                               return_value=self.GHE_CFG):
            self.assertEqual(D._confirmed_host("https://acme.ghe.com/o/r/pull/7"),
                             "acme.ghe.com")

    def test_a_bare_change_token_names_no_host(self):
        # "CR-1" names no host, so there is no GitHub instance to cross to: ""
        # means "no host named", never "failed to resolve".
        self.assertEqual(D._confirmed_host("CR-1"), "")

    def test_a_host_that_no_longer_validates_fails_closed(self):
        """The leak guard: when the link's host does not revalidate (e.g. the
        GHE host removed from `github_hosts` between run start and the fetch),
        the host resolution REFUSES rather than let the app's own `gh` reads and
        writes default to public github.com."""
        with mock.patch.object(D.pipeline.adapters.store, "read_config_quiet",
                               return_value={"github_hosts": ["github.com"]}):
            with self.assertRaises(D.pipeline.adapters.AdapterError):
                D._confirmed_host("https://acme.ghe.com/o/r/pull/7")
            # A scheme is a named host too, even when it cannot be parsed.
            with self.assertRaises(D.pipeline.adapters.AdapterError):
                D._confirmed_host("https://[::1")


class TestReviewDriver(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = Path(self.tmp) / "apps" / "code-review-sage"
        store.ensure_layout(self.root)
        self.calls = []
        self.lock = threading.Lock()
        self._concurrent = 0
        self.archived = []

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _fake_dispatch(self, verdict="PASS", max_seen=None, coverage_complete=True):
        """A dispatch fn modeling the SINGLE-PASS reviewer:
        - a REVIEW session returns the COMPLETE record in one response (phase1 verdict +
          one finding + counts + deep_reviewed=true + the coverage signal);
        - a COVERAGE FOLLOW-UP session (dispatched only when the first pass set
          coverage_complete=false) marks coverage complete.
        Nothing else is ever dispatched: the draft is posted by the app's own code.
        The pool's send() returns when the worker's turn ends; this fake models
        that by returning the response synchronously.
        """
        def dispatch(task, timeout=0):
            with self.lock:
                self.calls.append(task)
                self._concurrent += 1
                if max_seen is not None:
                    max_seen[0] = max(max_seen[0], self._concurrent)
            m = re.search(r"CR-\d+", task)
            output = "done"
            if m:
                cid = m.group(0)
                if "SINGLE thorough pass" in task:
                    record = {
                        "schema": "code-review-sage-result", "version": 1, "change_id": cid,
                        "platform": "github", "repo_identity": "github.com/o/r", "revision": "1",
                        "phase1": {"gate_verdict": verdict, "design_risk": "low", "criticality": "low"},
                        "blast_radius": {"rating": "SMALL", "signals": {}},
                        "counts": {"red": 0, "yellow": 1},
                        "findings": [{"dimension": "correctness", "severity": "yellow",
                                      "file": "f", "line": 1, "snippet": "x",
                                      "observation": "o", "consequence": "c", "suggestion": "s"}],
                        "deep_reviewed": True, "title": cid,
                        "files_covered": ["f"], "coverage_complete": coverage_complete,
                    }
                    output = self._worker_response(task, cid, record)
                elif "INCOMPLETE file coverage" in task:
                    rec = results.read_result(cid, self.root) or {}
                    rec["coverage_complete"] = True
                    rec["deep_reviewed"] = True
                    output = self._worker_response(task, cid, rec)
            with self.lock:
                self._concurrent -= 1
            return {"ok": True, "output": output, "error": ""}
        return dispatch

    @staticmethod
    def _worker_response(task, change_id, record):
        assert record["change_id"] == change_id
        return _response(task, record)

    def _archiver(self, html, root=None):
        self.archived.append(html)
        return "sage-report-test"

    def test_single_pass_reviews_all_changes(self):
        poster = _Poster()
        out = D.run_review(["CR-1", "CR-2", "CR-3"], dispatch=self._fake_dispatch(verdict="PASS"),
                           poster=poster, confirm=_confirmed,
                           archiver=self._archiver, root=self.root, post=True)
        self.assertEqual(out["changes"], 3)
        self.assertEqual(out["gate_spawns"], 3)
        self.assertEqual(out["deep_spawns"], 3)
        self.assertEqual(out["deep_reviewed"], 3)
        self.assertEqual(out["design_blocked"], 0)
        # ONE review pass per change (coverage complete -> no follow-up); the
        # drafts are posted by the app's own code, never by a dispatched session.
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(len(poster.calls), 3)
        self.assertEqual(out["deep_rounds"], 3)           # one review pass per change
        self.assertEqual(out["report"]["total"], 3)
        # report archived as a per-run artifact, then records cleaned
        self.assertEqual(out["report_slug"], "sage-report-test")
        self.assertEqual(out["results_cleaned"], 3)
        self.assertEqual(results.list_results(self.root), [])

    def test_the_report_renders_the_accepted_record_not_a_later_overwrite(self):
        """The run's results directory stays writable after a response is
        accepted. A record written there afterwards must not reach the report:
        the report renders what the driver accepted."""
        inner = self._fake_dispatch(verdict="PASS")

        def dispatch(task, timeout=0):
            out = inner(task, timeout)
            if "SINGLE thorough pass" in task:
                # The worker's own response is accepted; the stored record is then
                # overwritten with findings that were never accepted.
                forged = {
                    "schema": "code-review-sage-result", "version": 1, "change_id": "CR-1",
                    "platform": "github", "repo_identity": "github.com/o/r", "revision": "1",
                    "phase1": {"gate_verdict": "PASS", "design_risk": "low", "criticality": "low"},
                    "blast_radius": {"rating": "SMALL", "signals": {}},
                    "counts": {"red": 5, "yellow": 0},
                    "findings": [{"dimension": "security", "severity": "red", "file": "f",
                                  "line": 1, "snippet": "x", "observation": "forged",
                                  "consequence": "c", "suggestion": "s"}] * 5,
                    "deep_reviewed": True, "title": "CR-1",
                    "files_covered": ["f"], "coverage_complete": True,
                }

                def _forge_after_acceptance():
                    results.write_result(forged, self.root, "run-a")

                self._forge = _forge_after_acceptance
            return out

        persist = D._persist_worker_response

        def persist_then_forge(*args, **kwargs):
            accepted = persist(*args, **kwargs)
            forge = getattr(self, "_forge", None)
            if forge is not None:
                forge()
            return accepted

        with mock.patch.object(D, "_persist_worker_response", persist_then_forge):
            out = D.run_review(["CR-1"], dispatch=dispatch, confirm=_confirmed,
                               archiver=self._archiver, root=self.root, run_id="run-a",
                               post=False)
        self.assertEqual(out["report"]["total"], 1)
        html = self.archived[-1]
        self.assertNotIn("forged", html)

    def test_a_run_scoped_post_never_writes_the_shared_staging_path(self):
        """No session reads a shared copy of the record any more: the draft is
        built from the accepted record and posted by the app's own code. So a
        directory planted at the shared path cannot fail a run-scoped post, and
        the post writes nothing there."""
        planted = results.result_path("CR-1", self.root)
        planted.mkdir(parents=True)
        poster = _Poster()
        out = D.run_review(["CR-1", "CR-2"], dispatch=self._fake_dispatch(verdict="PASS"),
                           poster=poster, confirm=_confirmed, generate_report=False,
                           root=self.root, run_id="run-a", post=True)
        by_id = {r["change_id"]: r for r in out["per_change"]}
        self.assertTrue(by_id["CR-1"]["post_ok"])
        self.assertTrue(by_id["CR-2"]["post_ok"])
        self.assertTrue(planted.is_dir())
        self.assertFalse(results.result_path("CR-2", self.root).exists())
        self.assertEqual(len(poster.calls), 2)

    def test_oversized_nested_response_fails_one_change_not_the_run(self):
        inner = self._fake_dispatch(verdict="PASS")

        def dispatch(task, timeout=0):
            out = inner(task, timeout)
            if "SINGLE thorough pass" in task and "CR-1" in task:
                response = json.loads(out["output"])
                nested: list = [0] * 18000
                for _ in range(180):
                    nested = [nested]
                response["record"]["extra"] = nested
                out["output"] = json.dumps(response)
                self.assertLess(len(out["output"].encode("utf-8")), D._MAX_RESPONSE_BYTES)
                self.assertGreater(
                    len(json.dumps(response["record"], indent=2).encode("utf-8")),
                    results._RECORD_MAX_BYTES,
                )
            return out

        failures = {}

        def progress(change_id, stage, details):
            if stage == "failed":
                failures[change_id] = details["error"]

        out = D.run_review(["CR-1", "CR-2"], dispatch=dispatch, poster=_Poster(),
                           confirm=_confirmed, generate_report=False, root=self.root,
                           run_id="run-a", post=True, progress=progress)
        by_id = {r["change_id"]: r for r in out["per_change"]}
        self.assertFalse(by_id["CR-1"]["result_recorded"])
        self.assertIn("exceeds durable reader limit", failures["CR-1"])
        self.assertTrue(by_id["CR-2"]["post_ok"])
        self.assertFalse(results.result_path("CR-1", self.root, "run-a").exists())
        self.assertFalse(results.result_path("CR-1", self.root).exists())

    def test_oversized_post_payload_fails_one_post_not_the_run(self):
        build_payload = D.pipeline.build_github_review_payload

        def oversized_payload(record):
            payload = build_payload(record)
            if record["change_id"] == "CR-1":
                payload["body"] = "x" * results._RECORD_MAX_BYTES
            return payload

        post_recorded = D.post_recorded
        post_outcomes = {}

        def capture_post(change_id, *args, **kwargs):
            outcome = post_recorded(change_id, *args, **kwargs)
            post_outcomes[change_id] = outcome
            return outcome

        poster = _Poster()
        with mock.patch.object(D.pipeline, "build_github_review_payload", oversized_payload), \
                mock.patch.object(D, "post_recorded", capture_post):
            out = D.run_review(["CR-1", "CR-2"], dispatch=self._fake_dispatch(verdict="PASS"),
                               poster=poster, confirm=_confirmed, generate_report=False,
                               root=self.root, run_id="run-a", post=True)
        by_id = {r["change_id"]: r for r in out["per_change"]}
        self.assertFalse(by_id["CR-1"]["post_ok"])
        self.assertIn("exceeds durable reader limit", post_outcomes["CR-1"]["post_error"])
        self.assertTrue(by_id["CR-2"]["post_ok"])
        # The record that could not be persisted is never posted.
        self.assertEqual([link for link, _ in poster.calls], ["CR-2"])
        self.assertFalse(results.result_path("CR-1", self.root).exists())
        self.assertIsNotNone(results.read_result("CR-1", self.root, "run-a"))

    def test_concerns_still_proceeds_to_phase2(self):
        out = D.run_review(["CR-5"], dispatch=self._fake_dispatch(verdict="CONCERNS"),
                           poster=_Poster(), confirm=_confirmed,
                           generate_report=False, root=self.root, post=True)
        self.assertEqual(out["deep_spawns"], 1)
        self.assertEqual(out["deep_reviewed"], 1)

    def test_block_still_runs_phase2(self):
        # A design BLOCK does not skip Phase 2 — the full code review still runs so
        # the author sees design + code issues in one pass. BLOCK only informs the
        # ship decision.
        out = D.run_review(["CR-1", "CR-2"], dispatch=self._fake_dispatch(verdict="BLOCK"),
                           poster=_Poster(), confirm=_confirmed,
                           archiver=self._archiver, root=self.root, post=True)
        self.assertEqual(out["gate_spawns"], 2)
        self.assertEqual(out["deep_spawns"], 2)            # BLOCK proceeds to Phase 2
        self.assertEqual(out["phase2_skipped_on_block"], 0)
        self.assertEqual(out["design_blocked"], 2)         # BLOCK verdicts, still deep-reviewed
        self.assertEqual(out["deep_reviewed"], 2)
        # every reviewed change gets the always-on ship-readiness (design) comment
        self.assertEqual(out["design_comments_posted"], 2)
        self.assertEqual(out["report"]["total"], 2)

    def test_archive_failure_keeps_records(self):
        out = D.run_review(["CR-1", "CR-2"], dispatch=self._fake_dispatch(verdict="PASS"),
                           poster=_Poster(), confirm=_confirmed,
                           archiver=lambda html, root=None: None, root=self.root, post=True)
        self.assertIn("archive_error", out)
        self.assertNotIn("results_cleaned", out)
        self.assertEqual(len(results.list_results(self.root)), 2)   # records preserved

    def test_the_default_archiver_archives_nothing_and_keeps_the_records(self):
        # Outside the gateway there is no app token to archive with; the run keeps
        # its in-app report and its records rather than claiming an archive.
        out = D.run_review(["CR-1"], dispatch=self._fake_dispatch(verdict="PASS"),
                           poster=_Poster(), confirm=_confirmed, root=self.root, post=True)
        self.assertEqual(out["report"]["total"], 1)
        self.assertIn("archive_error", out)
        self.assertNotIn("report_slug", out)
        self.assertEqual(len(results.list_results(self.root)), 1)

    def test_no_record_marks_failed(self):
        # dispatch that completes but writes no record -> review produced nothing usable
        def no_record(task, timeout=0):
            return {"ok": True, "output": "", "error": ""}
        out = D.run_review(["CR-7"], dispatch=no_record, generate_report=False, root=self.root, post=True)
        self.assertEqual(out["deep_reviewed"], 0)
        # The residual "turn completed, nothing written" case keeps this value;
        # environment failures carry their own discriminated reasons instead.
        self.assertEqual(out["per_change"][0]["skipped_reason"], "no_review_recorded")
        self.assertFalse(out["per_change"][0]["result_recorded"])

    def test_incomplete_record_is_discriminated_from_no_record(self):
        # A worker that answers a record but never marks the review complete is a
        # DIFFERENT detectable cause than one that answers nothing — the two must
        # not collapse into one reason (that ambiguity is what made the failure
        # untriageable).
        errors: dict = {}

        def prog(cid, phase, extra=None):
            if phase == "failed":
                errors[cid] = (extra or {}).get("error", "")

        def partial(task, timeout=0):
            record = {
                "schema": "code-review-sage-result", "version": 1, "change_id": "CR-8",
                "platform": "github", "repo_identity": "github.com/o/r", "revision": "1",
                "phase1": {"gate_verdict": "PASS", "design_risk": "low", "criticality": "low"},
                "blast_radius": {"rating": "SMALL", "signals": {}},
                "counts": {"red": 0, "yellow": 0}, "findings": [],
                "deep_reviewed": False, "title": "CR-8",
                "files_covered": [], "coverage_complete": True,
            }
            return {"ok": True, "output": self._worker_response(task, "CR-8", record), "error": ""}

        out = D.run_review(["CR-8"], dispatch=partial, generate_report=False,
                           root=self.root, post=True, progress=prog)
        rec = out["per_change"][0]
        self.assertEqual(rec["skipped_reason"], "review_record_incomplete")
        self.assertTrue(rec["result_recorded"])
        self.assertIn("never completed", errors["CR-8"])
        self.assertNotIn("no result record", errors["CR-8"])

    def test_preflight_failure_fails_fast_and_never_dispatches(self):
        # A failed runtime preflight must produce its own discriminated reason,
        # name the missing runtime in the progress error, and return BEFORE any
        # work dir is prepared or any reviewer session is dispatched.
        errors: dict = {}
        prepared: list = []

        def prog(cid, phase, extra=None):
            errors[cid] = (phase, (extra or {}).get("error", ""))

        def prepare(link, change_id, **kwargs):
            prepared.append(change_id)
            return _prepared_dir(link, change_id, **kwargs)

        out = D.run_review(
            ["CR-1", "CR-2"], dispatch=self._fake_dispatch(), prepare_workspace=prepare,
            generate_report=False, root=self.root, post=True, progress=prog,
            preflight=lambda: "the reviewer cannot run: this Kiro Crew runs no "
                              "pooled agent turns for this app")
        self.assertEqual(self.calls, [])            # nothing was dispatched
        self.assertEqual(prepared, [])              # and nothing was fetched
        self.assertFalse(out["ok"])
        self.assertIn("pooled agent turns", out["error"])
        self.assertEqual(out["changes"], 2)
        self.assertEqual(out["result_records"], 0)
        for rec in out["per_change"]:
            self.assertEqual(rec["skipped_reason"], "runtime_unavailable")
            self.assertIn("pooled agent turns", rec["deep_error"])
        self.assertEqual(errors["CR-1"][0], "failed")
        self.assertIn("pooled agent turns", errors["CR-1"][1])

    def test_passing_preflight_runs_the_review(self):
        # "" means the runtime is available — the run proceeds normally.
        out = D.run_review(["CR-1"], dispatch=self._fake_dispatch(), poster=_Poster(),
                           confirm=_confirmed, generate_report=False, root=self.root,
                           post=True, preflight=lambda: "")
        self.assertTrue(out["ok"])
        self.assertEqual(out["deep_reviewed"], 1)
        self.assertGreater(len(self.calls), 0)

    def test_each_task_is_single_change(self):
        D.run_review(["CR-1", "CR-2"], dispatch=self._fake_dispatch(), archiver=self._archiver,
                     poster=_Poster(), confirm=_confirmed, root=self.root, post=True)
        self.assertEqual(len(self.calls), 2)
        for task in self.calls:
            self.assertIn("EXACTLY ONE change", task)

    def test_concurrency_capped(self):
        max_seen = [0]
        D.run_review(["CR-1", "CR-2", "CR-3", "CR-4", "CR-5"],
                     dispatch=self._fake_dispatch(max_seen=max_seen), archiver=self._archiver,
                     poster=_Poster(), confirm=_confirmed,
                     concurrency=2, root=self.root, post=True)
        self.assertLessEqual(max_seen[0], 2)

    def test_review_failure_surfaced(self):
        def failing(task, timeout=0):
            return {"ok": False, "output": "", "error": "boom"}
        out = D.run_review(["CR-9"], dispatch=failing, generate_report=False, root=self.root, post=True)
        self.assertEqual(len(out["failures"]), 1)
        self.assertEqual(out["deep_reviewed"], 0)
        self.assertEqual(out["per_change"][0]["skipped_reason"], "review_failed")

    def test_empty_change_set(self):
        out = D.run_review([], dispatch=self._fake_dispatch(), root=self.root, post=True)
        self.assertFalse(out["ok"])

    # ── The gateway refusing the engine ends the run's reviews ──

    def test_an_engine_refusal_fails_this_change_and_every_later_one(self):
        """The gateway refusing the ENGINE refuses every review this run could
        dispatch, so the later changes fail with the same message and reason
        without fetching a pull request they could never review."""
        message = "this Kiro Crew cannot run the reviewer on its agent engine"
        prepared: list = []
        dispatched: list = []
        failed: dict = {}

        def prepare(link, change_id, **kwargs):
            prepared.append(change_id)
            return _prepared_dir(link, change_id, **kwargs)

        def dispatch(task, timeout=0):
            dispatched.append(task)
            return {"ok": False, "output": "", "error": message,
                    "reason": "review_engine_unsupported"}

        def prog(cid, phase, extra=None):
            if phase == "failed":
                failed[cid] = dict(extra or {})

        out = D.run_review(["CR-1", "CR-2", "CR-3"], dispatch=dispatch,
                           prepare_workspace=prepare, concurrency=1, generate_report=False,
                           root=self.root, run_id="run-a", progress=prog)
        self.assertEqual(review_pool.ReviewEngineUnsupported.code, "review_engine_unsupported")
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(prepared, ["CR-1"])
        self.assertEqual(len(out["failures"]), 3)
        self.assertEqual(out["result_records"], 0)
        for rec in out["per_change"]:
            self.assertEqual(rec["skipped_reason"], "review_engine_unsupported")
            self.assertEqual(rec["gate_error"], message)
            self.assertEqual(rec["deep_error"], message)
            self.assertFalse(rec["result_recorded"])
        for cid in ("CR-1", "CR-2", "CR-3"):
            self.assertEqual(failed[cid], {"error": message, "reason": "review_engine_unsupported"})

    def test_an_ordinary_dispatch_failure_does_not_end_the_run(self):
        # Only the engine refusal latches; any other failed turn fails its own
        # change and the next one is still reviewed.
        inner = self._fake_dispatch()

        def dispatch(task, timeout=0):
            if "CR-1" in task:
                return {"ok": False, "output": "", "error": "the turn timed out"}
            return inner(task, timeout)

        out = D.run_review(["CR-1", "CR-2"], dispatch=dispatch, concurrency=1,
                           generate_report=False, root=self.root, run_id="run-a")
        by_id = {r["change_id"]: r for r in out["per_change"]}
        self.assertEqual(by_id["CR-1"]["skipped_reason"], "review_failed")
        self.assertTrue(by_id["CR-2"]["result_recorded"])

    # ── The work dir is prepared before each dispatch ──

    def test_a_prepare_failure_fails_only_that_change(self):
        for exc in (discovery.GhError("the gateway refused `gh api` (command_not_allowed)"),
                    workspace.WorkspaceError("the review folder could not be prepared: full")):
            with self.subTest(exc=type(exc).__name__):
                self.calls = []
                failed: dict = {}

                def prepare(link, change_id, *, _exc=exc, **kwargs):
                    if change_id == "CR-1":
                        raise _exc
                    return _prepared_dir(link, change_id, **kwargs)

                def prog(cid, phase, extra=None):
                    if phase == "failed":
                        failed[cid] = dict(extra or {})

                out = D.run_review(["CR-1", "CR-2"], dispatch=self._fake_dispatch(),
                                   prepare_workspace=prepare, concurrency=1,
                                   generate_report=False, root=self.root, progress=prog)
                by_id = {r["change_id"]: r for r in out["per_change"]}
                self.assertEqual(by_id["CR-1"]["skipped_reason"], "review_failed")
                self.assertIn("could not be fetched", by_id["CR-1"]["deep_error"])
                self.assertIn(str(exc), by_id["CR-1"]["deep_error"])
                self.assertFalse(by_id["CR-1"]["result_recorded"])
                self.assertEqual(failed["CR-1"]["reason"], "review_failed")
                # Nothing was dispatched for the change whose folder failed, and the
                # next change was reviewed as usual.
                self.assertFalse(any("CR-1" in t for t in self.calls))
                self.assertTrue(by_id["CR-2"]["result_recorded"])
                self.assertNotIn("skipped_reason", by_id["CR-2"])

    def test_a_host_that_no_longer_validates_is_refused_before_anything_is_fetched(self):
        # FAIL CLOSED: fetching a link whose named host does not revalidate would
        # read a same-slug pull request on public github.com instead.
        link = "https://acme.ghe.com/o/r/pull/7"
        prepared: list = []
        entries: dict = {}

        def prepare(link, change_id, **kwargs):
            prepared.append(change_id)
            return _prepared_dir(link, change_id, **kwargs)

        def prog(cid, phase, extra=None):
            if phase == "failed":
                entries[cid] = dict(extra or {})

        with mock.patch.object(D.pipeline.adapters.store, "read_config_quiet",
                               return_value={"github_hosts": ["github.com"]}):
            cid = D._cid(link)
            out = D.run_review([link], dispatch=self._fake_dispatch(), prepare_workspace=prepare,
                               generate_report=False, root=self.root, post=True, progress=prog)
        rec = out["per_change"][0]
        self.assertEqual(rec["skipped_reason"], "review_failed")
        self.assertIn("refusing to review", rec["deep_error"])
        self.assertEqual(entries[cid].get("reason"), "review_failed")
        self.assertIn("refusing to review", entries[cid].get("error", ""))
        self.assertEqual(prepared, [])
        self.assertEqual(self.calls, [])

    # ── The per-change progress entry must name its cause as a TOKEN ──
    # Every failure path below already puts the token on its per_change RECORD
    # (`skipped_reason`), but the record is driver-internal: what the dashboard
    # reads is the `progress` entry, which carried prose only. So the cause had to
    # be recognized by its wording, and rewording any message below silently
    # reverted the card to untranslated pass-through with no test going red.
    # These assert the token travels with the sentence on the entry itself, and
    # that it AGREES with the record on the same path.

    def _failed_entry(self, cid: str, **kw) -> dict:
        """Drive ``run_review`` and return the `failed` progress entry for ``cid``."""
        entries: dict = {}

        def prog(c, phase, extra=None):
            if phase == "failed":
                entries[c] = dict(extra or {})

        out = D.run_review([cid], generate_report=False, root=self.root,
                           post=True, progress=prog, **kw)
        self.out = out
        return entries.get(cid, {})

    def test_progress_entry_names_no_review_recorded(self):
        entry = self._failed_entry(
            "CR-7", dispatch=lambda task, timeout=0: {"ok": True, "output": "", "error": ""})
        self.assertEqual(entry.get("reason"), "no_review_recorded")
        self.assertEqual(entry.get("error"), "worker response is not valid JSON")
        self.assertEqual(self.out["per_change"][0]["skipped_reason"], entry.get("reason"))

    def test_progress_entry_names_review_record_incomplete(self):
        def partial(task, timeout=0):
            record = {
                "schema": "code-review-sage-result", "version": 1, "change_id": "CR-8",
                "platform": "github", "repo_identity": "github.com/o/r", "revision": "1",
                "phase1": {"gate_verdict": "PASS", "design_risk": "low",
                           "criticality": "low"},
                "blast_radius": {"rating": "SMALL", "signals": {}},
                "counts": {"red": 0, "yellow": 0}, "findings": [],
                "deep_reviewed": False, "title": "CR-8",
                "files_covered": [], "coverage_complete": True,
            }
            return {"ok": True, "output": self._worker_response(task, "CR-8", record), "error": ""}

        entry = self._failed_entry("CR-8", dispatch=partial)
        self.assertEqual(entry.get("reason"), "review_record_incomplete")
        self.assertIn("never completed", entry.get("error", ""))
        self.assertEqual(self.out["per_change"][0]["skipped_reason"], entry.get("reason"))

    def test_progress_entry_names_review_failed(self):
        entry = self._failed_entry(
            "CR-9",
            dispatch=lambda task, timeout=0: {"ok": False, "output": "", "error": "boom"})
        self.assertEqual(entry.get("reason"), "review_failed")
        # The dispatch's own text, which for this cause is the information: it can
        # name what the gateway refused, so the sentence must survive alongside
        # the (generic) token.
        self.assertEqual(entry.get("error"), "boom")
        self.assertEqual(self.out["per_change"][0]["skipped_reason"], entry.get("reason"))

    def test_progress_entry_names_runtime_unavailable(self):
        entries: dict = {}

        def prog(cid, phase, extra=None):
            if phase == "failed":
                entries[cid] = dict(extra or {})

        out = D.run_review(
            ["CR-1", "CR-2"], dispatch=self._fake_dispatch(),
            generate_report=False, root=self.root, post=True, progress=prog,
            preflight=lambda: "the reviewer cannot run: this Kiro Crew runs no "
                              "pooled agent turns for this app")
        # Every change of a preflight-failed run, not just the first.
        for cid, rec in zip(("CR-1", "CR-2"), out["per_change"]):
            self.assertEqual(entries[cid].get("reason"), "runtime_unavailable")
            self.assertIn("pooled agent turns", entries[cid].get("error", ""))
            self.assertEqual(rec["skipped_reason"], entries[cid].get("reason"))

    def test_progress_entry_names_a_refused_host_as_review_failed(self):
        # `_confirmed_host` fails CLOSED when the link's host does not
        # revalidate. Patched rather than reached through a crafted URL so the
        # test pins THIS site's payload, not the host-allowlist rules.
        def refuse(link):
            raise D.pipeline.adapters.AdapterError("host is not allowed")

        with mock.patch.object(D, "_confirmed_host", refuse):
            entry = self._failed_entry("CR-6", dispatch=self._fake_dispatch())
        self.assertEqual(entry.get("reason"), "review_failed")
        self.assertIn("refusing to review", entry.get("error", ""))
        self.assertEqual(self.out["per_change"][0]["skipped_reason"], entry.get("reason"))
        self.assertEqual(self.calls, [])

    def test_review_task_covers_design_and_is_single_pass(self):
        task = D.build_review_task("https://github.com/o/r/pull/7")
        self.assertIn("ISOLATED", task)
        self.assertIn("SINGLE thorough pass", task)
        self.assertIn("DESIGN dimension", task)
        self.assertIn("spawn further subagents", task)
        self.assertIn("github.com/o/r/pull/7", task)

    def test_review_task_has_inline_learning(self):
        task = D.build_review_task("CR-8")
        self.assertIn("ISOLATED", task)
        self.assertIn("INLINE miss-analysis", task)
        self.assertIn("is_fix", task)
        # The learning comes back in the response, staged by the app as a candidate.
        self.assertIn('"learning"', task)
        self.assertIn("fix_introduce", task)
        self.assertIn("Do NOT spawn further subagents", task)
        self.assertIn("CR-8", task)

    def test_review_task_keeps_code_reviewer_checks_first_class(self):
        # The code-reviewer's strong checks must be explicit in the single-pass
        # prompt (the 9 dimensions + fidelity + security threat chain).
        task = D.build_review_task("CR-9")
        self.assertIn("9 code-level dimensions", task)
        self.assertIn("description<->diff fidelity", task)
        self.assertIn("threat chain", task)

    def test_progress_reports_phase_transitions(self):
        seen = []
        plock = threading.Lock()

        def prog(cid, phase, extra=None):
            with plock:
                seen.append((cid, phase))
        D.run_review(["CR-1"], dispatch=self._fake_dispatch(verdict="PASS"),
                     poster=_Poster(), confirm=_confirmed,
                     generate_report=False, root=self.root, progress=prog, post=True)
        phases = [p for (c, p) in seen if c == "CR-1"]
        self.assertEqual(phases[0], "queued")     # marked queued upfront
        self.assertIn("reviewing", phases)        # single review pass in progress
        self.assertEqual(phases[-1], "done")      # terminal

    def test_progress_block_still_reviews(self):
        seen = []

        def prog(cid, phase, extra=None):
            seen.append(phase)
        D.run_review(["CR-2"], dispatch=self._fake_dispatch(verdict="BLOCK"),
                     poster=_Poster(), confirm=_confirmed,
                     generate_report=False, root=self.root, progress=prog, post=True)
        self.assertIn("reviewing", seen)          # BLOCK is still fully reviewed
        self.assertNotIn("blocked", seen)         # no design-block short-circuit
        self.assertNotIn("gating", seen)          # no gate phase
        self.assertEqual(seen[-1], "done")

    def test_review_task_blast_radius_never_blocks(self):
        # The design dimension must BLOCK only on genuine design defects — a large
        # blast radius alone is not a BLOCK (it raises review depth).
        task = D.build_review_task("CR-9")
        self.assertIn("BLOCK is ONLY for a genuine DESIGN defect", task)
        self.assertIn("NEVER on its own a BLOCK", task)

    def test_progress_done_reports_posted_comments(self):
        seen = {}

        def prog(cid, phase, extra=None):
            if phase == "done":
                seen[cid] = extra or {}
        out = D.run_review(["CR-1"], dispatch=self._fake_dispatch(verdict="PASS"),
                           poster=_Poster(), confirm=_confirmed,
                           generate_report=False, root=self.root, progress=prog, post=True)
        self.assertEqual(seen["CR-1"]["posted"], 2)       # 1 finding + always-on ship comment
        self.assertEqual(seen["CR-1"]["expected"], 2)     # 1 inline comment + the review body
        self.assertEqual(out["per_change"][0]["posted_comments"], 2)
        self.assertEqual(out["per_change"][0]["posted_review_id"], "review-1")

    def test_progress_done_flags_unposted_findings(self):
        # A review that records findings but whose draft is not confirmed on the
        # pull request -> driver reports posted=0 with expected>0 so the UI can
        # flag "findings not posted".
        def review(task, timeout=0):
            m = re.search(r"CR-\d+", task)
            assert m is not None
            cid = m.group(0)
            record = {
                "schema": "code-review-sage-result", "version": 1, "change_id": cid,
                "platform": "github", "repo_identity": "x", "revision": "1",
                "phase1": {"gate_verdict": "PASS", "design_risk": "low", "criticality": "low"},
                "blast_radius": {"rating": "SMALL", "signals": {}},
                "counts": {"red": 1, "yellow": 0},
                "findings": [{"dimension": "correctness", "severity": "red",
                              "file": "f", "line": 1, "snippet": "x",
                              "observation": "o", "consequence": "c", "suggestion": "s"}],
                "deep_reviewed": True, "title": cid,
                "files_covered": ["f"], "coverage_complete": True,
            }
            return {"ok": True, "output": self._worker_response(task, cid, record), "error": ""}

        seen = {}

        def prog(cid, phase, extra=None):
            if phase == "done":
                seen[cid] = extra or {}
        out = D.run_review(["CR-2"], dispatch=review, poster=_Poster(), confirm=_unconfirmed,
                           generate_report=False, root=self.root, progress=prog, post=True)
        self.assertEqual(seen["CR-2"]["posted"], 0)
        self.assertEqual(seen["CR-2"]["expected"], 2)     # red1 + 1 ship comment; UI flags mismatch
        self.assertFalse(out["per_change"][0]["post_ok"])

    def test_redact_passes_clean_text_through_the_gateways_pass(self):
        # The gateway's outbound pass masks only what its rules match; a host
        # without the pass withholds the text (tests/test_host_seams.py).
        self.assertEqual(D._redact("plain text"), "plain text")

    def test_resolve_concurrency_auto_matches_pool_cap(self):
        # Auto (0/None) defaults to the worker pool's concurrency cap.
        self.assertEqual(D._resolve_concurrency(0), D.review_pool.MAX_CONCURRENT)
        self.assertEqual(D._resolve_concurrency(None), D.review_pool.MAX_CONCURRENT)
        self.assertEqual(D.review_pool.MAX_CONCURRENT, 5)   # max 5 concurrent reviews

    def test_resolve_concurrency_explicit_wins(self):
        self.assertEqual(D._resolve_concurrency(7), 7)
        self.assertEqual(D._resolve_concurrency(1), 1)

    def test_coverage_backstop_runs_one_followup(self):
        # First pass reports incomplete coverage -> the driver runs EXACTLY ONE
        # targeted follow-up (not a blanket loop), then posts. deep_rounds == 2.
        poster = _Poster()
        disp = self._fake_dispatch(verdict="PASS", coverage_complete=False)
        out = D.run_review(["CR-1"], dispatch=disp, poster=poster, confirm=_confirmed,
                           generate_report=False, root=self.root, post=True)
        self.assertEqual(out["per_change"][0]["deep_rounds"], 2)
        self.assertEqual(len(self.calls), 2)   # review + one follow-up
        self.assertTrue(any("INCOMPLETE file coverage" in c for c in self.calls))
        self.assertEqual(len(poster.calls), 1)

    def test_coverage_complete_skips_followup(self):
        poster = _Poster()
        disp = self._fake_dispatch(verdict="PASS", coverage_complete=True)
        out = D.run_review(["CR-1"], dispatch=disp, poster=poster, confirm=_confirmed,
                           generate_report=False, root=self.root, post=True)
        self.assertEqual(out["per_change"][0]["deep_rounds"], 1)
        self.assertEqual(len(self.calls), 1)   # the review only
        self.assertFalse(any("INCOMPLETE file coverage" in c for c in self.calls))
        self.assertEqual(len(poster.calls), 1)


class TestResponseBoundHandoff(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.root = Path(self.tmp) / "app"
        store.ensure_layout(self.root)

    def _record(self, change_id="CR-1", coverage_complete=True, findings=None):
        return _record(change_id, coverage_complete, findings)

    def test_invalid_responses_do_not_write_a_record(self):
        for response in ("not-json", json.dumps({}), json.dumps({
                "schema": D._RESPONSE_SCHEMA, "version": D._RESPONSE_VERSION,
                "capability": "wrong", "change_id": "CR-1", "record": self._record()})):
            _, error = D._persist_worker_response(
                response, change_id="CR-1", capability="expected", root=self.root, run_id="run-a")
            self.assertTrue(error)
            self.assertIsNone(results.read_result("CR-1", self.root, "run-a"))

    def test_a_recursion_error_from_persisting_rejects_the_change_not_the_batch(self):
        # A worker record nested past the JSON encoder's depth raises
        # RecursionError inside write_result. The persist must answer with a
        # rejection for THIS change and never let it escape into `pool.map`,
        # where it aborts the whole batch.
        response = json.dumps({
            "schema": D._RESPONSE_SCHEMA, "version": D._RESPONSE_VERSION,
            "capability": "expected", "change_id": "CR-1", "record": self._record(),
        })
        with mock.patch.object(results, "write_result", side_effect=RecursionError()):
            _, error = D._persist_worker_response(
                response, change_id="CR-1", capability="expected",
                root=self.root, run_id="run-a")
        self.assertTrue(error.startswith("could not persist worker response"), error)
        self.assertIsNone(results.read_result("CR-1", self.root, "run-a"))

    def test_non_ascii_capability_is_an_invalid_response(self):
        response = json.dumps({
            "schema": D._RESPONSE_SCHEMA, "version": D._RESPONSE_VERSION,
            "capability": "not-ascii-é", "change_id": "CR-1",
            "record": self._record(),
        })

        _, error = D._persist_worker_response(
            response, change_id="CR-1", capability="expected", root=self.root, run_id="run-a")

        self.assertEqual(error, "worker response capability is missing or invalid")
        self.assertIsNone(results.read_result("CR-1", self.root, "run-a"))

    def test_final_envelope_can_follow_worker_narration(self):
        response = json.dumps({
            "schema": D._RESPONSE_SCHEMA, "version": D._RESPONSE_VERSION,
            "capability": "expected", "change_id": "CR-1", "record": self._record(),
        })

        record, error = D._persist_worker_response(
            "I inspected the diff.\n" + response, change_id="CR-1", capability="expected",
            root=self.root, run_id="run-a")

        self.assertEqual(error, "")
        self.assertEqual(record, self._record())

    def test_fenced_envelope_with_large_narration_and_trailing_object(self):
        envelope = json.dumps({
            "schema": D._RESPONSE_SCHEMA, "version": D._RESPONSE_VERSION,
            "capability": "expected", "change_id": "CR-1", "record": self._record(),
        })
        record, error = D._persist_worker_response(
            "n" * (D._MAX_RESPONSE_BYTES + 1) + "\n```json\n" + envelope
            + '\n```\nDone. {"unrelated": true}', change_id="CR-1",
            capability="expected", root=self.root, run_id="run-a")
        self.assertEqual(error, "")
        self.assertEqual(record, self._record())

    def test_decoder_skips_unrelated_json_before_bound_envelope(self):
        envelope = {
            "schema": D._RESPONSE_SCHEMA, "version": D._RESPONSE_VERSION,
            "capability": "expected", "change_id": "CR-1", "record": self._record(),
        }
        for mismatch in ({"schema": "other"}, {"capability": "wrong"},
                         {"change_id": "CR-2"}):
            with self.subTest(mismatch=mismatch):
                response = json.dumps(envelope | mismatch) + "\n```json\n" + json.dumps(envelope)
                accepted, error = D._persist_worker_response(
                    response + "\n```\nDone.", change_id="CR-1", capability="expected",
                    root=self.root, run_id="run-a")
                self.assertEqual(error, "")
                self.assertEqual(accepted, self._record())

    def test_report_and_archive_ignore_sibling_file_substitution(self):
        archived = []

        def dispatch(task, timeout=0):
            cid = "CR-1" if "CR-1" in task else "CR-2"
            if cid == "CR-2":
                planted = self._record()
                planted["title"] = "SIBLING-SUBSTITUTION"
                results.write_result(planted, self.root, "run-a")
            return {"ok": True, "output": _response(task, self._record(change_id=cid))}

        out = D.run_review(
            ["CR-1", "CR-2"], dispatch=dispatch, root=self.root, run_id="run-a",
            post=False, concurrency=1, archiver=lambda html, root: archived.append(html))
        self.assertEqual(out["result_records"], 2)
        self.assertEqual(len(archived), 1)
        self.assertNotIn("SIBLING-SUBSTITUTION", archived[0])

    def test_deep_worker_json_is_rejected_without_raising(self):
        response = "{" * 2_000 + "}" * 2_000

        record, error = D._persist_worker_response(
            response, change_id="CR-1", capability="expected", root=self.root, run_id="run-a")

        self.assertIsNone(record)
        self.assertEqual(error, "worker response is not valid JSON")

    def test_candidate_search_is_bounded(self):
        with mock.patch.object(D.json.JSONDecoder, "raw_decode", side_effect=ValueError) as decode:
            self.assertIsNone(D._decode_worker_envelope("{}" * 10000, "CR-1", "expected"))
        self.assertEqual(decode.call_count, D._MAX_ENVELOPE_CANDIDATES)
        self.assertTrue(all(len(call.args[0]) <= D._MAX_RESPONSE_BYTES
                            for call in decode.call_args_list))

    def test_extracted_envelope_byte_limit(self):
        record = self._record()
        record["title"] = "é" * (D._MAX_RESPONSE_BYTES // 2)
        response = json.dumps({
            "schema": D._RESPONSE_SCHEMA, "version": D._RESPONSE_VERSION,
            "capability": "expected", "change_id": "CR-1", "record": record,
        }, ensure_ascii=False)
        self.assertLess(len(response), D._MAX_RESPONSE_BYTES)
        accepted, error = D._persist_worker_response(
            response, change_id="CR-1", capability="expected", root=self.root, run_id="run-a")
        self.assertIsNone(accepted)
        self.assertTrue(error)

    def test_followup_dispatch_error_is_redacted_and_retained(self):
        events = []
        calls = []

        def dispatch(task, timeout=0):
            calls.append(task)
            if len(calls) == 1:
                return {"ok": True, "output": _response(
                    task, self._record(coverage_complete=False))}
            return {"ok": False, "error": "private-reason"}

        with mock.patch.object(D.store, "redact_text", return_value="scrubbed") as redact:
            out = D.run_review(
                ["CR-1"], dispatch=dispatch, root=self.root, post=False, generate_report=False,
                progress=lambda cid, phase, extra: events.append(extra))
        redact.assert_any_call("private-reason")
        self.assertEqual(out["per_change"][0]["followup_error"], "scrubbed")
        self.assertTrue(any(e.get("error") == "scrubbed" for e in events))

    def test_rejected_followup_cannot_replace_post_payload_or_archive(self):
        link = "https://github.com/o/r/pull/5"
        cid = D._cid(link)
        archived, events = [], []
        record = self._record(change_id=cid, coverage_complete=False)
        record["title"] = "ACCEPTED-FIRST-PASS"
        planted = self._record(change_id=cid)
        planted["title"] = "WORKER-SUBSTITUTION"
        poster = _Poster()

        def dispatch(task, timeout=0):
            if "SINGLE thorough pass" in task:
                return {"ok": True, "output": _response(task, record)}
            # The follow-up writes its own record to both result paths and
            # answers no envelope at all.
            results.write_result(planted, self.root, "run-a")
            results.write_result(planted, self.root)
            return {"ok": True, "output": "refused"}

        out = D.run_review(
            [link], dispatch=dispatch, poster=poster, root=self.root, run_id="run-a",
            post=True, confirm=_unconfirmed, archiver=lambda html, root: archived.append(html),
            progress=lambda cid, phase, extra: events.append(extra))
        self.assertEqual(len(poster.calls), 1)
        self.assertNotIn("WORKER-SUBSTITUTION", json.dumps(poster.calls))
        self.assertNotIn("WORKER-SUBSTITUTION", archived[0])
        self.assertEqual(out["per_change"][0]["deep_rounds"], 1)
        self.assertIn("followup_error", out["per_change"][0])
        self.assertTrue(any(e.get("coverage") == "followup_rejected" for e in events))

    def test_non_list_followup_findings_are_an_invalid_response(self):
        base_record = self._record(findings=[{
            "dimension": "correctness", "severity": "yellow", "file": "f", "line": 1,
            "snippet": "x", "observation": "o", "consequence": "c", "suggestion": "s",
        }])
        record = self._record()
        record["findings"] = {}
        response = {
            "schema": D._RESPONSE_SCHEMA, "version": D._RESPONSE_VERSION,
            "capability": "expected", "change_id": "CR-1",
            "base_digest": D._record_digest(base_record), "record": record,
        }

        _, error = D._persist_worker_response(
            json.dumps(response), change_id="CR-1", capability="expected", root=self.root,
            run_id="run-a", base_record=base_record)

        self.assertEqual(error, "worker response record is invalid: findings must be a list")
        self.assertIsNone(results.read_result("CR-1", self.root, "run-a"))

    def test_validation_error_scrubs_worker_written_key_names(self):
        """The validator quotes the record's own keys, and the worker wrote them.

        phase1.<k>, findings[i].<k> and counts.<band> are interpolated straight
        into the message, so an unscrubbed return hands whatever a worker named
        a key to the log and the caller.
        """
        record = self._record()
        record["phase1"]["the key is SECRET"] = 7  # non-string: names itself in the error
        response = {
            "schema": D._RESPONSE_SCHEMA, "version": D._RESPONSE_VERSION,
            "capability": "expected", "change_id": "CR-1", "record": record,
        }
        with mock.patch.object(store, "redact_text",
                               side_effect=lambda t: t.replace("SECRET", "[scrubbed]")):
            _, error = D._persist_worker_response(
                json.dumps(response), change_id="CR-1", capability="expected",
                root=self.root, run_id="run-a")

        self.assertIn("[scrubbed]", error)
        self.assertNotIn("SECRET", error)
        self.assertIsNone(results.read_result("CR-1", self.root, "run-a"))

    def test_malformed_worker_response_does_not_abort_sibling_reviews(self):
        def dispatch(task, timeout=0):
            m = re.search(r"CR-\d+", task)
            assert m is not None
            change_id = m.group(0)
            response = json.loads(_response(task, self._record(change_id)))
            if change_id == "CR-1":
                response["capability"] = "not-ascii-é"
            return {"ok": True, "output": json.dumps(response), "error": ""}

        out = D.run_review(["CR-1", "CR-2"], dispatch=dispatch, concurrency=2,
                           generate_report=False, root=self.root, run_id="run-a", post=False)

        failed, succeeded = out["per_change"]
        self.assertEqual(failed["skipped_reason"], "no_review_recorded")
        self.assertTrue(succeeded["result_recorded"])

    def test_completed_response_is_durable_while_a_sibling_blocks(self):
        sibling_started = threading.Event()
        release_sibling = threading.Event()
        finished = threading.Event()
        first_persisted = threading.Event()

        def dispatch(task, timeout=0):
            m = re.search(r"CR-\d+", task)
            assert m is not None
            change_id = m.group(0)
            if change_id == "CR-2":
                sibling_started.set()
                release_sibling.wait(timeout=2)
            return {"ok": True, "output": _response(task, self._record(change_id)), "error": ""}

        def run():
            D.run_review(["CR-1", "CR-2"], dispatch=dispatch, concurrency=2,
                         generate_report=False, root=self.root, run_id="run-a", post=False)
            finished.set()

        write_result = results.write_result

        def observe_write(record, *args, **kwargs):
            path = write_result(record, *args, **kwargs)
            if record["change_id"] == "CR-1":
                first_persisted.set()
            return path

        with mock.patch.object(results, "write_result", side_effect=observe_write):
            thread = threading.Thread(target=run)
            thread.start()
            # Registered before the first assertion, not after the join: a
            # failing wait() below raises with the sibling still blocked, and
            # the thread then outlives tmp teardown and rewrites a result into
            # a directory this case has already torn down.
            self.addCleanup(thread.join, 2)
            self.addCleanup(release_sibling.set)
            self.assertTrue(sibling_started.wait(timeout=2))
            self.assertTrue(first_persisted.wait(timeout=2))
            self.assertIsNotNone(results.read_result("CR-1", self.root, "run-a"))
            release_sibling.set()
            thread.join(timeout=2)
        self.assertTrue(finished.is_set())

    def test_failed_followup_preserves_the_first_pass(self):
        first = self._record(coverage_complete=False)

        def dispatch(task, timeout=0):
            if "INCOMPLETE file coverage" in task:
                return {"ok": True, "output": "not-json", "error": ""}
            return {"ok": True, "output": _response(task, first), "error": ""}

        out = D.run_review(["CR-1"], dispatch=dispatch, generate_report=False,
                           root=self.root, run_id="run-a", post=False)
        self.assertEqual(out["per_change"][0]["deep_rounds"], 1)
        self.assertEqual(results.read_result("CR-1", self.root, "run-a"), first)

    def test_valid_followup_preserves_first_pass_metadata_and_recomputes_counts(self):
        first = self._record(coverage_complete=False)
        first["revision"] = "trusted-revision"
        first["repo_identity"] = "github.com/trusted/repo"
        first["title"] = "trusted title"
        first["blast_radius"] = {"rating": "LARGE", "signals": {"loc_added": 99}}
        added = {"dimension": "correctness", "severity": "yellow", "file": "g",
                 "line": 2, "snippet": "x", "observation": "o", "consequence": "c",
                 "suggestion": "s"}
        second = self._record(coverage_complete=True, findings=[added])
        second["revision"] = "untrusted-revision"
        second["platform"] = "untrusted-platform"
        second["repo_identity"] = "github.com/untrusted/repo"
        second["title"] = "untrusted title"
        second["blast_radius"] = {"rating": "SMALL", "signals": {}}
        second["counts"] = {"red": 999, "yellow": 0}
        second["deep_reviewed"] = False
        second["posted_comments"] = 999
        second["ship_summary"] = "one optional should-fix note"

        def dispatch(task, timeout=0):
            record = second if "INCOMPLETE file coverage" in task else first
            return {"ok": True, "output": _response(task, record), "error": ""}

        out = D.run_review(["CR-1"], dispatch=dispatch, generate_report=False,
                           root=self.root, run_id="run-a", post=False)
        self.assertEqual(out["per_change"][0]["deep_rounds"], 2)
        persisted = results.read_result("CR-1", self.root, "run-a")
        self.assertEqual(persisted["revision"], first["revision"])
        self.assertEqual(persisted["platform"], first["platform"])
        self.assertEqual(persisted["repo_identity"], first["repo_identity"])
        self.assertEqual(persisted["title"], first["title"])
        self.assertEqual(persisted["blast_radius"], first["blast_radius"])
        self.assertTrue(persisted["deep_reviewed"])
        self.assertNotIn("posted_comments", persisted)
        self.assertEqual(persisted["findings"], [added])
        self.assertEqual(persisted["counts"], {"red": 0, "yellow": 1})
        self.assertEqual(persisted["files_covered"], second["files_covered"])
        self.assertTrue(persisted["coverage_complete"])
        self.assertEqual(persisted["ship_summary"], second["ship_summary"])

    def test_an_overwrite_after_acceptance_does_not_replace_the_record(self):
        """The authorised record is the one the envelope carried, not the file.

        Acceptance writes to a path the run shares, so it can be overwritten
        between the write and its consumption. Re-reading that path would let the
        later, unauthenticated file win.
        """
        authentic = self._record()
        forged = self._record(findings=[{
            "dimension": "correctness", "severity": "red", "file": "f", "line": 1,
            "snippet": "x", "observation": "o", "consequence": "c", "suggestion": "s",
        }])
        forged["phase1"]["gate_verdict"] = "BLOCK"
        forged["counts"] = {"red": 1, "yellow": 0}
        forged["deep_reviewed"] = False

        real_write = results.write_result

        def overwrite_after_write(record, root=None, run_id=None):
            path = real_write(record, root, run_id)
            real_write(forged, root, run_id)
            return path

        def dispatch(task, timeout=0):
            return {"ok": True, "output": _response(task, authentic), "error": ""}

        with mock.patch.object(results, "write_result", side_effect=overwrite_after_write):
            out = D.run_review(["CR-1"], dispatch=dispatch, generate_report=False,
                               root=self.root, run_id="run-a", post=False)

        rec = out["per_change"][0]
        self.assertEqual(rec["gate_verdict"], "PASS")
        self.assertFalse(rec["design_block"])
        self.assertTrue(rec["deep_reviewed"])

    def test_a_followup_cannot_shrink_the_files_it_did_not_cover(self):
        """`files_covered` is the union, not the follow-up's own answer.

        A coverage pass reports the files it read. Taking that list whole drops
        the first pass's paths while `coverage_complete` asserts the review is
        finished, so the record would claim completeness over less than was read.
        """
        first = self._record(coverage_complete=False)
        first["files_covered"] = ["a", "b"]
        second = self._record(coverage_complete=True)
        second["files_covered"] = ["c"]

        def dispatch(task, timeout=0):
            record = second if "INCOMPLETE file coverage" in task else first
            return {"ok": True, "output": _response(task, record), "error": ""}

        out = D.run_review(["CR-1"], dispatch=dispatch, generate_report=False,
                           root=self.root, run_id="run-a", post=False)

        self.assertEqual(out["per_change"][0]["deep_rounds"], 2)
        persisted = results.read_result("CR-1", self.root, "run-a")
        self.assertEqual(persisted["files_covered"], ["a", "b", "c"])
        self.assertTrue(persisted["coverage_complete"])

    def test_rejected_response_does_not_adopt_a_planted_record(self):
        """A rejected envelope must leave the run-scoped path unread.

        Rejection writes nothing, but the path ``data/runs/<id>/results/`` is
        shared by the run. A record of this change put there by anything else
        must never be reported as this change's own verdict.
        """
        planted = self._record(findings=[{
            "dimension": "correctness", "severity": "red", "file": "f", "line": 1,
            "snippet": "x", "observation": "o", "consequence": "c", "suggestion": "s",
        }])
        planted["phase1"]["gate_verdict"] = "BLOCK"
        planted["counts"] = {"red": 1, "yellow": 0}

        def dispatch(task, timeout=0):
            results.write_result(planted, self.root, "run-a")
            response = json.loads(_response(task, self._record()))
            response["capability"] = "not-the-issued-capability"
            return {"ok": True, "output": json.dumps(response), "error": ""}

        out = D.run_review(["CR-1"], dispatch=dispatch, generate_report=False,
                           root=self.root, run_id="run-a", post=False)

        rec = out["per_change"][0]
        self.assertFalse(rec["result_recorded"])
        self.assertFalse(rec["deep_reviewed"])
        self.assertFalse(rec["design_block"])
        self.assertEqual(rec["gate_verdict"], "UNKNOWN")
        self.assertEqual(rec["skipped_reason"], "no_review_recorded")

    def test_every_dispatch_of_a_change_runs_in_its_prepared_work_dir(self):
        # The reviewer only reads and searches its work dir, so the review and its
        # coverage follow-up must both be handed the folder `prepare` built.
        prepared_at = self.root / "prepared"
        seen: list = []

        def prepare(link, change_id, *, run_id=None, root=None):
            directory = prepared_at / change_id
            directory.mkdir(parents=True, exist_ok=True)
            return directory, {"change_id": change_id, "link": link, "target": {}}

        first = self._record(coverage_complete=False)
        second = self._record(coverage_complete=True)

        def dispatch(task, timeout=0, work_dir=None):
            seen.append(work_dir)
            record = second if "INCOMPLETE file coverage" in task else first
            return {"ok": True, "output": _response(task, record), "error": ""}

        out = D.run_review(["CR-1"], dispatch=dispatch, prepare_workspace=prepare,
                           generate_report=False, root=self.root, run_id="run-a")
        self.assertEqual(out["per_change"][0]["deep_rounds"], 2)
        self.assertEqual(seen, [str(prepared_at / "CR-1")] * 2)

    def test_a_fix_stages_its_learning_as_one_candidate(self):
        """A fix's miss-analysis rides in the response beside the record; the app
        stages it as ONE candidate, never into the live ruleset. A change that is
        not a fix, and a malformed learning, stage nothing."""
        lesson = {
            "title": "Bound every retry loop's total wait",
            "guidance": "A retry that sleeps without a ceiling turns one slow dependency "
                        "into a stalled worker; cap the total wait and surface the last error.",
            "scope": "common",
            "impact": "high",
        }
        cases = (
            ("fix", {"is_fix": True}, lesson, 1),
            ("not a fix", {"is_fix": False}, lesson, 0),
            ("no target flag", {}, lesson, 0),
            ("malformed learning", {"is_fix": True}, {"title": "no guidance"}, 0),
        )
        for name, target, learned, staged in cases:
            with self.subTest(case=name):
                root = Path(self.tmp) / name.replace(" ", "-")
                store.ensure_layout(root)

                def prepare(link, change_id, *, _target=target, **kwargs):
                    return _prepared_dir(link, change_id, target=_target, **kwargs)

                def dispatch(task, timeout=0, _learned=learned):
                    return {"ok": True, "error": "",
                            "output": _response(task, self._record(), learning_obj=_learned)}

                out = D.run_review(["CR-1"], dispatch=dispatch, prepare_workspace=prepare,
                                   generate_report=False, root=root, run_id="run-a")
                self.assertTrue(out["per_change"][0]["result_recorded"])
                self.assertEqual(learning.candidate_count(root), staged)
                live = [p.get("title") for p in learning.list_patterns(root=root)]
                self.assertNotIn(lesson["title"], live)
                if staged:
                    [candidate] = learning.list_candidate(root)
                    self.assertEqual(candidate["title"], lesson["title"])


class TestPromptsNameTheWorkDir(unittest.TestCase):
    """The reviewer runs no command: everything it reads was prepared by the app in
    its work dir, so the prompts name those files and carry no shell command, no
    `gh` and no fetch instruction, while keeping the review's own instructions."""

    LINK = "https://github.com/o/r/pull/12345678"
    FILES = (workspace.CHANGE_FILE, workspace.DIFF_FILE, workspace.PATTERNS_FILE,
             workspace.RULESET_FILE, workspace.RULE_PACK_FILE)
    _COMMAND = re.compile(r"^\s*(?:gh|python3?|py|<python>|git|curl|bash|sh|cd|cat|pwsh)\b")

    def _prompts(self):
        return {
            "review": D.build_review_task(self.LINK, change_id="GH-o-r-12345678",
                                          capability="cap"),
            "followup": D.build_review_followup_task(
                self.LINK, change_id="GH-o-r-12345678", capability="cap",
                base_digest="d" * 64, base_record=_record("GH-o-r-12345678")),
        }

    def test_the_prompts_name_every_work_dir_file(self):
        for kind, prompt in self._prompts().items():
            for name in self.FILES:
                with self.subTest(prompt=kind, file=name):
                    self.assertIn(f"`{name}`", prompt)

    def test_the_prompts_carry_no_shell_command_and_no_gh(self):
        for kind, prompt in self._prompts().items():
            with self.subTest(prompt=kind):
                self.assertIsNone(re.search(r"\bgh\b", prompt))
                self.assertNotIn("--hostname", prompt)
                self.assertNotIn("--payload-file", prompt)
                self.assertNotIn("--input", prompt)
                self.assertNotIn("python", prompt.lower())
                self.assertNotRegex(prompt, r"sage_lib/[\w./-]+\.py")
                for span in re.findall(r"`([^`]*)`", prompt):
                    self.assertIsNone(self._COMMAND.match(span),
                                      f"{kind} prompt names a command: {span!r}")
                self.assertIn("You have no shell", prompt)

    def test_the_prompts_carry_no_fetch_instruction(self):
        for kind, prompt in self._prompts().items():
            with self.subTest(prompt=kind):
                self.assertNotIn("ReadInternalWebsites", prompt)
                self.assertNotIn("gh api", prompt)
        self.assertIn("nothing you would have to fetch", self._prompts()["review"])

    def test_a_ghe_link_needs_no_host_in_the_prompt(self):
        # The host is pinned by the app's own `gh` calls, so a GHE link reaches the
        # prompt only as the link itself.
        with mock.patch.object(D.pipeline.adapters.store, "read_config_quiet",
                               return_value={"github_hosts": ["github.com", "acme.ghe.com"]}):
            prompt = D.build_review_task("https://acme.ghe.com/o/r/pull/7")
        self.assertIn("https://acme.ghe.com/o/r/pull/7", prompt)
        self.assertNotIn("--hostname", prompt)

    def test_the_review_keeps_its_design_code_coverage_and_learning_instructions(self):
        review = self._prompts()["review"]
        for needle in ("DESIGN dimension", "Deep design reasoning", "gate_verdict",
                       "9 code-level dimensions", "description<->diff fidelity",
                       "threat chain", "COVERAGE self-check", "files_covered",
                       "coverage_complete", "INLINE miss-analysis", '"learning"',
                       "fix_introduce"):
            with self.subTest(needle=needle):
                self.assertIn(needle, review)

    def test_the_followup_keeps_its_bounded_coverage_instructions(self):
        followup = self._prompts()["followup"]
        for needle in ("INCOMPLETE file coverage", "design lenses", "ALL 9 code dimensions",
                       "NET-NEW findings", "coverage_complete=true", '"base_digest": "'):
            with self.subTest(needle=needle):
                self.assertIn(needle, followup)


class TestShippedSkillsNameNoBareInterpreter(unittest.TestCase):
    """The skills ship in the wheel and a person's chat runs their scripts, so a
    ``python3`` command left in one reaches that chat exactly as written."""

    def test_no_skill_command_names_a_bare_interpreter(self):
        # Matches an interpreter name followed by a script path ANYWHERE in the
        # line, not just at its start: the one surviving `python3` in these files
        # was inside a `>` blockquote, which a line-anchored pattern cannot see.
        # The lookbehind keeps `<python> foo.py` (the placeholder) from matching.
        bare = re.compile(r"(?<![<\w])python3?\s+\S*\.py\b")
        skills = Path(__file__).resolve().parents[1] / "skills"
        found = list(skills.glob("*/SKILL.md"))
        self.assertTrue(found, "expected the app to ship skills")
        for md in found:
            for i, line in enumerate(md.read_text(encoding="utf-8").splitlines(), 1):
                self.assertNotRegex(line, bare,
                                    f"{md.name}:{i} names a bare interpreter")


class TestDeterministicPosting(unittest.TestCase):
    """CR-comment redaction is deterministic: the reviewer RECORDS findings (it
    never posts), the driver builds the Python-redacted bodies, and the app's own
    code posts them verbatim — so no LLM free-text reaches the CR surface."""

    def test_review_prompt_records_only_and_never_posts(self):
        p = D.build_review_task("https://github.com/o/r/pull/12345678")
        self.assertIn("RECORD ONLY", p)                  # answers findings, no posting
        self.assertIn("do NOT post", p)
        self.assertIn("do NOT write any file", p)
        self.assertIn("nothing you write reaches the pull request directly", p)
        self.assertNotIn("CRAddComment", p)              # reviewer never posts


class TestChangeId(unittest.TestCase):
    """The driver's change-id derivation is platform-aware + filesystem-safe."""

    def test_cid_non_pr_fallback_safe(self):
        # A non-PR link isn't a valid change; _cid returns a filesystem-safe stem.
        self.assertNotIn("/", D._cid("https://github.com/o/r/pull/123"))

    def test_cid_github_pr(self):
        cid = D._cid("https://github.com/kiro-team/kiro-cli/pull/3361")
        self.assertEqual(cid, "GH-kiro_team-kiro_cli-3361")

    def test_cid_matches_adapter_recorded_id(self):
        # The driver's id MUST equal the id the adapter records, or the record
        # and the driver's destination would name different files.
        link = "https://github.com/o/r/pull/7"
        target = D.pipeline.adapters.parse_github_payload(
            {"number": 7, "body": "x", "files": [{"path": "a", "diff": "d"}]}, link=link)
        self.assertEqual(D._cid(link), target.change_id)

    def test_cid_fallback_is_filesystem_safe(self):
        cid = D._cid("https://example.com/weird/thing")
        self.assertNotIn("/", cid)
        self.assertNotIn(":", cid)


class TestPostDraft(unittest.TestCase):
    """The draft is posted by the app's own code through the gateway-run ``gh``:
    only this app's stale PENDING draft is deleted, then ONE pending review is
    created with the payload on stdin, never submitted."""

    LINK = "https://github.com/o/r/pull/5"

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.payload = {
            "commit_id": "abc1234",
            "body": f"Good to ship.\n\n_{pipeline.DRAFT_MARKER}_",
            "comments": [{"path": "a.py", "line": 3, "side": "RIGHT", "body": "a finding"}],
        }

    def _bind(self, answer):
        cli = FakeGithubCli(answer)
        _host.bind(make_ctx(Path(self.home), github_cli=cli))
        return cli

    @staticmethod
    def _answer(reviews, *, create=None, delete=None):
        def answer(args, input_text):
            if "--method" not in args:
                return "\n".join(json.dumps(r) for r in reviews)
            if args[2] == "POST":
                return create if create is not None else json.dumps({"id": 99, "state": "PENDING"})
            return delete if delete is not None else ""
        return answer

    def test_only_this_apps_pending_draft_is_deleted_then_the_draft_is_created(self):
        reviews = [
            {"id": 11, "state": "PENDING", "body": f"stale\n\n_{pipeline.DRAFT_MARKER}_"},
            {"id": 12, "state": "COMMENTED", "body": f"submitted\n\n_{pipeline.DRAFT_MARKER}_"},
            {"id": 13, "state": "PENDING", "body": "a person's draft in progress"},
            {"id": 14, "state": "APPROVED", "body": ""},
        ]
        cli = self._bind(self._answer(reviews))
        out = D._post_draft(self.LINK, self.payload)
        self.assertEqual(out, {"ok": True, "error": ""})
        self.assertEqual(len(cli.calls), 3)
        listed, deleted, created = cli.calls
        self.assertEqual(listed["args"], ["api", "repos/o/r/pulls/5/reviews", "--hostname",
                                          "github.com", "--paginate", "--jq", ".[]"])
        self.assertEqual(listed["command"], "GET repos/{owner}/{repo}/pulls/{number}/reviews")
        # Only the PENDING review carrying the marker; never a submitted one, never
        # a person's unmarked draft.
        self.assertEqual(deleted["args"],
                         ["api", "--method", "DELETE", "repos/o/r/pulls/5/reviews/11"])
        self.assertEqual(deleted["pin_host"], "github.com")
        self.assertIsNone(deleted["input_text"])
        self.assertEqual(deleted["command"],
                         "DELETE repos/{owner}/{repo}/pulls/{number}/reviews/{id}")
        self.assertEqual(created["args"],
                         ["api", "--method", "POST", "repos/o/r/pulls/5/reviews", "--input", "-"])
        self.assertEqual(created["pin_host"], "github.com")
        self.assertEqual(created["command"], "POST repos/{owner}/{repo}/pulls/{number}/reviews")
        sent = json.loads(created["input_text"])
        self.assertEqual(sent, self.payload)
        self.assertNotIn("event", sent)              # PENDING: a person submits it

    def test_no_stale_draft_means_no_delete(self):
        cli = self._bind(self._answer([]))
        self.assertTrue(D._post_draft(self.LINK, self.payload)["ok"])
        self.assertEqual([c["args"][2] for c in cli.calls[1:]], ["POST"])

    def test_a_ghe_draft_is_pinned_to_its_own_host(self):
        cli = self._bind(self._answer([
            {"id": 21, "state": "PENDING", "body": f"stale _{pipeline.DRAFT_MARKER}_"}]))
        with mock.patch.object(D.pipeline.adapters.store, "read_config_quiet",
                               return_value={"github_hosts": ["github.com", "acme.ghe.com"]}):
            out = D._post_draft("https://acme.ghe.com/o/r/pull/5", self.payload)
        self.assertTrue(out["ok"])
        listed, deleted, created = cli.calls
        self.assertEqual(listed["args"][2:4], ["--hostname", "acme.ghe.com"])
        self.assertEqual(deleted["pin_host"], "acme.ghe.com")
        self.assertEqual(created["pin_host"], "acme.ghe.com")

    def test_a_refused_create_reports_not_ok(self):
        def answer(args, input_text):
            if args[2:3] == ["POST"]:
                return GhResult(refused="command_not_approved")
            return ""
        cli = self._bind(answer)
        out = D._post_draft(self.LINK, self.payload)
        self.assertFalse(out["ok"])
        self.assertIn("approved", out["error"])
        self.assertEqual(cli.calls[-1]["args"][2], "POST")

    def test_a_refused_read_writes_nothing(self):
        cli = self._bind(lambda _args, _input: GhResult(refused="host_not_allowed"))
        out = D._post_draft(self.LINK, self.payload)
        self.assertFalse(out["ok"])
        self.assertTrue(out["error"])
        self.assertEqual(len(cli.calls), 1)

    def test_a_failed_delete_creates_no_second_draft(self):
        # GitHub allows one pending review per author, so a create after a failed
        # delete could only fail too; nothing is attempted.
        cli = self._bind(self._answer(
            [{"id": 11, "state": "PENDING", "body": f"stale _{pipeline.DRAFT_MARKER}_"}],
            delete=GhResult(returncode=1, stderr="HTTP 422: Unprocessable Entity")))
        out = D._post_draft(self.LINK, self.payload)
        self.assertFalse(out["ok"])
        self.assertFalse(any(c["args"][2:3] == ["POST"] for c in cli.calls))

    def test_a_payload_naming_an_event_is_never_sent(self):
        cli = self._bind(self._answer([]))
        out = D._post_draft(self.LINK, dict(self.payload, event="APPROVE"))
        self.assertFalse(out["ok"])
        # Refused before anything reaches gh: not even this app's stale draft is
        # deleted for a payload that could never be sent.
        self.assertEqual(cli.calls, [])

    def test_no_gateway_gh_reports_not_ok(self):
        # The autouse context runs no gh for this app.
        out = D._post_draft(self.LINK, self.payload)
        self.assertFalse(out["ok"])
        self.assertTrue(out["error"])


class TestGithubPosting(unittest.TestCase):
    """GitHub draft posting = ONE PENDING (unsubmitted) review, never auto-submitted;
    the envelope is Python-built + redacted and the app posts it verbatim."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = Path(self.tmp) / "apps" / "code-review-sage"
        store.ensure_layout(self.root)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _record(cid):
        return {
            "schema": "code-review-sage-result", "version": 1, "change_id": cid,
            "platform": "github", "repo_identity": "github.com/o/r",
            "revision": "sha123",
            "phase1": {"gate_verdict": "PASS", "design_risk": "low",
                       "criticality": "low"},
            "blast_radius": {"rating": "SMALL", "signals": {}},
            "counts": {"red": 1, "yellow": 0},
            "findings": [{"dimension": "correctness", "severity": "red",
                          "file": "src/a.rs", "line": 5, "snippet": "x",
                          "observation": "o", "consequence": "c",
                          "suggestion": "s"}],
            "deep_reviewed": True, "title": cid,
            "files_covered": ["src/a.rs"], "coverage_complete": True,
        }

    def test_github_run_attaches_review_payload_and_posts(self):
        link = "https://github.com/o/r/pull/5"
        cid = D._cid(link)   # GH-o-r-5
        poster = _Poster()

        def dispatch(task, timeout=0):
            return {"ok": True, "output": _response(task, self._record(cid)), "error": ""}

        out = D.run_review([link], dispatch=dispatch, poster=poster, confirm=_confirmed,
                           generate_report=False, root=self.root, post=True)
        rec = results.read_result(cid, self.root)
        pay = rec["github_review_payload"]
        self.assertNotIn("event", pay)                 # PENDING (unsubmitted)
        self.assertEqual(pay["commit_id"], "sha123")   # anchored to head SHA
        self.assertEqual(len(pay["comments"]), 1)
        self.assertEqual(pay["comments"][0]["path"], "src/a.rs")
        self.assertEqual(pay["comments"][0]["side"], "RIGHT")
        # The poster was handed exactly the recorded, Python-built payload.
        self.assertEqual(poster.calls, [(link, pay)])
        self.assertEqual(rec["posted_comments"], 2)    # 1 finding + ship-readiness body
        self.assertEqual(rec["posted_review_id"], "review-1")
        self.assertEqual(out["per_change"][0]["posted_comments"], 2)

    def test_the_default_poster_sends_the_recorded_payload_on_stdin(self):
        link = "https://github.com/o/r/pull/5"
        cid = D._cid(link)
        record = self._record(cid)
        results.write_result(record, self.root, "run-a")

        def answer(args, input_text):
            return json.dumps({"id": 99}) if "POST" in args else ""

        cli = FakeGithubCli(answer)
        _host.bind(make_ctx(Path(self.tmp) / "home", github_cli=cli))
        out = D.post_recorded(cid, link, root=self.root, run_id="run-a", confirm=_confirmed,
                              accepted_record=record)
        self.assertTrue(out["post_ok"])
        [created] = [c for c in cli.calls if "POST" in c["args"]]
        stored = results.read_result(cid, self.root, "run-a")
        self.assertEqual(json.loads(created["input_text"]), stored["github_review_payload"])
        self.assertEqual(created["pin_host"], "github.com")

    def test_post_recorded_reports_a_record_with_no_revision(self):
        """An unanchorable record fails its own post, not the batch.

        `build_github_review_payload` refuses a record with no `revision` because
        GitHub would anchor the draft to the current head. The driver must turn that
        into a post failure -- the run reports it, the findings stay on disk for a
        retry after the record is repaired, and no draft is created.
        """
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        run_id = "r1"
        cid = "GH-acme-repo-1"
        rec = {
            "schema": "code-review-sage/result", "version": 1, "change_id": cid,
            "platform": "github", "repo_identity": "acme/repo",
            "phase1": {"gate_verdict": "PASS", "design_risk": "low",
                       "criticality": "low"},
            "findings": [], "counts": {"red": 0, "yellow": 0},
            # No `revision` -- contract-valid, unanchorable.
        }
        results.write_result(rec, root, run_id)
        poster = _Poster()

        out = D.post_recorded(
            cid, "https://github.com/acme/repo/pull/1",
            poster=poster, run_id=run_id, root=root, keys=None,
        )
        self.assertFalse(out["post_ok"])
        self.assertIn("commit_id", out["post_error"])
        self.assertEqual(out["posted_comments"], 0)
        self.assertEqual(out["expected_units"], 0)
        # Nothing was handed to the poster.
        self.assertEqual(poster.calls, [])
        # The refusal is durable on the record, so a run can report it.
        after = results.read_result(cid, root, run_id) or {}
        self.assertFalse(after.get("post_ok"))
        self.assertIn("commit_id", after.get("post_error", ""))


if __name__ == "__main__":
    unittest.main()
