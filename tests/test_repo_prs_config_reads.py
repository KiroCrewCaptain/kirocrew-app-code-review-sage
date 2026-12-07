"""The repo PR list and Review all read config.json once per request.

Every PR row derives its change id and its reviewed-index key from the PR URL,
and each derivation checks the URL's host against the configured GitHub hosts.
Read per row, that is two no-follow reads of ``config.json`` per open PR on the
gateway's event loop; one snapshot for the request gives the same answers.
"""

from __future__ import annotations

import asyncio
import json
import unittest.mock

from code_review_sage.sage_lib import store
from tests.test_backend_routes_coverage import _body, _RepoHandlerBase, _Req


def _prs(host: str, count: int) -> list[dict]:
    return [
        {"url": f"https://{host}/acme/repo/pull/{n}", "title": f"pr {n}", "head_sha": f"sha{n}"}
        for n in range(1, count + 1)
    ]


class TestRepoPrsConfigReads(_RepoHandlerBase):
    def setUp(self):
        super().setUp()
        self.on_loop: list[bool] = []

    def _count_reads(self):
        """Count the no-follow reads of config.json itself, noting each one made
        on the event loop's thread."""
        real = store.read_json_nolink

        def _read(path, within):
            if path.name == "config.json":
                try:
                    asyncio.get_running_loop()
                    self.on_loop.append(True)
                except RuntimeError:
                    self.on_loop.append(False)
            return real(path, within)

        return unittest.mock.patch.object(store, "read_json_nolink", side_effect=_read)

    def _reads(self) -> int:
        self.assertNotIn(True, self.on_loop, "config.json read on the event loop")
        count = len(self.on_loop)
        self.on_loop.clear()
        return count

    def _gh_id(self, host: str, n: int) -> str:
        return self.mod.adapters.github_change_id("acme", "repo", n, host=host)

    def _gh_key(self, host: str, n: int) -> str:
        return self.mod.adapters.github_review_key("acme", "repo", n, host=host)

    def _set_hosts(self, hosts: list[str]) -> None:
        cfg_path = store.data_dir() / "config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["github_hosts"] = hosts
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    async def _repo_prs(self, repo: str, prs: list[dict], index: dict | None = None):
        with self._count_reads(), self._patch_prs(prs), self._patch_index(index or {}):
            resp = await self.mod._handle_repo_prs(_Req(query={"repo": repo}))
        self.assertEqual(resp.status, 200)
        return self._reads(), _body(resp)

    async def _review_repo(self, repo: str, prs: list[dict]):
        runs: list[dict] = []

        async def _capture(run, changes):
            runs.append(run)

        with self._count_reads(), self._patch_prs(prs), self._patch_index({}), (
            unittest.mock.patch.object(self.mod, "_run_review_bg", side_effect=_capture)
        ):
            resp = await self.mod._handle_review_repo(_Req(method="POST", body={"repo": repo}))
            await asyncio.sleep(0)  # let the created background task start
        self.assertEqual(resp.status, 200)
        self.assertEqual(len(runs), 1)
        return self._reads(), runs[0]

    async def test_repo_prs_reads_config_once_whatever_the_pr_count(self):
        for count in (1, 60):
            reads, payload = await self._repo_prs(
                "https://github.com/acme/repo", _prs("github.com", count)
            )
            self.assertEqual(payload["count"], count)
            self.assertEqual(reads, 1, f"{count} PRs")

    async def test_review_repo_reads_config_once_whatever_the_pr_count(self):
        for count in (1, 60):
            prs = _prs("github.com", count)
            reads, run = await self._review_repo("https://github.com/acme/repo", prs)
            self.assertEqual(run["changes"], [pr["url"] for pr in prs])
            self.assertEqual(reads, 1, f"{count} PRs")

    async def test_review_repo_enterprise_rows_keep_their_ids_and_keys(self):
        host = "ghe.example.com"
        self._set_hosts(["github.com", host])
        prs = _prs(host, 3)
        reads, run = await self._review_repo(f"https://{host}/acme/repo", prs)
        self.assertEqual(run["repo"], f"{host}/acme/repo")
        self.assertEqual(run["change_ids"], [self._gh_id(host, n) for n in (1, 2, 3)])
        self.assertEqual(
            run["head_shas"],
            {self._gh_key(host, n): pr["head_sha"] for n, pr in zip((1, 2, 3), prs)},
        )
        self.assertEqual(reads, 1)

    async def test_enterprise_host_rows_keep_their_ids_and_reviewed_state(self):
        host = "ghe.example.com"
        self._set_hosts(["github.com", host])
        prs = _prs(host, 3)
        index = {self._gh_key(host, 1): {"head_sha": "sha1", "reviewed_at": "2026-01-01T00:00:00Z"}}
        reads, payload = await self._repo_prs(f"https://{host}/acme/repo", prs, index)
        self.assertEqual(payload["repo"], f"{host}/acme/repo")
        self.assertEqual(
            [row["change_id"] for row in payload["prs"]], [self._gh_id(host, n) for n in (1, 2, 3)]
        )
        self.assertEqual(
            [row["reviewed"] for row in payload["prs"]],
            [pr["head_sha"] == index.get(self._gh_key(host, n), {}).get("head_sha")
             for n, pr in zip((1, 2, 3), prs)],
        )
        self.assertEqual(reads, 1)

    async def test_a_row_on_a_host_outside_the_allowlist_is_still_refused(self):
        # The repo's own host is allowed; a row whose URL names another host must
        # still fall back to the sanitized id, exactly as a per-row read gives.
        stray = {"url": "https://evil.example/acme/repo/pull/9", "head_sha": "x"}
        reads, payload = await self._repo_prs("https://github.com/acme/repo", [stray])
        self.assertEqual(
            payload["prs"][0]["change_id"], self.mod.results.safe_change_id(stray["url"])
        )
        self.assertEqual(reads, 1)
