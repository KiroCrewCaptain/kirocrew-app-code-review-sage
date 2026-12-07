"""A deleted namespace takes its last merge outcome with it.

The Learning view reads a namespace's last consolidation outcome from process
memory (``_CONSOLIDATE_STATE``). Deleting the namespace removes its directory and
prunes it from the active list, so a namespace created again under the same name
starts with no ruleset and no staged learnings; it must not inherit the error of a
merge that ran on the deleted one.
"""

import json
import os
import shutil
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from code_review_sage.backend import _host
from code_review_sage.sage_lib import learning

from tests.backend_routes_helpers import _load_routes_module
from tests.fixtures import OwnerRequest
from tests.harness import make_ctx
from tests.host_seam_fakes import FakeTurns


class TestDeletedNamespaceForgetsItsMergeOutcome(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        env = unittest.mock.patch.dict(os.environ, {"KIROCREW_HOME": tmp})
        env.start()
        self.addCleanup(env.stop)
        self.mod = _load_routes_module()
        self.mod._CONSOLIDATE_STATE.clear()
        self.addCleanup(self.mod._CONSOLIDATE_STATE.clear)
        self.turns = FakeTurns(oneshot_answer=lambda _prompt: "")
        _host.bind(make_ctx(Path(tmp), turns=self.turns))

    async def _call(self, handler, method, body=None, query=None):
        class _Req(OwnerRequest):
            pass

        req = _Req()
        req.method = method
        req.query = query or {}
        req.match_info = {}

        async def _json():
            return body or {}

        req.json = _json
        return await handler(req)

    async def _learnings(self, ns):
        resp = await self._call(self.mod._handle_learnings, "GET", query={"namespace": ns})
        return json.loads(resp.text)

    async def test_recreated_namespace_shows_no_error_from_the_deleted_one(self):
        self.assertTrue(learning.create_namespace("team")["ok"])
        learning.stage_learning(
            {"title": "A rule", "scope": "common", "impact": "high", "guidance": "g"},
            "fix_introduce",
            namespace="team",
        )
        await self.mod._consolidate_bg("team")
        before = await self._learnings("team")
        self.assertTrue(before["consolidate_error"])

        deleted = await self._call(self.mod._handle_namespaces, "DELETE", {"name": "team"})
        self.assertEqual(deleted.status, 200)
        created = await self._call(self.mod._handle_namespaces, "POST", {"name": "team"})
        self.assertEqual(created.status, 200)

        after = await self._learnings("team")
        self.assertEqual(after["candidate"], [])
        self.assertIsNone(
            after["consolidate_error"],
            "a namespace created again under a deleted name shows the deleted one's merge error",
        )
        self.assertNotIn("team", self.mod._CONSOLIDATE_STATE)

    async def test_a_refused_delete_keeps_the_merge_outcome(self):
        self.assertTrue(learning.create_namespace("keep")["ok"])
        learning.stage_learning(
            {"title": "A rule", "scope": "common", "impact": "high", "guidance": "g"},
            "fix_introduce",
            namespace="keep",
        )
        await self.mod._consolidate_bg("keep")
        before = (await self._learnings("keep"))["consolidate_error"]
        self.assertTrue(before)
        with unittest.mock.patch.object(
            learning, "delete_namespace", return_value={"ok": False, "error": "refused"}
        ):
            resp = await self._call(self.mod._handle_namespaces, "DELETE", {"name": "keep"})
        self.assertEqual(resp.status, 400)
        self.assertIn("keep", self.mod._CONSOLIDATE_STATE)
        self.assertEqual((await self._learnings("keep"))["consolidate_error"], before)

    async def test_deleting_a_namespace_that_never_merged_still_works(self):
        self.assertTrue(learning.create_namespace("fresh")["ok"])
        resp = await self._call(self.mod._handle_namespaces, "DELETE", {"name": "fresh"})
        self.assertEqual(resp.status, 200)
        self.assertEqual(self.mod._CONSOLIDATE_STATE, {})
