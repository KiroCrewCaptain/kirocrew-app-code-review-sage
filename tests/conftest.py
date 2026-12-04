"""Test floor: the app as one package, an isolated data home, a bound context.

* The gateway loads the hook files into one synthetic package per app, so
  ``backend`` imports ``..sage_lib`` relatively. A plain pytest run has no such
  loader, so the app root is registered here as the package ``code_review_sage``
  (``code_review_sage.backend``, ``code_review_sage.sage_lib``) before any test
  module is imported. Every test reaches the app through that one name, so a
  patch on a module is the binding the backend sees.
* Kiro Crew (a pinned test dependency, ``tests/requirements.txt``) is the host
  the library resolves its services from. Its data home, the kiro home and the
  workspace are pinned to throwaway directories BEFORE anything imports it, and
  again per test, so no test reads or writes the operator's real ``~/.kiro``.
* Every test runs with a context bound the way ``register_routes`` binds the
  gateway's: the host's own ``AppContext`` (its real owner gate and audit sink)
  for ``code-review-sage``, with a data directory under the test's home. A test
  that needs a seam the gateway would hand (``ctx.github_cli``, ``ctx.turns``,
  ``ctx.chat_launch``) binds one of ``tests/host_seam_fakes.py``'s stand-ins.
* A review's work dir is prepared without asking GitHub (``workspace.prepare`` is
  stood in) unless the test is marked ``real_workspace``.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

APP_ROOT = Path(__file__).resolve().parent.parent
PACKAGE = "code_review_sage"

if PACKAGE not in sys.modules:
    _pkg = importlib.util.module_from_spec(
        importlib.machinery.ModuleSpec(PACKAGE, None, is_package=True)
    )
    _pkg.__path__ = [str(APP_ROOT)]
    sys.modules[PACKAGE] = _pkg

_SESSION_HOME = Path(tempfile.mkdtemp(prefix="kca-code-review-sage-home-"))
os.environ["KIROCREW_HOME"] = str(_SESSION_HOME / "crew")
os.environ["KIROCREW_WORKSPACE"] = str(_SESSION_HOME / "workspace")
os.environ["KIRO_HOME"] = str(_SESSION_HOME / "kiro")


def pytest_unconfigure(config: pytest.Config) -> None:
    shutil.rmtree(_SESSION_HOME, ignore_errors=True)


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "kirocrew-home"
    monkeypatch.setenv("KIROCREW_HOME", str(home))
    monkeypatch.setenv("KIROCREW_WORKSPACE", str(tmp_path / "kirocrew-workspace"))
    monkeypatch.setenv("KIRO_HOME", str(tmp_path / "kiro-home"))
    return home


@pytest.fixture(autouse=True)
def _prepared_without_github(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    """A review's work dir is prepared without asking GitHub, unless a test opts out.

    ``run_review`` builds each change's work dir before its dispatch, and the real
    ``workspace.prepare`` fetches the pull request through ``ctx.github_cli``. A test
    about the driver's own flow has no pull request to fetch, so this stands in: an
    empty work dir where the real one goes, and an empty bundle. A test of the work
    dir itself marks itself ``real_workspace``.
    """
    if request.node.get_closest_marker("real_workspace"):
        yield
        return
    from code_review_sage.sage_lib import store, workspace

    def _prepare(link, change_id, *, run_id=None, root=None, payload=None):
        directory = workspace.work_dir(run_id, change_id, root)
        store.mkdir_refusing_links(directory)
        return directory, {"change_id": change_id, "link": link, "target": {}}

    monkeypatch.setattr(workspace, "prepare", _prepare)
    yield


@pytest.fixture(autouse=True)
def bound_ctx(_isolated_home: Path):
    """The context ``register_routes`` would bind, for every test."""
    from code_review_sage.backend import _host

    from .harness import make_ctx

    ctx = make_ctx(_isolated_home)
    _host.bind(ctx)
    yield ctx
    _host.unbind()
