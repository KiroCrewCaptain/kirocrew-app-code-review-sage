"""Backend-route tests: the follow-up routes.

A finished review keeps only the gateway's resume record id (``followup.write_resume``),
and a follow-up readies the person's chat through ``ctx.chat_launch.prepare``. Opening a
follow-up must never hand back a chat that resumes nothing, so:

* the state route says whether a review is resumable and why, and whether its chat was
  already opened, read from this app's own pointer and never by asking the gateway;
* the start route refuses a deleted run, a live run, a review with no pointer and an
  offer past the gateway's record lifetime before it asks the gateway anything;
* a prepared resume answers what the page's ``createChat`` needs (the slot key, the
  agent, the folder, a title and the resume id) and marks the pointer opened;
* a chat that already exists (``key_taken``) is reopened with no resume and no folder;
* a transcript the gateway no longer keeps is a 409, and no seam or any other refusal is
  a 503: never a chat that answers without the review.
"""

import json
import os
import unittest
from pathlib import Path

from code_review_sage.backend import _host
from code_review_sage.sage_lib import followup, review_pool, store

from tests.backend_routes_helpers import (
    _load_routes_module,
)
from tests.fixtures import OwnerRequest
from tests.harness import make_ctx
from tests.host_seam_fakes import FakeChatLaunch

#: A resume record id of the gateway's shape (``PooledTurn.resume``, 32 hex).
_RID = "0123456789abcdef0123456789abcdef"
_CHANGE = "GH-o-r-42"


class _Req(OwnerRequest):
    def __init__(self, body=None, query=None):
        super().__init__()
        self._body = {} if body is None else body
        self.query = query or {}

    async def json(self):
        return self._body


class _FollowupCase(unittest.IsolatedAsyncioTestCase):
    """One finished run (``run1``) and a context whose ``ctx.chat_launch`` is a fake."""

    def setUp(self):
        # The conftest's isolated data home; the library resolves it through the bound
        # context's ``data_home``.
        self.home = Path(os.environ["KIROCREW_HOME"])
        self.mod = _load_routes_module()
        self.mod._RUNS = [{"run_id": "run1", "status": "done"}]
        store.ensure_layout()
        store.ensure_run_layout("run1")
        self.launch = FakeChatLaunch()
        self._bind(chat_launch=self.launch)

    def _bind(self, **seams):
        ctx = make_ctx(self.home, **seams)
        _host.bind(ctx)
        return ctx

    def _record(self, change=_CHANGE, agent=review_pool.REVIEW_AGENT):
        """What the review pool writes once the gateway kept the review turn."""
        self.assertTrue(followup.write_resume("run1", change, resume=_RID, agent=agent))

    def _record_expired(self, change=_CHANGE):
        """A pointer older than the gateway's record of the transcript can live."""
        path = followup.resume_path("run1", change)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"resume": _RID, "agent": review_pool.REVIEW_AGENT, "created_at": 1.0}),
            encoding="utf-8",
        )

    def _run(self, **over):
        run = {"run_id": "run1", "status": "done"}
        run.update(over)
        self.mod._RUNS = [run]

    async def _state(self, change=_CHANGE):
        resp = await self.mod._handle_chat_get(_Req(query={"run_id": "run1", "change_id": change}))
        self.assertEqual(resp.status, 200)
        return json.loads(resp.body)

    async def _start(self, change=_CHANGE, run_id="run1"):
        return await self.mod._handle_followup_start(
            _Req({"run_id": run_id, "change_id": change})
        )


class TestTheStateRoute(_FollowupCase):
    async def test_both_ids_are_required(self):
        resp = await self.mod._handle_chat_get(_Req(query={"run_id": "run1"}))
        self.assertEqual(resp.status, 400)
        self.assertEqual(json.loads(resp.body)["code"], "chat_params_required")

    async def test_no_pointer_is_not_resumable_with_its_reason(self):
        data = await self._state()
        self.assertFalse(data["resumable"])
        self.assertEqual(data["reason"], followup.ERR_NO_DESCRIPTOR)
        self.assertEqual(data["slot_key"], followup.slot_key("run1", _CHANGE))
        self.assertFalse(data["followup_open"])
        self.assertEqual(data["turns"], [])

    async def test_a_recorded_review_is_resumable(self):
        self._record()
        data = await self._state()
        self.assertTrue(data["resumable"])
        self.assertEqual(data["reason"], "")
        self.assertFalse(data["followup_open"])

    async def test_an_offer_past_the_record_lifetime_is_not_resumable(self):
        self._record_expired()
        data = await self._state()
        self.assertFalse(data["resumable"])
        self.assertEqual(data["reason"], followup.ERR_TRANSCRIPT_GONE)

    async def test_a_running_run_is_not_offerable(self):
        """A second coverage pass may supersede the first one's pointer."""
        self._record()
        self._run(status="running")
        data = await self._state()
        self.assertFalse(data["resumable"])
        self.assertEqual(data["reason"], followup.ERR_RUN_LIVE)
        self.assertFalse(data["followup_open"])

    async def test_a_posting_run_is_not_offerable_either(self):
        """Posting happens AFTER a terminal status, so the status check alone
        would let this through."""
        self._record()
        self._run(status="done", posting=True)
        data = await self._state()
        self.assertFalse(data["resumable"])
        self.assertEqual(data["reason"], followup.ERR_RUN_LIVE)

    async def test_reentry_is_read_from_the_pointer_a_start_marked(self):
        """Without it the panel invites a returning user to "open" a conversation
        they already had, with no trace of it."""
        self._record()
        self.assertFalse((await self._state())["followup_open"])
        self.assertEqual((await self._start()).status, 200)
        data = await self._state()
        self.assertTrue(data["resumable"])
        self.assertTrue(data["followup_open"])

    async def test_a_status_read_never_asks_the_gateway(self):
        """Preparing a chat readies its folder, so a status read must not do it."""
        self._record()
        await self._state()
        self.assertEqual(self.launch.calls, [])

    async def test_a_pointer_the_built_in_kept_reads_as_not_recorded(self):
        """A kiro-cli session id names no record of the gateway's."""
        path = followup.resume_path("run1", _CHANGE)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"sid": "sid-1", "agent": "x", "cwd": "/w"}), encoding="utf-8")
        data = await self._state()
        self.assertFalse(data["resumable"])
        self.assertEqual(data["reason"], followup.ERR_NO_DESCRIPTOR)


class TestTheStartRouteRefusesBeforeAskingTheGateway(_FollowupCase):
    async def test_both_ids_are_required(self):
        resp = await self.mod._handle_followup_start(_Req({"run_id": "run1"}))
        self.assertEqual(resp.status, 400)
        self.assertEqual(json.loads(resp.body)["code"], "chat_params_required")

    async def test_a_body_that_is_not_an_object_is_refused(self):
        resp = await self.mod._handle_followup_start(_Req(["run1", _CHANGE]))
        self.assertEqual(resp.status, 400)
        self.assertEqual(self.launch.calls, [])

    async def test_a_deleted_run_is_refused(self):
        self._record()
        self.mod._RUNS = []
        resp = await self._start()
        self.assertEqual(resp.status, 409)
        self.assertEqual(json.loads(resp.body)["code"], followup.ERR_RUN_GONE)
        self.assertEqual(self.launch.calls, [])

    async def test_a_live_run_is_refused(self):
        self._record()
        self._run(status="running")
        resp = await self._start()
        self.assertEqual(resp.status, 409)
        self.assertEqual(json.loads(resp.body)["code"], followup.ERR_RUN_LIVE)
        self.assertEqual(self.launch.calls, [])
        self.assertFalse(followup.read_resume("run1", _CHANGE)["opened"])

    async def test_a_posting_run_is_refused(self):
        self._record()
        self._run(status="done", posting=True)
        resp = await self._start()
        self.assertEqual(resp.status, 409)
        self.assertEqual(json.loads(resp.body)["code"], followup.ERR_RUN_LIVE)
        self.assertEqual(self.launch.calls, [])

    async def test_a_review_with_no_pointer_is_refused(self):
        resp = await self._start()
        self.assertEqual(resp.status, 409)
        self.assertEqual(json.loads(resp.body)["code"], followup.ERR_NO_DESCRIPTOR)
        self.assertEqual(self.launch.calls, [])

    async def test_an_offer_past_the_record_lifetime_is_refused(self):
        self._record_expired()
        resp = await self._start()
        self.assertEqual(resp.status, 409)
        self.assertEqual(json.loads(resp.body)["code"], followup.ERR_TRANSCRIPT_GONE)
        self.assertEqual(self.launch.calls, [])

    async def test_a_shut_down_app_starts_no_follow_up(self):
        """Disabling an app withdraws its runtime, not just its UI.

        The gateway's route registry deregisters this app's routes on disable, after
        ``on_shutdown``; a request already in flight then reaches the owner gate with
        no bound context, which refuses it, so no chat is readied.
        """
        self._record()
        await self.mod.on_shutdown(_host.bound())
        resp = await self._start()
        self.assertEqual(resp.status, 403)
        self.assertEqual(json.loads(resp.body)["code"], "owner_only")
        self.assertEqual(self.launch.calls, [])


class TestAPreparedResume(_FollowupCase):
    async def test_the_resume_is_readied_and_returned_with_the_slot(self):
        self._record()
        resp = await self._start()
        self.assertEqual(resp.status, 200)
        data = json.loads(resp.body)
        key = followup.slot_key("run1", _CHANGE)
        self.assertTrue(data["ok"])
        self.assertEqual(data["slot_key"], key)
        self.assertEqual(data["resume"], _RID)
        self.assertEqual(data["folder_id"], self.launch.folder_id)
        self.assertEqual(data["agent"], self.launch.agent)
        self.assertTrue(data["title"].startswith("followup-pr#42"), data["title"])
        # Asked once, for the derived key and the recorded id, and nothing else.
        self.assertEqual(self.launch.calls, [{"key": key, "resume": _RID}])

    async def test_the_pointer_is_marked_opened(self):
        self._record()
        self.assertFalse(followup.read_resume("run1", _CHANGE)["opened"])
        self.assertEqual((await self._start()).status, 200)
        desc = followup.read_resume("run1", _CHANGE)
        self.assertTrue(desc["opened"])
        # The mark keeps the record id it marks.
        self.assertEqual(desc["resume"], _RID)

    async def test_the_prepared_agent_is_the_one_answered(self):
        """The gateway names the agent its chat runs; the pointer's is a fallback."""
        self.launch.agent = "agent-the-gateway-prepared"
        self._record(agent="agent-the-review-ran-as")
        data = json.loads((await self._start()).body)
        self.assertEqual(data["agent"], "agent-the-gateway-prepared")

    async def test_with_no_prepared_agent_the_recorded_one_is_answered(self):
        self.launch.agent = ""
        self._record(agent="agent-the-review-ran-as")
        data = json.loads((await self._start()).body)
        self.assertEqual(data["agent"], "agent-the-review-ran-as")

    async def test_with_no_agent_anywhere_the_reviewer_is_answered(self):
        self.launch.agent = ""
        self._record(agent="")
        data = json.loads((await self._start()).body)
        self.assertEqual(data["agent"], review_pool.REVIEW_AGENT)

    async def test_two_reviews_are_two_chats(self):
        self._record()
        self._record(change="GH-o-r-43")
        first = json.loads((await self._start()).body)
        second = json.loads((await self._start(change="GH-o-r-43")).body)
        self.assertNotEqual(first["slot_key"], second["slot_key"])
        self.assertEqual(
            [c["key"] for c in self.launch.calls], [first["slot_key"], second["slot_key"]]
        )


class TestTheGatewaysRefusals(_FollowupCase):
    async def test_a_chat_that_already_exists_is_reopened_as_it_was(self):
        """``key_taken``: the page opens the existing chat again, with no resume (a
        re-seed would discard everything discussed since) and no folder (a chat the
        person moved stays where they put it)."""
        self._record(agent="agent-the-review-ran-as")
        self.launch.refuse = "key_taken"
        resp = await self._start()
        self.assertEqual(resp.status, 200)
        data = json.loads(resp.body)
        self.assertTrue(data["ok"])
        self.assertEqual(data["slot_key"], followup.slot_key("run1", _CHANGE))
        self.assertEqual(data["resume"], "")
        self.assertEqual(data["folder_id"], "")
        self.assertEqual(data["agent"], "agent-the-review-ran-as")
        self.assertTrue(followup.read_resume("run1", _CHANGE)["opened"])

    async def test_a_transcript_the_gateway_no_longer_keeps_is_refused(self):
        self._record()
        self.launch.refuse = "transcript_gone"
        resp = await self._start()
        self.assertEqual(resp.status, 409)
        self.assertEqual(json.loads(resp.body)["code"], followup.ERR_TRANSCRIPT_GONE)
        self.assertFalse(followup.read_resume("run1", _CHANGE)["opened"])

    async def test_any_other_refusal_is_unavailable(self):
        self._record()
        for code in ("not_declared", "not_enabled", "agent_not_declared"):
            with self.subTest(code=code):
                self.launch.refuse = code
                resp = await self._start()
                self.assertEqual(resp.status, 503)
                body = json.loads(resp.body)
                self.assertEqual(body["code"], "followup_unavailable")
                self.assertIn(code, body["error"])
        self.assertFalse(followup.read_resume("run1", _CHANGE)["opened"])

    async def test_no_chat_launch_seam_is_unavailable(self):
        self._record()
        self._bind()
        resp = await self._start()
        self.assertEqual(resp.status, 503)
        self.assertEqual(json.loads(resp.body)["code"], "followup_unavailable")
        self.assertFalse(followup.read_resume("run1", _CHANGE)["opened"])

    async def test_a_gateway_below_the_required_level_is_unavailable(self):
        """Below ``REQUIRED_SDK_LEVEL`` every seam reads as absent, the chat's too."""
        from code_review_sage.sage_lib import _host as lib_host

        self._record()
        launch = FakeChatLaunch()
        self._bind(chat_launch=launch, sdk_level=lib_host.REQUIRED_SDK_LEVEL - 1)
        resp = await self._start()
        self.assertEqual(resp.status, 503)
        self.assertEqual(json.loads(resp.body)["code"], "followup_unavailable")
        self.assertEqual(launch.calls, [])


if __name__ == "__main__":
    unittest.main()
