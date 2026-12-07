"""Backend-route tests: an app update (or Disable then Enable) while a review or a post runs.

The gateway stops the app (``on_shutdown``), imports the module again in the same process,
and registers the new copy (``register_routes`` -> ``_load_runs``). A review or a post the
old copy started is a task on the gateway's loop, plus a worker thread, so it outlives the
swap. The new copy must keep reporting that run as live, admit no second review or post of
its pull request beside it, and take up its outcome once it ends. A run with nothing behind
it (a real gateway restart) still reads as interrupted.
"""

import asyncio
import json
import os
import threading
from pathlib import Path

import pytest

from tests.backend_routes_helpers import _load_routes_module
from tests.fixtures import OwnerRequest
from tests.harness import make_ctx
from tests.host_seam_fakes import FakeTurns

PR = "https://github.com/acme/widgets/pull/7"
_BOUND = 60  # a guard on every wait, never a pacing delay


class _Request(OwnerRequest):
    def __init__(self, body: dict, run_id: str = ""):
        super().__init__()
        self._body = body
        self.query = {}
        self.method = "POST"
        self.match_info = {"run_id": run_id} if run_id else {}

    async def json(self):
        return self._body


class _BatchPool:
    async def begin_batch(self):
        pass

    async def end_batch(self):
        pass


async def _noop(*_a, **_k) -> None:
    """Stand-in for the finish and post notifications: no push to a gateway here."""


def _quiet(monkeypatch, mod) -> None:
    monkeypatch.setattr(mod, "_record_reviewed", lambda run: None)
    monkeypatch.setattr(mod, "_make_progress", lambda run: None)
    monkeypatch.setattr(mod, "_notify_finished", _noop)
    monkeypatch.setattr(mod, "_notify_posted", _noop)
    monkeypatch.setattr(mod.review_pool, "get_pool", lambda: _BatchPool())
    monkeypatch.setattr(
        mod.review_pool, "make_sync_dispatch", lambda loop, pool: (lambda *a, **k: {"ok": True})
    )


def _update(ctx, old):
    """What the gateway does on an app update: stop the old copy, load and register a new one."""

    async def _go():
        await old.on_shutdown(ctx)
        from code_review_sage.backend import _host

        _host.bind(ctx)
        new = _load_routes_module("new")
        new.register_routes(ctx)
        return new

    return _go()


def _payload(resp) -> dict:
    return json.loads(resp.text or "{}")


async def _started(mod, start):
    """Run *start* (a route call) and return its response and the one task it started."""
    before = set(mod._TASKS)
    resp = await start
    (task,) = set(mod._TASKS) - before
    return resp, task


def _watchers(mod) -> list:
    """The new copy's watchers of runs the old copy still drives (none on main)."""
    return list(getattr(mod, "_ADOPTED", ()))


@pytest.fixture
def ctx():
    from code_review_sage.backend import _host

    c = make_ctx(Path(os.environ["KIROCREW_HOME"]), turns=FakeTurns())
    _host.bind(c)
    return c


@pytest.mark.asyncio
async def test_a_review_running_through_an_update_stays_running_and_is_not_started_twice(
    monkeypatch, ctx
):
    old = _load_routes_module("old")
    _quiet(monkeypatch, old)
    order: list[str] = []
    old_entered = threading.Event()
    release_old = threading.Event()
    asked_to_stop: list[bool] = []

    def fake_run_review(changes, **kw):
        if not old_entered.is_set():
            old_entered.set()
            assert release_old.wait(_BOUND), "the test never released the first review"
            asked_to_stop.append(kw["cancelled"]())
            order.append("first review ended")
            return {"ok": True, "changes": 1, "cancelled": 1, "per_change": []}
        order.append("second review started")
        return {"ok": True, "changes": 1, "result_records": 1, "deep_reviewed": 1, "per_change": []}

    monkeypatch.setattr(old.review_driver, "run_review", fake_run_review)

    resp, first_task = await _started(old, old._handle_review(_Request({"changes": [PR]})))
    first_id = _payload(resp)["run_id"]
    try:
        assert await asyncio.to_thread(old_entered.wait, _BOUND), "the review never started"

        new = await _update(ctx, old)
        _quiet(monkeypatch, new)
        # The new copy saves its own registry (first run still "running") after the old
        # task saved its outcome and before that task ends, as any save in the new copy
        # can: the outcome must come from the task, not from the file.
        monkeypatch.setattr(old, "_notify_finished", lambda run: new._save_runs())

        seen = new._find_run(first_id)
        assert not first_task.done()
        assert seen["status"] == "running", seen
        assert "error" not in seen, seen
        claimed = await asyncio.to_thread(
            new._claim_changes_under_lock, {"run_id": "probe", "changes": [PR]}, [PR]
        )
        assert claimed == [], "a second review of the pull request was admitted beside it"

        resp, second_task = await _started(new, new._handle_review(_Request({"changes": [PR]})))
        second = _payload(resp)["run_id"]
    finally:
        release_old.set()
    await asyncio.wait_for(first_task, _BOUND)
    await asyncio.wait_for(second_task, _BOUND)
    await asyncio.wait_for(asyncio.gather(*_watchers(new)), _BOUND)

    assert asked_to_stop == [True], "the update did not ask the first review to stop"
    assert order == ["first review ended", "second review started"], order
    assert new._find_run(first_id)["status"] == "cancelled", new._find_run(first_id)
    assert new._find_run(second)["status"] == "done", new._find_run(second)
    on_disk = {r["run_id"]: r for r in json.loads(new._runs_file().read_text("utf-8"))}
    assert set(on_disk) == {first_id, second}, "a run fell out of the saved registry"
    assert not new._INFLIGHT, new._INFLIGHT


@pytest.mark.asyncio
async def test_a_post_running_through_an_update_stays_posting_and_is_not_sent_twice(
    monkeypatch, ctx
):
    old = _load_routes_module("old")
    _quiet(monkeypatch, old)
    entered = threading.Event()
    release = threading.Event()

    def fake_post_recorded(cid, link, *, run_id, keys):
        entered.set()
        assert release.wait(_BOUND), "the test never released the post"
        return {"post_ok": True, "posted_keys": ["k1"]}

    monkeypatch.setattr(old.review_driver, "post_recorded", fake_post_recorded)
    monkeypatch.setattr(old, "_pending_comment_count", lambda *a, **k: 1)
    monkeypatch.setattr(old, "_without_dismissed", lambda run_id, run, cid, sel: sel)
    run_id = "a1b2c3d4e5f6"
    old._RUNS.insert(
        0,
        {
            "run_id": run_id,
            "status": "done",
            "changes": [PR],
            "change_ids": [old.review_driver.change_id_for(PR)],
        },
    )
    await old._save_runs()

    resp, post_task = await _started(old, old._handle_run_post(_Request({}, run_id)))
    assert resp.status == 200, resp.text
    try:
        assert await asyncio.to_thread(entered.wait, _BOUND), "the post never started"

        new = await _update(ctx, old)
        _quiet(monkeypatch, new)
        monkeypatch.setattr(new, "_pending_comment_count", lambda *a, **k: 1)

        assert new._find_run(run_id)["posting"] is True, new._find_run(run_id)
        again = await new._handle_run_post(_Request({}, run_id))
        assert (again.status, _payload(again).get("code")) == (409, "already_posting")
        claimed = await asyncio.to_thread(
            new._claim_changes_under_lock, {"run_id": "probe", "changes": [PR]}, [PR]
        )
        assert claimed == [], "a review of the pull request was admitted beside its post"
    finally:
        release.set()
    await asyncio.wait_for(post_task, _BOUND)
    await asyncio.wait_for(asyncio.gather(*_watchers(new)), _BOUND)

    after = new._find_run(run_id)
    assert after["posting"] is False and not after.get("post_error"), after
    assert after["posted_keys"] == {new.review_driver.change_id_for(PR): ["k1"]}, after
    assert not new._INFLIGHT, new._INFLIGHT


@pytest.mark.asyncio
async def test_a_running_review_with_nothing_behind_it_still_reads_interrupted(ctx):
    """The guarded sibling: after a real restart no task is left, so the run was cut off."""
    old = _load_routes_module("old")
    old._RUNS.insert(0, {"run_id": "gone", "status": "running", "changes": [PR]})
    await old._save_runs()

    new = _load_routes_module("new")
    new.register_routes(ctx)

    seen = new._find_run("gone")
    assert seen["status"] == "interrupted", seen
    assert not new._INFLIGHT and not _watchers(new)


@pytest.mark.asyncio
async def test_a_second_update_leaves_one_watcher_and_keeps_the_newest_runs(monkeypatch, ctx):
    """Two updates during one review: only the newest copy follows it and saves the file."""
    first = _load_routes_module("old")
    _quiet(monkeypatch, first)
    entered = threading.Event()
    release = threading.Event()

    def fake_run_review(changes, **kw):
        entered.set()
        assert release.wait(_BOUND), "the test never released the review"
        return {"ok": True, "changes": 1, "cancelled": 1, "per_change": []}

    monkeypatch.setattr(first.review_driver, "run_review", fake_run_review)
    resp, task = await _started(first, first._handle_review(_Request({"changes": [PR]})))
    run_id = _payload(resp)["run_id"]
    try:
        assert await asyncio.to_thread(entered.wait, _BOUND), "the review never started"
        middle = await _update(ctx, first)
        retired = _watchers(middle)
        assert len(retired) == 1, retired
        newest = await _update(ctx, middle)
        assert all(w.done() for w in retired), "the retired copy still follows the run"
        assert newest._find_run(run_id)["status"] == "running"
        await newest._record({"run_id": "later", "status": "done", "changes": []})
    finally:
        release.set()
    await asyncio.wait_for(task, _BOUND)
    await asyncio.wait_for(asyncio.gather(*_watchers(newest)), _BOUND)

    on_disk = {r["run_id"] for r in json.loads(newest._runs_file().read_text("utf-8"))}
    assert on_disk == {run_id, "later"}, on_disk
    assert newest._find_run(run_id)["status"] == "cancelled"
    assert not newest._INFLIGHT, newest._INFLIGHT


@pytest.mark.asyncio
async def test_a_live_run_past_the_retention_cap_is_kept_on_load(ctx):
    """Retention keeps a live run past the cap (``_record``); a load must keep it too."""
    old = _load_routes_module("old")
    live_id = "tail"
    old._RUNS[:] = [
        {"run_id": f"r{i}", "status": "done", "changes": []} for i in range(old._RUNS_MAX)
    ] + [{"run_id": live_id, "status": "running", "changes": [PR]}]
    await old._save_runs()
    release = asyncio.Event()
    task = asyncio.get_running_loop().create_task(
        release.wait(), name=old._REVIEW_TASK_PREFIX + live_id
    )
    try:
        new = _load_routes_module("new")
        new.register_routes(ctx)
        assert len(new._RUNS) == new._RUNS_MAX + 1
        assert new._find_run(live_id)["status"] == "running"
    finally:
        release.set()
    await asyncio.wait_for(task, _BOUND)
    await asyncio.wait_for(asyncio.gather(*_watchers(new)), _BOUND)
    assert new._find_run(live_id)["status"] == "interrupted", "a task with no outcome"
