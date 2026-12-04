"""The review executor: each review task is one unattended pooled turn of the reviewer.

The pool runs no runtime of its own. Every task goes to the gateway's turn pool
(``ctx.turns.pool()``) as this app's own reviewer agent, unattended, held to the
task's own work dir and to an allowlist of a read and a search, at the model and
effort the settings name, with the tool feed relayed as activity. These tests stand
the seam in (``tests/host_seam_fakes.py``) and pin what the app asks of it, and how
it words the gateway's refusal of the engine.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import threading
import unittest
from pathlib import Path

from code_review_sage.backend import _host
from code_review_sage.sage_lib import followup, review_pool, store
from tests.harness import make_ctx
from tests.host_seam_fakes import AgentTurnRefused, FakeTurns, PooledTurn


def _work_dir() -> str:
    d = store.data_dir() / "review-work" / "c1"
    d.mkdir(parents=True, exist_ok=True)
    return str(d)


def _bind(turns: FakeTurns | None = None, **overrides) -> FakeTurns:
    turns = turns or FakeTurns()
    _host.bind(make_ctx(Path(tempfile.mkdtemp()), turns=turns, **overrides))
    return turns


def _settings(**review) -> None:
    store.ensure_layout()
    path = store.data_dir() / "config.json"
    cfg = json.loads(path.read_text(encoding="utf-8"))
    cfg.setdefault("review", {}).update(review)
    path.write_text(json.dumps(cfg), encoding="utf-8")


class TestOneTaskIsOnePooledTurn(unittest.IsolatedAsyncioTestCase):
    async def test_the_task_runs_unattended_as_the_reviewer_in_its_work_dir(self) -> None:
        turns = _bind(FakeTurns(answer=lambda _t, _k: PooledTurn(reply="the envelope")))
        pool = review_pool.ReviewPool()
        work = _work_dir()
        out = await pool.send("review this", timeout=123.0, work_dir=work)
        self.assertEqual(out, "the envelope")
        [run] = turns.runs
        self.assertEqual(run["text"], "review this")
        self.assertEqual(run["agent"], review_pool.REVIEW_AGENT)
        self.assertEqual(run["label"], review_pool.REVIEW_LABEL)
        self.assertEqual(run["work_dir"], work)
        self.assertEqual(run["tools"], list(review_pool.REVIEW_TOOLS))
        self.assertIs(run["unattended"], True)
        self.assertEqual(run["timeout_secs"], 123.0)
        self.assertIs(run["keep_transcript"], False)

    async def test_the_allowlist_is_a_read_and_a_search_and_nothing_else(self) -> None:
        self.assertEqual(review_pool.REVIEW_TOOLS, ("fs_read", "grep"))
        spec = json.loads(
            (Path(review_pool.__file__).resolve().parents[1] / "agents"
             / "code-review-sage-reviewer.json").read_text(encoding="utf-8")
        )
        self.assertEqual(spec["name"], review_pool.REVIEW_AGENT)
        self.assertEqual(spec["tools"], list(review_pool.REVIEW_TOOLS))
        # An unattended task's agent approves nothing itself and keeps the user's
        # servers out.
        self.assertIs(spec["includeMcpJson"], False)
        for key in ("allowedTools", "mcpServers", "toolsSettings", "permissions", "model"):
            self.assertNotIn(key, spec)

    async def test_a_task_names_its_work_dir(self) -> None:
        _bind()
        with self.assertRaises(ValueError):
            await review_pool.ReviewPool().send("t")

    async def test_the_settings_model_and_effort_reach_the_session(self) -> None:
        turns = _bind()
        _settings(model="some-model.v1", effort="high")
        await review_pool.ReviewPool().send("t", work_dir=_work_dir())
        self.assertEqual(turns.runs[0]["model"], "some-model.v1")
        self.assertEqual(turns.runs[0]["effort"], "high")

    async def test_no_settings_leave_the_session_its_own_defaults(self) -> None:
        turns = _bind()
        await review_pool.ReviewPool().send("t", work_dir=_work_dir())
        self.assertEqual(turns.runs[0]["model"], "")
        self.assertEqual(turns.runs[0]["effort"], "")

    async def test_an_unknown_effort_is_not_passed_on(self) -> None:
        turns = _bind()
        _settings(effort="ludicrous")
        await review_pool.ReviewPool().send("t", work_dir=_work_dir())
        self.assertEqual(turns.runs[0]["effort"], "")

    async def test_the_bound_is_the_configured_width_clamped(self) -> None:
        turns = _bind()
        _settings(max_concurrent=99)
        pool = review_pool.ReviewPool()
        await pool.begin_batch()
        await pool.send("t", work_dir=_work_dir())
        self.assertEqual(turns.pools, [review_pool.MAX_CONCURRENT_CEIL])
        _settings(max_concurrent=0)
        self.assertEqual(review_pool.effective_max_concurrent(), 1)

    async def test_each_tool_reaches_the_activity_feed(self) -> None:
        turns = _bind(FakeTurns(events=["Reading change.json", "Searching change.diff"]))
        seen: list[tuple[str, int]] = []
        await review_pool.ReviewPool().send(
            "t", work_dir=_work_dir(), on_activity=lambda tool, step: seen.append((tool, step))
        )
        self.assertEqual(seen, [("Reading change.json", 1), ("Searching change.diff", 2)])
        self.assertIsNotNone(turns.runs[0]["on_event"])

    async def test_a_failing_activity_callback_never_fails_the_task(self) -> None:
        _bind(FakeTurns(events=["x"], answer=lambda _t, _k: PooledTurn(reply="ok")))

        def _boom(_tool, _step):
            raise RuntimeError("progress writer broke")

        self.assertEqual(
            await review_pool.ReviewPool().send("t", work_dir=_work_dir(), on_activity=_boom),
            "ok",
        )

    async def test_a_task_a_cap_stopped_is_a_failure(self) -> None:
        _bind(FakeTurns(answer=lambda _t, _k: PooledTurn(reply="partial", stopped="max_turns")))
        with self.assertRaisesRegex(RuntimeError, "max_turns"):
            await review_pool.ReviewPool().send("t", work_dir=_work_dir())


class TestTheEngineIsTheGatewaysToJudge(unittest.IsolatedAsyncioTestCase):
    """The gateway refuses an unattended task by the engine's positive identity."""

    async def _refused(self, reason: str) -> BaseException:
        _bind(FakeTurns(answer=lambda _t, _k: AgentTurnRefused(
            f"agent turn for app 'code-review-sage' refused: {reason}")))
        with self.assertRaises(Exception) as caught:
            await review_pool.ReviewPool().send("t", work_dir=_work_dir())
        return caught.exception

    async def test_another_engine_is_worded_as_not_supported_yet(self) -> None:
        exc = await self._refused(
            "an unattended task runs only on a harness whose permission requests are known")
        self.assertIsInstance(exc, review_pool.ReviewEngineUnsupported)
        self.assertEqual(str(exc), review_pool.ENGINE_UNSUPPORTED_MESSAGE)
        self.assertIn("not", str(exc))
        self.assertIn("agent.acp_backend", str(exc))

    async def test_kiro_cli_reading_unasked_is_worded_with_its_own_reason(self) -> None:
        exc = await self._refused(
            "the agent's fs_read, grep run without a permission request on this harness, so "
            "an unattended task could not judge them: take them out of the agent")
        self.assertIsInstance(exc, review_pool.ReviewEngineUnsupported)
        self.assertEqual(str(exc), review_pool.KIRO_CLI_UNSUPPORTED_MESSAGE)

    async def test_any_other_refusal_is_the_gateways_own(self) -> None:
        exc = await self._refused("the spawn ceiling refuses this agent")
        self.assertNotIsInstance(exc, review_pool.ReviewEngineUnsupported)
        self.assertIn("spawn ceiling", str(exc))

    async def test_the_sync_dispatch_names_the_engine_refusal(self) -> None:
        _bind(FakeTurns(answer=lambda _t, _k: AgentTurnRefused(
            "refused: an unattended task runs only on a harness whose permission requests "
            "are known")))
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, daemon=True)
        thread.start()
        try:
            dispatch = review_pool.make_sync_dispatch(loop, review_pool.ReviewPool())
            out = await asyncio.to_thread(dispatch, "t", 30.0, work_dir=_work_dir())
        finally:
            loop.call_soon_threadsafe(loop.stop)
            thread.join(timeout=10)
            loop.close()
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], review_pool.ReviewEngineUnsupported.code)
        self.assertEqual(out["error"], review_pool.ENGINE_UNSUPPORTED_MESSAGE)


class TestTheResumeIsTheGatewaysRecord(unittest.IsolatedAsyncioTestCase):
    async def test_a_kept_review_keeps_the_gateways_record_id(self) -> None:
        turns = _bind(FakeTurns(answer=lambda _t, _k: PooledTurn(
            reply="ok", resume="0123456789abcdef0123456789abcdef")))
        store.ensure_run_layout("r1")
        await review_pool.ReviewPool().send(
            "t", work_dir=_work_dir(), keep_session_key=followup.chat_key("r1", "c1"))
        self.assertIs(turns.runs[0]["keep_transcript"], True)
        desc = followup.read_resume("r1", "c1")
        self.assertIsNotNone(desc)
        self.assertEqual(desc["resume"], "0123456789abcdef0123456789abcdef")
        self.assertEqual(desc["agent"], review_pool.REVIEW_AGENT)

    async def test_no_record_id_keeps_nothing(self) -> None:
        _bind(FakeTurns(answer=lambda _t, _k: PooledTurn(reply="ok")))
        store.ensure_run_layout("r1")
        await review_pool.ReviewPool().send(
            "t", work_dir=_work_dir(), keep_session_key=followup.chat_key("r1", "c1"))
        self.assertIsNone(followup.read_resume("r1", "c1"))


class TestThePreflight(unittest.TestCase):
    def test_a_gateway_with_the_pool_is_ready(self) -> None:
        _bind()
        self.assertEqual(review_pool.runtime_preflight(), "")

    def test_a_gateway_without_it_says_what_is_missing(self) -> None:
        _host.bind(make_ctx(Path(tempfile.mkdtemp())))
        self.assertIn("unattended agent turns", review_pool.runtime_preflight())

    def test_the_reviewer_shown_is_the_apps_own(self) -> None:
        _settings(model="m-1", effort="low")
        info = review_pool.reviewer_info()
        self.assertEqual(info["agent"], review_pool.REVIEW_AGENT)
        self.assertEqual(info["model"], "m-1")
        self.assertEqual(info["effort"], "low")
        self.assertEqual(info["model_source"], "config")


class TestTheSingleton(unittest.IsolatedAsyncioTestCase):
    async def test_stats_before_and_after(self) -> None:
        await review_pool.shutdown_pool()
        self.assertEqual(review_pool.pool_stats()["busy"], 0)
        pool = review_pool.get_pool()
        self.assertIs(review_pool.get_pool(), pool)
        await review_pool.shutdown_pool()
        self.assertIsNot(review_pool.get_pool(), pool)
        await review_pool.shutdown_pool()

    async def test_a_shut_down_pool_refuses(self) -> None:
        _bind()
        pool = review_pool.ReviewPool()
        await pool.shutdown()
        with self.assertRaises(RuntimeError):
            await pool.send("t", work_dir=_work_dir())


if __name__ == "__main__":
    unittest.main()
