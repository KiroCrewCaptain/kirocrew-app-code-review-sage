"""The gateway routes the app calls with its own token: the report archive, its prune, the bell.

A stand-in gateway on loopback answers the three routes the app calls, and the bound
context hands the app its token and that origin, as ``ctx.app_token()`` and
``ctx.gateway_origin()`` do. These pin:

* every call carries the app token as the gateway's session cookie, and nothing else;
* the report is created on ``POST /api/artifacts`` (the exact entry the manifest
  declares), and the slug the gateway answers is the one kept;
* the prune keeps this app's newest reports and deletes only rows whose
  ``created_by_app`` names this app, each through the app's own namespace, never
  through ``/api/artifacts/{slug}``: a report the person made, another app's, and one
  this app made before the mark existed are never touched;
* the owner notification goes to the push route on the declared channel;
* with no origin or no token nothing is sent.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from aiohttp import web

from code_review_sage.backend import _host
from code_review_sage.sage_lib import gateway_api, review_driver
from tests.harness import make_ctx

APP = "code-review-sage"


class _Gateway:
    """The three routes, recording every request, with a scripted artifact list."""

    def __init__(self, listing: list[dict[str, Any]]) -> None:
        self.listing = listing
        self.requests: list[dict[str, Any]] = []
        self.app = web.Application()
        self.app.router.add_route("*", "/{tail:.*}", self._handle)
        self.runner: web.AppRunner | None = None
        self.origin = ""

    async def _handle(self, request: web.Request) -> web.Response:
        body = await request.text()
        self.requests.append(
            {
                "method": request.method,
                "path": request.path,
                "query": dict(request.query),
                "cookie": request.headers.get("Cookie", ""),
                "auth": request.headers.get("Authorization", ""),
                "body": json.loads(body) if body else None,
            }
        )
        if request.method == "POST" and request.path == "/api/artifacts":
            return web.json_response(
                {"slug": request_body_slug(body), "created_by_app": APP}, status=201
            )
        if request.method == "GET" and request.path == "/api/artifacts":
            return web.json_response({"artifacts": self.listing})
        if request.method == "DELETE" and request.path.startswith(f"/api/apps/{APP}/artifacts/"):
            slug = request.path.rsplit("/", 1)[1]
            owned = any(a.get("slug") == slug and a.get("created_by_app") == APP for a in self.listing)
            return web.json_response({"ok": True} if owned else {"code": "not_found"},
                                     status=200 if owned else 404)
        if request.method == "POST" and request.path == "/api/notifications/push":
            return web.json_response({"ok": True})
        return web.json_response({"code": "not_found"}, status=404)

    async def start(self) -> None:
        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self.origin = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()


def request_body_slug(body: str) -> str:
    return str(json.loads(body).get("slug") or "")


def _row(slug: str, updated: str, by: str | None = APP) -> dict[str, Any]:
    row: dict[str, Any] = {"slug": slug, "updated_at": updated, "tags": ["sage-report"]}
    if by is not None:
        row["created_by_app"] = by
    return row


class _Context:
    """The app token and origin seams of the bound context."""

    def __init__(self, origin: str, token: str = "app-token-1") -> None:
        self._origin = origin
        self._token = token

    def gateway_origin(self) -> str:
        return self._origin

    async def app_token(self) -> str:
        return self._token


class TestTheArchiveAndItsPrune(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        mine = [_row(f"sage-report-{i:02d}", f"2026-01-{i:02d}T00:00:00Z") for i in range(1, 24)]
        theirs = [
            _row("sage-report-person", "2025-01-01T00:00:00Z", by=None),
            _row("sage-report-other-app", "2025-01-01T00:00:00Z", by="another-app"),
        ]
        self.gateway = _Gateway(mine + theirs)
        await self.gateway.start()
        ctx = make_ctx(Path(tempfile.mkdtemp()))
        seams = _Context(self.gateway.origin)
        ctx.gateway_origin = seams.gateway_origin  # type: ignore[method-assign]
        ctx.app_token = seams.app_token  # type: ignore[method-assign]
        _host.bind(ctx)

    async def asyncTearDown(self) -> None:
        await self.gateway.stop()

    async def test_the_report_is_created_with_the_app_token_and_old_ones_pruned(self) -> None:
        loop = asyncio.get_running_loop()
        slug = await asyncio.to_thread(review_driver.archive_report_on(loop), "<p>report</p>")
        self.assertTrue(slug and slug.startswith("sage-report-"))
        reqs = self.gateway.requests
        # Every call carries the app token as the session cookie, nothing else.
        port = self.gateway.origin.rsplit(":", 1)[1]
        self.assertTrue(all(r["cookie"] == f"mc_token_{port}=app-token-1" for r in reqs))
        self.assertTrue(all(not r["auth"] for r in reqs))
        create = reqs[0]
        self.assertEqual((create["method"], create["path"]), ("POST", "/api/artifacts"))
        self.assertIn("sage-report", create["body"]["tags"])
        listing = reqs[1]
        self.assertEqual((listing["method"], listing["path"]), ("GET", "/api/artifacts"))
        self.assertEqual(listing["query"], {"tag": "sage-report"})
        deletes = [r["path"] for r in reqs if r["method"] == "DELETE"]
        # 23 of this app's reports; the newest 20 are kept.
        self.assertEqual(
            deletes,
            [f"/api/apps/{APP}/artifacts/sage-report-{i:02d}" for i in (3, 2, 1)],
        )
        # Never the person's report, another app's, or the library's own delete route.
        self.assertFalse(any("person" in p or "other-app" in p for p in deletes))
        self.assertFalse(any(p.startswith("/api/artifacts/") for p in deletes))

    async def test_only_rows_this_app_created_are_its_own(self) -> None:
        rows = review_driver._own_reports(self.gateway.listing + ["junk", {"slug": 3}])
        self.assertEqual(len(rows), 23)
        self.assertTrue(all(r["created_by_app"] == APP for r in rows))
        self.assertEqual(rows[0]["slug"], "sage-report-23")

    async def test_the_owner_notification_goes_to_the_declared_channel(self) -> None:
        answer = await gateway_api.push_notification("Code review ready", "o/r · nothing flagged")
        self.assertTrue(answer.ok)
        [push] = self.gateway.requests
        self.assertEqual((push["method"], push["path"]), ("POST", "/api/notifications/push"))
        self.assertEqual(push["body"]["channel"], gateway_api.NOTIFY_CHANNEL)
        manifest = json.loads(
            (Path(gateway_api.__file__).resolve().parents[1] / "app.json").read_text("utf-8")
        )
        channels = [c["id"] for c in manifest["notifications"]["channels"]]
        self.assertIn(gateway_api.NOTIFY_CHANNEL, channels)


class TestNoTokenSendsNothing(unittest.IsolatedAsyncioTestCase):
    async def test_no_origin_or_no_token_refuses_before_any_request(self) -> None:
        ctx = make_ctx(Path(tempfile.mkdtemp()))
        seams = _Context("", token="")
        ctx.gateway_origin = seams.gateway_origin  # type: ignore[method-assign]
        ctx.app_token = seams.app_token  # type: ignore[method-assign]
        _host.bind(ctx)
        with self.assertRaises(gateway_api.GatewayUnavailable):
            await gateway_api.list_artifacts(tag="sage-report")
        seams._origin = "http://127.0.0.1:1"
        with self.assertRaises(gateway_api.GatewayUnavailable):
            await gateway_api.create_artifact({"name": "x"})

    async def test_the_archive_outside_the_gateway_is_none(self) -> None:
        self.assertIsNone(review_driver._default_archiver("<p>x</p>"))
        self.assertIsNone(review_driver.archive_report("<p>x</p>"))


class TestTheManifestDeclaresOnlyTheExactEntry(unittest.TestCase):
    def test_the_artifact_entry_is_exact(self) -> None:
        manifest = json.loads(
            (Path(gateway_api.__file__).resolve().parents[1] / "app.json").read_text("utf-8")
        )
        api = manifest["permissions"]["api"]
        self.assertIn("=/api/artifacts", api)
        self.assertFalse(any(e.startswith("/api/artifacts") for e in api))


if __name__ == "__main__":
    unittest.main()
