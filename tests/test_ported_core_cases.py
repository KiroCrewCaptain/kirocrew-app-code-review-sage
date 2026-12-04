"""The Code Review Sage cases of Kiro Crew's own repository-wide tests.

Each class is the code-review-sage half of a Kiro Crew test that also covers
other modules; the rest of each stays in Kiro Crew:

* ``test/test_windows_replace_retry_sweep.py``: the store's by-name publish (the
  branch Windows takes) survives a contended rename.
* ``test/test_security_source_scan_invariants.py``: no 502 body carries
  ``str(e)``, and the learning store uses no SHA-1.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
from unittest import mock

import pytest

from code_review_sage.sage_lib import store

APP_ROOT = Path(__file__).resolve().parent.parent


@contextmanager
def _replace_sharing_violation(*, match: str, times: int) -> Iterator[dict]:
    """Make ``os.replace()`` raise a Windows-style sharing violation *times* times."""
    real_replace = os.replace
    state = {"n": 0}

    def _patched(src, dst, *args, **kwargs):  # type: ignore[no-untyped-def]
        if os.path.basename(str(dst)) == match or match in str(dst) or match in str(src):
            state["n"] += 1
            if state["n"] <= times:
                raise PermissionError(f"[WinError 32] simulated sharing violation replacing {dst}")
        return real_replace(src, dst, *args, **kwargs)

    with mock.patch("os.replace", _patched):
        yield state


class TestStoreReplaceRetry:
    def test_by_name_publish_survives_a_contended_rename(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from kiro_crew import atomic_write, platform_compat
        from kiro_crew.apps import backend_sdk

        # The rename is the backend SDK's ``replace_with_retry``, the gateway's own.
        assert store._replace is backend_sdk.replace_with_retry
        # Windows, as Kiro Crew's sweep forces it: the host's retry only waits out a
        # sharing violation there, and without backoff so the test does not sleep.
        monkeypatch.setattr(platform_compat, "IS_WINDOWS", True)
        monkeypatch.setattr(atomic_write, "_REPLACE_BACKOFF_SECONDS", 0)
        # The by-name branch is the one Windows takes: it has no directory pinning.
        monkeypatch.setattr(store, "_CAN_PIN_DIR", False)
        directory = tmp_path / "records"
        directory.mkdir()
        target = directory / "record.json"
        with _replace_sharing_violation(match="record.json", times=2) as sim:
            store.atomic_write_locked(target, b'{"ok": true}')

        assert sim["n"] == 3
        assert target.read_bytes() == b'{"ok": true}'
        assert sorted(p.name for p in directory.iterdir()) == ["record.json"]


class TestSourceScanInvariants:
    def test_no_raw_exception_in_502_response(self) -> None:
        src = APP_ROOT / "backend" / "routes.py"
        text = "\n".join(
            p.read_text(encoding="utf-8")
            for p in [src, *sorted(src.with_name("routes_parts").glob("*.py"))]
        )
        lines_502 = [line for line in text.splitlines() if "status=502" in line]
        for line in lines_502:
            assert "str(e)" not in line, f"str(e) leaked in 502 response: {line.strip()}"

    def test_learning_uses_no_sha1(self) -> None:
        text = (APP_ROOT / "sage_lib" / "learning.py").read_text(encoding="utf-8")
        assert "hashlib.sha1(" not in text, "SHA-1 must be replaced with SHA-256"
