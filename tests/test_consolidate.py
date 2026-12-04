#!/usr/bin/env python3
"""Consolidation: the step that makes staged learnings actually reach reviews.

Reviews load ``learned-patterns.md`` only, so a candidate that is never merged has
no effect at all. Before this endpoint existed the app described consolidation it
could not perform, and staged learnings sat inert indefinitely.

The merge is a judgment call and runs as one tool-less turn
(``ctx.turns.run_oneshot``) whose reply is the merged ruleset; the APPLY is
deterministic. These tests pin that split — a chatty, empty, oversized or failed
turn must leave the ruleset and the staged candidates exactly as they were.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import threading
import time
import types
import unittest
import unittest.mock
from pathlib import Path
from unittest.mock import patch

from aiohttp import web
from code_review_sage.backend import _host, routes
from code_review_sage.sage_lib import learning, store

from kiro_crew.testing.synthetic_credentials import github_classic
from tests.fixtures import SYMLINKS_OK, OwnerRequest
from tests.harness import make_ctx
from tests.host_seam_fakes import FakeTurns


def _pattern(title: str) -> dict:
    return {"title": title, "scope": "common", "impact": "high",
            "guidance": f"Guidance for {title}."}


def _close_coro(coro):
    """Stand in for ``asyncio.create_task`` without leaving a live coroutine.

    The real handler passes ``_consolidate_bg(ns)`` straight to ``create_task``;
    a bare mock would never run OR close it, so the coroutine would be reported
    "never awaited" at collection. Close it and return a mock that supports
    ``add_done_callback`` -- a real task does, and the handler registers one.
    """
    coro.close()
    return unittest.mock.Mock()


class _Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old = os.environ.get("KIROCREW_HOME")
        os.environ["KIROCREW_HOME"] = self.tmp
        store.ensure_layout()
        routes._CONSOLIDATING.clear()
        routes._CONSOLIDATE_STATE.clear()
        # Several endpoint tests patch ``asyncio.create_task`` with mocks, which
        # ``_handle_consolidate`` registers in the module-global ``routes._TASKS``.
        # Those non-awaitable handles would otherwise outlive the test and break a
        # later test that ``asyncio.gather``s the registry. Snapshot and restore it
        # so each test leaves ``_TASKS`` exactly as it found it.
        _tasks_snapshot = set(routes._TASKS)
        self.addCleanup(
            lambda: (routes._TASKS.clear(), routes._TASKS.update(_tasks_snapshot)))

    def tearDown(self):
        if self._old is None:
            os.environ.pop("KIROCREW_HOME", None)
        else:
            os.environ["KIROCREW_HOME"] = self._old
        shutil.rmtree(self.tmp, ignore_errors=True)


class _FakeRequest(OwnerRequest):
    """Minimal stand-in: the handler reads only the JSON body."""

    def __init__(self, body: dict | None = None, bad: bool = False):
        super().__init__()
        self._body = body or {}
        self._bad = bad

    async def json(self):
        if self._bad:
            raise ValueError("not json")
        return self._body


def _text(resp: web.Response) -> str:
    return resp.text or ""


class TestConsolidateEndpoint(_Base):
    async def test_refuses_when_nothing_is_staged(self):
        resp = await routes._handle_consolidate(
            _FakeRequest({"namespace": "default"}))  # type: ignore[arg-type]
        self.assertEqual(resp.status, 409)
        self.assertIn("nothing to consolidate", _text(resp))

    async def test_refuses_an_invalid_namespace(self):
        # The namespace names a directory, so a traversal attempt must not reach
        # the filesystem helpers.
        resp = await routes._handle_consolidate(
            _FakeRequest({"namespace": "../../etc"}))  # type: ignore[arg-type]
        self.assertEqual(resp.status, 400)

    async def test_refuses_a_second_concurrent_merge(self):
        learning.stage_learning(_pattern("A"), "fix_introduce")
        routes._CONSOLIDATING.add("default")
        resp = await routes._handle_consolidate(
            _FakeRequest({"namespace": "default"}))  # type: ignore[arg-type]
        # Two merges could interleave writes and lose patterns.
        self.assertEqual(resp.status, 409)
        self.assertIn("already running", _text(resp))

    async def test_two_concurrent_requests_start_only_one_merge(self):
        """The guard has to claim the namespace BEFORE its first await.

        Checking membership and then awaiting the staged count left a window
        where both requests passed the guard, then both dispatched a merge
        against the same scratch path — the second overwriting or unlinking the
        first's output.
        """
        learning.stage_learning(_pattern("Pending"), "fix_introduce")
        started: list = []

        def capture_task(coro):
            """Record the dispatch and close the coroutine so it never runs.

            Returns a stand-in that supports ``add_done_callback``, because the
            dispatch keeps a strong ref to the task and registers a discard
            callback -- a real ``create_task`` never returns None.
            """
            started.append(coro)
            coro.close()
            return unittest.mock.Mock()

        with patch.object(routes.asyncio, "create_task",
                          side_effect=capture_task):
            first, second = await asyncio.gather(
                routes._handle_consolidate(_FakeRequest({})),
                routes._handle_consolidate(_FakeRequest({})),
            )

        codes = sorted([first.status, second.status])
        self.assertEqual(codes, [200, 409])
        self.assertEqual(len(started), 1)

    async def test_starts_a_merge_when_candidates_exist(self):
        learning.stage_learning(_pattern("A"), "fix_introduce")
        with patch.object(routes.asyncio, "create_task",
                          side_effect=_close_coro) as spawn:
            resp = await routes._handle_consolidate(
                _FakeRequest({"namespace": "default"}))  # type: ignore[arg-type]
            self.assertEqual(resp.status, 200)
            spawn.assert_called_once()
        self.assertIn("default", routes._CONSOLIDATING)

    async def test_a_missing_body_defaults_to_the_default_namespace(self):
        learning.stage_learning(_pattern("A"), "fix_introduce")
        with patch.object(routes.asyncio, "create_task", side_effect=_close_coro):
            resp = await routes._handle_consolidate(
                _FakeRequest(bad=True))  # type: ignore[arg-type]
        self.assertEqual(resp.status, 200)


_KEPT = (
    "# Common\n\n### Kept <!-- scope:common --> <!-- impact:high -->"
    " <!-- added:2026-01-01T00:00:00Z -->\nStill here.\n"
)


def _merged(*titles: str) -> str:
    """A merge reply in the on-disk pattern format, one block per title."""
    return "# Common learned patterns\n\n" + "".join(
        f"### {t} <!-- scope:common --> <!-- impact:high -->"
        f" <!-- added:2026-07-29T00:00:00Z -->\nGuidance for {t}.\n"
        for t in titles
    )


class TestConsolidateMerge(_Base):
    """The background half: the one-shot merge turn, and what is done with its reply.

    ``_consolidate_bg`` hands both files to ``ctx.turns.run_oneshot`` in the prompt and
    applies the reply, the merged ruleset, through ``learning.consolidate_apply``. A
    reply that is not a usable ruleset, or a turn that fails, leaves the ruleset AND
    the staged candidates exactly as they were, with the reason in the state the page
    polls.
    """

    def setUp(self):
        super().setUp()
        self.turns = FakeTurns()
        _host.bind(make_ctx(Path(self.tmp), turns=self.turns))

    def _answer(self, answer):
        self.turns.oneshot_answer = answer if callable(answer) else (lambda _prompt: answer)

    def _titles(self) -> list[str]:
        return [p["title"] for p in learning.list_patterns_for_review()]

    def _state(self) -> dict:
        return routes._CONSOLIDATE_STATE["default"]

    def _assert_unchanged(self, titles: list[str], staged: int) -> None:
        self.assertEqual(self._titles(), titles)
        self.assertEqual(learning.candidate_count(), staged)
        self.assertFalse(self._state()["running"])
        self.assertTrue(self._state()["error"])

    async def test_the_prompt_carries_both_files(self):
        learning.consolidate_apply(_KEPT)
        learning.stage_learning(_pattern("Pending lesson"), "fix_introduce")
        self._answer(_merged("Kept", "Pending lesson"))
        await routes._consolidate_bg("default")

        self.assertEqual(len(self.turns.oneshots), 1)
        call = self.turns.oneshots[0]
        self.assertEqual(call["label"], "consolidate")
        prompt = call["prompt"]
        # The current ruleset and the staged candidate, as their text, not as paths.
        self.assertIn("Still here.", prompt)
        self.assertIn("### Kept", prompt)
        self.assertIn("Pending lesson", prompt)
        self.assertIn("Guidance for Pending lesson.", prompt)
        self.assertNotIn(str(learning.common_file()), prompt)
        self.assertNotIn(str(learning.candidate_file()), prompt)
        # A merge is a one-shot turn, never a pooled review task.
        self.assertEqual(self.turns.runs, [])

    async def test_a_good_reply_is_applied(self):
        learning.stage_learning(_pattern("Old lesson"), "fix_introduce")
        self._answer(_merged("Sharpened lesson"))
        await routes._consolidate_bg("default")
        self.assertEqual(self._titles(), ["Sharpened lesson"])
        # The candidate is consumed, so the next merge does not redo this one.
        self.assertEqual(learning.candidate_count(), 0)
        self.assertFalse(self._state()["running"])
        self.assertIsNone(self._state()["error"])
        self.assertEqual(self._state()["patterns_now"], 1)

    async def test_a_fenced_reply_is_unwrapped(self):
        """The prompt asks for no fence; a model that adds one anyway still merges, and
        the fence never lands in the ruleset."""
        learning.stage_learning(_pattern("Pending"), "fix_introduce")
        self._answer("```markdown\n" + _merged("Fenced rule") + "```\n")
        await routes._consolidate_bg("default")
        self.assertEqual(self._titles(), ["Fenced rule"])
        self.assertIsNone(self._state()["error"])
        self.assertNotIn("```", learning.common_file().read_text(encoding="utf-8"))

    async def test_an_empty_reply_leaves_everything_unchanged(self):
        learning.consolidate_apply(_KEPT)
        learning.stage_learning(_pattern("Pending"), "fix_introduce")
        for reply in ("", "   \n", "```\n```"):
            with self.subTest(reply=reply):
                self._answer(reply)
                await routes._consolidate_bg("default")
                self._assert_unchanged(["Kept"], 1)
                self.assertIn("unchanged", self._state()["error"])

    async def test_a_reply_that_is_not_text_leaves_everything_unchanged(self):
        learning.consolidate_apply(_KEPT)
        learning.stage_learning(_pattern("Pending"), "fix_introduce")
        self._answer(lambda _prompt: {"reply": _merged("Not text")})
        await routes._consolidate_bg("default")
        self._assert_unchanged(["Kept"], 1)

    async def test_prose_with_no_pattern_leaves_everything_unchanged(self):
        # The dangerous shape: non-empty, so only the pattern check can refuse it, and
        # applying it would replace every rule with commentary.
        learning.consolidate_apply(_KEPT)
        learning.stage_learning(_pattern("Pending"), "fix_introduce")
        self._answer("I reviewed the candidates and found nothing worth merging.")
        await routes._consolidate_bg("default")
        self._assert_unchanged(["Kept"], 1)
        self.assertIn("no recognizable patterns", self._state()["error"])

    async def test_a_reply_over_the_size_cap_leaves_everything_unchanged(self):
        """A consolidated ruleset is a handful of short patterns; a reply larger than
        ``_MERGE_MAX_BYTES`` is not a merge result, however well it parses."""
        learning.consolidate_apply(_KEPT)
        learning.stage_learning(_pattern("Pending"), "fix_introduce")
        oversized = _merged("Huge rule") + "x" * (routes._MERGE_MAX_BYTES + 1) + "\n"
        self.assertTrue(learning.parse_patterns(oversized))
        self._answer(oversized)
        await routes._consolidate_bg("default")
        self._assert_unchanged(["Kept"], 1)
        self.assertNotIn("Huge rule", learning.common_file().read_text(encoding="utf-8"))

    async def test_a_failed_turn_leaves_everything_unchanged(self):
        learning.consolidate_apply(_KEPT)
        learning.stage_learning(_pattern("Pending"), "fix_introduce")
        self._answer(RuntimeError("turn failed"))
        await routes._consolidate_bg("default")
        self._assert_unchanged(["Kept"], 1)
        self.assertIn("turn failed", self._state()["error"])
        self.assertIn("unchanged", self._state()["error"])

    async def test_a_refused_or_timed_out_turn_is_reported_too(self):
        learning.stage_learning(_pattern("Pending"), "fix_introduce")
        for exc in (PermissionError("agent turns are not declared"), asyncio.TimeoutError()):
            with self.subTest(exc=type(exc).__name__):
                self._answer(exc)
                await routes._consolidate_bg("default")
                self._assert_unchanged([], 1)
                self.assertNotIn("default", routes._CONSOLIDATING)

    async def test_the_turns_error_text_is_redacted(self):
        """The error is rendered on the page, and a turn's message can carry what the
        model read."""
        learning.stage_learning(_pattern("Pending"), "fix_introduce")
        secret = github_classic(seed=303)
        self._answer(RuntimeError(f"the merge echoed {secret}"))
        await routes._consolidate_bg("default")
        self.assertNotIn(secret, self._state()["error"])

    async def test_only_the_snapshotted_candidates_are_cleared(self):
        # Staged before the merge: this one IS represented in the merged ruleset.
        learning.stage_learning(_pattern("Known at dispatch"), "fix_introduce")

        def answer(_prompt):
            # A concurrent review stages a NEW learning while the merge runs. The turn
            # was handed the candidates before this, so it cannot appear in the reply,
            # and must therefore not be cleared by this merge.
            learning.stage_learning(_pattern("Staged mid-merge"), "fix_introduce")
            return _merged("Known at dispatch")

        self._answer(answer)
        await routes._consolidate_bg("default")

        self.assertEqual(self._titles(), ["Known at dispatch"])
        self.assertEqual([p["title"] for p in learning.list_candidate()], ["Staged mid-merge"])
        self.assertIsNone(self._state()["error"])

    async def test_consolidating_everything_still_empties_the_candidate(self):
        # The selective clear must not leave consumed candidates behind forever.
        learning.stage_learning(_pattern("Only one"), "fix_introduce")
        self._answer(_merged("Only one"))
        await routes._consolidate_bg("default")
        self.assertEqual(learning.candidate_count(), 0)

    async def test_no_one_shot_seam_is_an_error_and_changes_nothing(self):
        learning.consolidate_apply(_KEPT)
        learning.stage_learning(_pattern("Pending"), "fix_introduce")
        from code_review_sage.sage_lib import _host as lib_host

        contexts = {
            "no ctx.turns": make_ctx(Path(self.tmp)),
            "a pool but no one-shot": make_ctx(
                Path(self.tmp), turns=types.SimpleNamespace(pool=lambda **_k: None)
            ),
            "an older gateway": make_ctx(
                Path(self.tmp), turns=self.turns, sdk_level=lib_host.REQUIRED_SDK_LEVEL - 1
            ),
        }
        for label, ctx in contexts.items():
            with self.subTest(context=label):
                _host.bind(ctx)
                await routes._consolidate_bg("default")
                self._assert_unchanged(["Kept"], 1)
                self.assertIn("one-shot", self._state()["error"])
        self.assertEqual(self.turns.oneshots, [])

    async def test_the_claim_is_released_even_when_the_merge_fails(self):
        learning.stage_learning(_pattern("A"), "fix_introduce")
        routes._CONSOLIDATING.add("default")
        with patch.object(routes.learning, "candidate_snapshot",
                          side_effect=RuntimeError("no snapshot")):
            await routes._consolidate_bg("default")
        # Otherwise the namespace could never be consolidated again this process.
        self.assertNotIn("default", routes._CONSOLIDATING)
        self.assertIn("no snapshot", self._state()["error"])
        self.assertEqual(self.turns.oneshots, [])

    async def test_the_claim_is_released_after_a_good_merge(self):
        learning.stage_learning(_pattern("A"), "fix_introduce")
        routes._CONSOLIDATING.add("default")
        self._answer(_merged("A"))
        await routes._consolidate_bg("default")
        self.assertNotIn("default", routes._CONSOLIDATING)

    @unittest.skipUnless(SYMLINKS_OK, "platform forbids unprivileged symlinks")
    async def test_a_link_planted_at_the_ruleset_is_not_read_into_the_prompt(self):
        """The prompt carries the files' text, so a ruleset replaced by a link to a
        file outside the app must not be followed into it."""
        learning.stage_learning(_pattern("Pending"), "fix_introduce")
        secret = Path(self.tmp) / "outside-secret.txt"
        secret.write_text("TOP-SECRET-OUTSIDE-THE-APP\n", encoding="utf-8")
        live = learning.common_file()
        live.parent.mkdir(parents=True, exist_ok=True)
        if live.exists() or live.is_symlink():
            live.unlink()
        live.symlink_to(secret)
        self._answer("not a ruleset")
        await routes._consolidate_bg("default")
        # Refusing the merge outright is as good as sending an empty ruleset; what
        # must never happen is the linked file's text reaching a prompt.
        for call in self.turns.oneshots:
            self.assertNotIn("TOP-SECRET-OUTSIDE-THE-APP", call["prompt"])
        self.assertTrue(self._state()["error"])
        self.assertEqual(learning.candidate_count(), 1)


class TestConsolidationPrompt(unittest.TestCase):
    def test_the_prompt_carries_both_files_inline_and_names_the_namespace(self):
        from code_review_sage.sage_lib import review_driver as D
        task = D.build_consolidation_task(
            "proj-a", "### Live rule\nlive guidance\n", "### Staged rule\nstaged guidance\n")
        for token in ("proj-a", "live guidance", "staged guidance"):
            self.assertIn(token, task)
        # The current ruleset comes before the candidates, each under its own banner.
        self.assertLess(task.index("live guidance"), task.index("staged guidance"))
        self.assertLess(task.index("CURRENT ruleset"), task.index("live guidance"))
        self.assertLess(task.index("PENDING candidates"), task.index("staged guidance"))

    def test_the_prompt_asks_for_the_merged_file_as_the_whole_reply(self):
        from code_review_sage.sage_lib import review_driver as D
        task = D.build_consolidation_task("ns", "a", "b")
        # The reply is applied verbatim, so it must be the file and nothing else.
        self.assertIn("NOTHING else", task)
        self.assertIn("no Markdown fence", task)
        self.assertIn("no tools", task)

    def test_the_prompt_forbids_dropping_rules_casually(self):
        from code_review_sage.sage_lib import review_driver as D
        task = D.build_consolidation_task("ns", "a", "b")
        # The ruleset IS the reviewer's memory; a merge that silently drops rules
        # loses lessons permanently.
        self.assertIn("Keep every current pattern", task)
        self.assertIn("code-agnostic", task)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()


class TestConcurrentStagingKeepsEveryLearning(unittest.TestCase):
    """Two reviews staging at once must not overwrite each other.

    ``stage_learning`` reads the candidate file, appends one pattern, and rewrites
    the whole file. The write is atomic; the read-modify-write is not. The lock
    around it is what makes concurrent staging additive.
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = Path(self.tmp) / "app"
        store.ensure_layout(self.root)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _pat(self, title):
        return {"title": title, "scope": "common", "impact": "high",
                "dimension": "correctness",
                "guidance": f"Guidance for {title}."}

    def test_concurrent_stagers_do_not_drop_a_learning(self):
        # Widen the read->write window so the race is deterministic, not luck.
        real_write = learning._atomic_write

        def slow_write(path, body):
            time.sleep(0.02)
            return real_write(path, body)

        titles = [f"Lesson {i}" for i in range(8)]
        errors: list[BaseException] = []

        def stage(t):
            try:
                learning.stage_learning(self._pat(t), "fix_introduce", self.root)
            except BaseException as e:       # pragma: no cover - surfaced below
                errors.append(e)

        with unittest.mock.patch.object(learning, "_atomic_write", slow_write):
            threads = [threading.Thread(target=stage, args=(t,)) for t in titles]
            for th in threads:
                th.start()
            for th in threads:
                th.join()

        self.assertEqual(errors, [])
        staged = sorted(p["title"] for p in learning.list_candidate(self.root))
        self.assertEqual(staged, sorted(titles),
                         "a concurrently staged learning was overwritten")
