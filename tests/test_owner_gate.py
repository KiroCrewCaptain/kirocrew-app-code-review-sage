"""Every mutating Code Review Sage route is the dashboard owner's alone.

A review runs with the owner's ``gh`` login, a post publishes comments as the
owner, and settings, namespaces, runs and pinned repos are the owner's state. So
each mutating route answers a non-owner dashboard subject, and any app token
(this app's own included: nothing in the product calls these routes with one),
with the shared ``owner_only`` 403, before it reads a body or touches a seam.

The requests run through a real aiohttp app whose middleware stamps the identity
the dashboard auth middleware would, and the gate itself is never patched. Each
request carries a body the handler refuses early, so the owner rows prove the
gate admits the owner without the handler doing real work. The bound context
carries every seam a route could reach (the turn pool, the gateway-run ``gh``, the
follow-up chat's preparation, the model list), each a recording stand-in, so a
refused request is shown to have reached none of them.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest
from aiohttp import web

from tests.backend_routes_helpers import _load_routes_module as _load_copy
from tests.host_seam_fakes import FakeChatLaunch, FakeGithubCli, FakeTurns
from aiohttp.test_utils import TestClient, TestServer

_APP_ROOT = Path(__file__).resolve().parent.parent
_ROUTES = _APP_ROOT / "backend" / "routes.py"

_BASE = "/api/apps/code-review-sage"
_OWNER = "sage-owner"
_UNKNOWN_RUN = "unknownrun01"

# (method, path, handler name, JSON body). Every mutating route and method pair.
_MUTATING = [
    ("POST", "/review", "_handle_review", {}),
    ("POST", "/review-repo", "_handle_review_repo", {}),
    ("POST", f"/runs/{_UNKNOWN_RUN}/post", "_handle_run_post", {}),
    ("POST", f"/runs/{_UNKNOWN_RUN}/dismiss", "_handle_run_dismiss", {}),
    ("POST", f"/runs/{_UNKNOWN_RUN}/cancel", "_handle_run_cancel", {}),
    ("POST", f"/runs/{_UNKNOWN_RUN}/archive", "_handle_run_archive", {}),
    ("DELETE", f"/runs/{_UNKNOWN_RUN}", "_handle_run_delete", {}),
    ("PUT", "/settings", "_handle_settings", {"model": "not-a-real-model"}),
    ("POST", "/namespaces", "_handle_namespaces", {}),
    ("DELETE", "/namespaces", "_handle_namespaces", {}),
    ("POST", "/repos", "_handle_repos", {}),
    ("DELETE", "/repos", "_handle_repos", {}),
    ("POST", "/learnings/consolidate", "_handle_consolidate", {"namespace": "../x"}),
    ("POST", "/followup", "_handle_followup_start", {}),
]
_IDS = [f"{m} {p}" for m, p, _h, _b in _MUTATING]

# The seams a mutating route reaches once past its gate. A refused request must
# reach none of them.
_SEAMS = [
    ("_run_review_bg", None),
    ("_post_comments_bg", None),
    ("_consolidate_bg", None),
    ("_write_review_section", None),
    ("_save_runs", None),
    ("delete_namespace", "learning"),
    ("create_namespace", "learning"),
    ("add_repo", "discovery"),
    ("remove_repo", "discovery"),
    ("_prepare_followup", None),
    ("push_notification", "gateway_api"),
]


class _Seams:
    """The context seams a route reaches past its gate, each one recording."""

    def __init__(self) -> None:
        self.turns = FakeTurns()
        self.github_cli = FakeGithubCli()
        self.chat_launch = FakeChatLaunch()
        self.model_requests: list[Any] = []

    async def model_list(self, request: Any) -> web.Response:
        # The dashboard's own list is the gateway's to answer, never a harness this
        # test would start: a signed-out harness's coded 503.
        self.model_requests.append(request)
        return web.json_response({"code": "harness_signed_out"}, status=503)

    def bind_onto(self, ctx: Any) -> None:
        ctx.turns = self.turns
        ctx.github_cli = self.github_cli
        ctx.chat_launch = self.chat_launch
        ctx.model_list = self.model_list

    def reached(self) -> list[str]:
        return [
            name
            for name, hit in (
                ("ctx.turns", self.turns.runs or self.turns.oneshots or self.turns.pools),
                ("ctx.github_cli", self.github_cli.calls),
                ("ctx.chat_launch", self.chat_launch.calls),
            )
            if hit
        ]


def _load_routes() -> Any:
    return _load_copy("routes_owner_gate")


@web.middleware
async def _identity(request: web.Request, handler):
    request["user"] = request.headers.get("X-Test-User", _OWNER)
    request["app"] = request.headers.get("X-Test-App", "")
    return await handler(request)


async def _call(
    method: str, path: str, handler: str, body: dict, headers: dict[str, str], ctx: Any
) -> tuple[int, dict, list[str]]:
    """Send one request through the real handler; return status, JSON, seams hit.

    *ctx* is the bound context (the conftest's ``bound_ctx``); every seam a route
    could reach past its gate is bound onto it first, and counts as hit when used.
    """
    routes = _load_routes()
    seams = _Seams()
    seams.bind_onto(ctx)
    calls: list[str] = []
    patches: list[Any] = []
    for name, owner in _SEAMS:
        target = getattr(routes, owner) if owner else routes

        def _record(*_a: Any, _name: str = name, **_k: Any) -> Any:
            calls.append(_name)
            return {"ok": True}

        if asyncio.iscoroutinefunction(getattr(target, name)):

            async def _arecord(*a: Any, _r: Any = _record, **k: Any) -> Any:
                return _r(*a, **k)

            patches.append(mock.patch.object(target, name, _arecord))
        else:
            patches.append(mock.patch.object(target, name, _record))
    for p in patches:
        p.start()
    try:
        app = web.Application(middlewares=[_identity])
        app["state"] = SimpleNamespace(owner_id=_OWNER)
        app.router.add_route(method, f"{_BASE}{path}", getattr(routes, handler))
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.request(method, f"{_BASE}{path}", json=body, headers=headers)
            try:
                payload = await resp.json()
            except Exception:
                payload = {}
            return resp.status, payload, calls + seams.reached()
        finally:
            await client.close()
    finally:
        for p in reversed(patches):
            p.stop()


@pytest.mark.parametrize(("method", "path", "handler", "body"), _MUTATING, ids=_IDS)
@pytest.mark.asyncio
async def test_non_owner_dashboard_subject_refused(method, path, handler, body, bound_ctx):
    """An allowlisted non-owner (``app == ""``, ``user != owner``) is refused."""
    status, payload, calls = await _call(
        method, path, handler, body, {"X-Test-User": "allowlisted-slack-user"}, bound_ctx
    )
    assert status == 403, payload
    assert payload.get("code") == "owner_only"
    assert calls == []


@pytest.mark.parametrize(("method", "path", "handler", "body"), _MUTATING, ids=_IDS)
@pytest.mark.asyncio
async def test_own_app_token_refused(method, path, handler, body, bound_ctx):
    """This app's own token is refused: no product caller uses one here."""
    status, payload, calls = await _call(
        method, path, handler, body, {"X-Test-App": "code-review-sage"}, bound_ctx
    )
    assert status == 403, payload
    assert payload.get("code") == "owner_only"
    assert calls == []


@pytest.mark.parametrize(("method", "path", "handler", "body"), _MUTATING, ids=_IDS)
@pytest.mark.asyncio
async def test_owner_passes_gate(method, path, handler, body, bound_ctx):
    """The owner reaches the handler's own validation, not the gate's 403."""
    status, payload, _calls = await _call(method, path, handler, body, {}, bound_ctx)
    assert status != 403, payload
    assert payload.get("code") != "owner_only"


@pytest.mark.parametrize(
    ("path", "handler"),
    [
        ("/settings", "_handle_settings"),
        ("/namespaces", "_handle_namespaces"),
        ("/repos", "_handle_repos"),
    ],
)
@pytest.mark.asyncio
async def test_non_owner_get_routes_unchanged(path, handler, bound_ctx):
    """Reads stay open as before: the gate sits after each GET branch."""
    status, payload, calls = await _call(
        "GET", path, handler, {}, {"X-Test-User": "allowlisted-slack-user"}, bound_ctx
    )
    assert status == 200, payload
    assert calls == []


_TEAMMATE = "sage-teammate"


@pytest.mark.parametrize(
    ("level", "method", "user", "reached"),
    [
        (115, "DELETE", _OWNER, ["delete_namespace"]),
        (115, "DELETE", _TEAMMATE, []),
        (115, "POST", _TEAMMATE, ["create_namespace"]),
        (114, "DELETE", _OWNER, ["delete_namespace"]),
        (114, "DELETE", _TEAMMATE, ["delete_namespace"]),
    ],
)
@pytest.mark.asyncio
async def test_deleting_a_namespace_is_the_machine_owners_where_the_host_can_tell(
    level, method, user, reached, bound_ctx
):
    """A host at 115 can tell a teammate from the machine's owner; an older one cannot."""

    async def gate(request, _operation, **scope):
        assert level >= 115 or not scope, "a host below 115 does not know the argument"
        if request["user"] == _TEAMMATE and scope.get("host_only"):
            return web.json_response({"code": "owner_only"}, status=403)
        return None

    bound_ctx.sdk_level = level
    bound_ctx.require_owner = gate
    status, payload, calls = await _call(
        method, "/namespaces", "_handle_namespaces", {"name": "team"}, {"X-Test-User": user}, bound_ctx
    )
    assert status == (200 if reached else 403), payload
    assert calls == reached


def test_every_mutating_route_is_in_the_table() -> None:
    """A route added to the registration table is gated here, or this fails."""
    routes = _load_routes()
    registered = {
        (method, path.replace("{run_id}", _UNKNOWN_RUN))
        for method, path, _name in routes.ROUTE_TABLE
        if method != "GET"
    }
    assert registered == {(method, path) for method, path, _h, _b in _MUTATING}
    names = {(method, path): name for method, path, name in routes.ROUTE_TABLE}
    for method, path, handler, _body in _MUTATING:
        key = (method, path.replace(_UNKNOWN_RUN, "{run_id}"))
        assert names[key] == handler, key
