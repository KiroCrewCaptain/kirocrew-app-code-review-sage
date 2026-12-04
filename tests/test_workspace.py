"""``sage_lib/workspace.py``: the work dir a review reads, prepared by this app's own code.

The reviewer runs unattended with a read and a search and nothing else, so everything
it reads is written into its work dir before the task runs: the pull request fetched
through the gateway-run ``gh`` (a bound :class:`tests.host_seam_fakes.FakeGithubCli`
answers it here, holding each argv to the manifest's declared commands), its diff, the
learned patterns, the ruleset and the repository's rule pack when one is mapped. These
pin what lands there, where the folder lives, that it starts empty for every task, and
how a failed fetch or a link to another host is refused.

Every test here builds the real work dir (``real_workspace``), so the conftest's
stand-in for ``workspace.prepare`` is off.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from code_review_sage.sage_lib import (
    _host,
    adapters,
    blast_radius,
    discovery,
    learning,
    results,
    store,
    workspace,
)
from tests.harness import make_ctx
from tests.host_seam_fakes import FakeGithubCli, GhResult

pytestmark = pytest.mark.real_workspace

APP_ROOT = Path(__file__).resolve().parents[1]
LINK = "https://github.com/o/r/pull/7"
CHANGE_ID = "GH-o-r-7"
RUN_ID = "run0001"
PATCH = "@@ -1,2 +1,3 @@\n import os\n+import sys\n x = 1"
PULL = {
    "number": 7,
    "title": "Fix the retry loop",
    "body": "Bounds the wait. Closes #3",
    "html_url": LINK,
    "user": {"login": "octocat"},
    "head": {"sha": "a" * 40},
    "base": {"ref": "main", "repo": {"full_name": "o/r"}},
}
FILES = [
    {"filename": "src/app.py", "status": "modified", "patch": PATCH},
    # GitHub sends no `patch` for a binary file, or one too large to show.
    {"filename": "assets/logo.png", "status": "added"},
]
PULL_ARGS = ["api", "repos/o/r/pulls/7", "--hostname", "github.com"]
FILES_ARGS = [
    "api", "repos/o/r/pulls/7/files", "--hostname", "github.com", "--paginate", "--jq", ".[]",
]
BASE_FILES = {
    "diff": workspace.DIFF_FILE,
    "learned_patterns": workspace.PATTERNS_FILE,
    "ruleset": workspace.RULESET_FILE,
}


def _github(pull=PULL, files=FILES):
    """GitHub's answers: the pull request object, and its files as JSONL."""

    def answer(args, _input):
        if args == PULL_ARGS:
            return json.dumps(pull)
        if args == FILES_ARGS:
            return "".join(json.dumps(f) + "\n" for f in files)
        return GhResult(returncode=1, stderr=f"no answer scripted for {args}")

    return answer


def _bind(answer) -> FakeGithubCli:
    cli = FakeGithubCli(answer)
    _host.bind(make_ctx(store.crew_home(), github_cli=cli))
    return cli


@pytest.fixture()
def cli() -> FakeGithubCli:
    return _bind(_github())


def _map_rule_pack(pack: str | None) -> None:
    """Map (or, with ``None``, unmap) this repo's rule pack in the app's config.json."""
    store.ensure_layout()
    cfg_path = store.data_dir() / "config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["rule_packs"] = {"github.com/o/r": pack} if pack else {}
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")


def _install_skill(name: str, text: str) -> None:
    skill = store.crew_home() / "skills" / name
    skill.mkdir(parents=True, exist_ok=True)
    (skill / "SKILL.md").write_text(text, encoding="utf-8")


def _read(directory: Path, name: str) -> str:
    return (directory / name).read_text(encoding="utf-8")


def test_the_pull_request_is_fetched_through_the_gateway_on_its_host(cli) -> None:
    workspace.prepare(LINK, CHANGE_ID, run_id=RUN_ID)
    assert [c["args"] for c in cli.calls] == [PULL_ARGS, FILES_ARGS]
    assert [c["command"] for c in cli.calls] == [
        "GET repos/{owner}/{repo}/pulls/{number}",
        "GET repos/{owner}/{repo}/pulls/{number}/files",
    ]


def test_change_json_is_the_target_without_its_patches(cli) -> None:
    directory, bundle = workspace.prepare(LINK, CHANGE_ID, run_id=RUN_ID)
    assert sorted(p.name for p in directory.iterdir()) == sorted(
        [workspace.CHANGE_FILE, workspace.DIFF_FILE, workspace.PATTERNS_FILE,
         workspace.RULESET_FILE]
    )
    text = _read(directory, workspace.CHANGE_FILE)
    change = json.loads(text)
    assert change == bundle
    assert (change["change_id"], change["link"]) == (CHANGE_ID, LINK)
    target = change["target"]
    assert target["change_id"] == CHANGE_ID
    assert target["repo_identity"] == "github.com/o/r"
    assert target["revision"] == "a" * 40
    assert (target["title"], target["target_branch"]) == (PULL["title"], "main")
    # The target names the changed paths; the diffs live in change.diff only.
    assert target["files"] == ["src/app.py", "assets/logo.png"]
    assert "+import sys" not in text
    files = [{"path": "src/app.py", "diff": PATCH}, {"path": "assets/logo.png", "diff": ""}]
    assert change["blast_radius"] == blast_radius.analyze(
        files, store.load_config().get("sensitive_globs", [])
    )
    assert change["warnings"] == []
    assert change["files"] == BASE_FILES


def test_a_pull_request_with_no_patch_says_so_in_its_warnings() -> None:
    _bind(_github(files=[FILES[1]]))
    _directory, bundle = workspace.prepare(LINK, CHANGE_ID, run_id=RUN_ID)
    assert any("diffs are empty" in w for w in bundle["warnings"]), bundle["warnings"]


def test_change_diff_is_one_section_per_file(cli) -> None:
    directory, _ = workspace.prepare(LINK, CHANGE_ID, run_id=RUN_ID)
    diff = _read(directory, workspace.DIFF_FILE)
    assert diff.count("diff --git ") == 2
    first, second = diff.split("diff --git ")[1:]
    assert first == f"a/src/app.py b/src/app.py\n{PATCH}\n"
    # A file GitHub sent no patch for still gets its header, and a note in place of it.
    assert second.startswith("a/assets/logo.png b/assets/logo.png\n")
    assert "GitHub sent no diff for this file" in second


def test_the_ruleset_is_the_shipped_sage_review_skill(cli) -> None:
    directory, _ = workspace.prepare(LINK, CHANGE_ID, run_id=RUN_ID)
    shipped = (APP_ROOT / "skills" / "sage-review" / "SKILL.md").read_text(encoding="utf-8")
    assert _read(directory, workspace.RULESET_FILE) == shipped


def test_learned_patterns_lists_every_active_pattern(cli, monkeypatch) -> None:
    monkeypatch.setattr(learning, "list_patterns_for_review", lambda root=None: [])
    directory, _ = workspace.prepare(LINK, CHANGE_ID, run_id=RUN_ID)
    assert _read(directory, workspace.PATTERNS_FILE) == "# Learned patterns\n\n(none yet)\n"

    pattern = {"title": "Bound every wait", "impact": "high", "guidance": "Time out the await."}
    monkeypatch.setattr(learning, "list_patterns_for_review", lambda root=None: [pattern])
    directory, _ = workspace.prepare(LINK, CHANGE_ID, run_id=RUN_ID)
    text = _read(directory, workspace.PATTERNS_FILE)
    assert text.startswith("# Learned patterns\n")
    assert "## Bound every wait (impact: high)\nTime out the await." in text


def test_rule_pack_is_written_only_when_the_repo_maps_one(cli) -> None:
    _install_skill("acme-rules", "# Acme rules\n\nNo bare except.\n")

    directory, bundle = workspace.prepare(LINK, CHANGE_ID, run_id=RUN_ID)
    assert not (directory / workspace.RULE_PACK_FILE).exists()
    assert "rule_pack" not in bundle["files"]

    _map_rule_pack("no-such-pack")
    directory, bundle = workspace.prepare(LINK, CHANGE_ID, run_id=RUN_ID)
    assert not (directory / workspace.RULE_PACK_FILE).exists()
    assert "rule_pack" not in bundle["files"]

    _map_rule_pack("acme-rules")
    directory, bundle = workspace.prepare(LINK, CHANGE_ID, run_id=RUN_ID)
    assert _read(directory, workspace.RULE_PACK_FILE) == "# Acme rules\n\nNo bare except.\n"
    assert bundle["files"] == {**BASE_FILES, "rule_pack": workspace.RULE_PACK_FILE}


def test_the_dir_lives_under_the_run_inside_the_data_dir(cli) -> None:
    change_id = "github:o/r#7"
    directory, _ = workspace.prepare(LINK, change_id, run_id=RUN_ID)
    assert directory == store.run_dir(RUN_ID) / "work" / results.safe_change_id(change_id)
    assert directory == workspace.work_dir(RUN_ID, change_id)
    data = store.data_dir()
    assert directory.is_relative_to(data)
    assert directory != data
    # Outside any run it still sits inside the data dir, below its top.
    assert workspace.work_dir(None, change_id) == data / "review-work" / "github_o_r_7"


def test_a_second_prepare_empties_what_a_first_left(cli) -> None:
    _install_skill("acme-rules", "# Acme rules\n")
    _map_rule_pack("acme-rules")
    directory, _ = workspace.prepare(LINK, CHANGE_ID, run_id=RUN_ID)
    assert (directory / workspace.RULE_PACK_FILE).exists()
    (directory / "notes.txt").write_text("left by an earlier task", encoding="utf-8")
    (directory / "nested").mkdir()
    (directory / "nested" / "out.json").write_text("{}", encoding="utf-8")

    _map_rule_pack(None)
    again, _ = workspace.prepare(LINK, CHANGE_ID, run_id=RUN_ID)
    assert again == directory
    assert sorted(p.name for p in again.iterdir()) == sorted(
        [workspace.CHANGE_FILE, workspace.DIFF_FILE, workspace.PATTERNS_FILE,
         workspace.RULESET_FILE]
    )


@pytest.mark.parametrize(
    "answer",
    [
        lambda _args, _input: GhResult(returncode=1, stderr="HTTP 404: Not Found"),
        lambda _args, _input: GhResult(error="timeout"),
        lambda _args, _input: GhResult(refused="command_not_approved"),
        # GitHub answered nothing for the pull request.
        lambda _args, _input: "",
        # The pull request read, then its files failed.
        lambda args, _input: json.dumps(PULL) if args == PULL_ARGS else GhResult(
            returncode=1, stderr="HTTP 502"
        ),
    ],
    ids=["exit", "timeout", "refused", "no-pull-request", "files-failed"],
)
def test_a_gh_failure_raises_gh_error(answer) -> None:
    _bind(answer)
    with pytest.raises(discovery.GhError):
        workspace.prepare(LINK, CHANGE_ID, run_id=RUN_ID)
    assert not workspace.work_dir(RUN_ID, CHANGE_ID).exists()


@pytest.mark.parametrize(
    "link",
    [
        "https://evil.example/o/r/pull/7",
        "https://github.com.evil.example/o/r/pull/7",
        "https://gitlab.com/o/r/-/merge_requests/7",
    ],
)
def test_a_link_to_another_host_raises_an_adapter_error(cli, link) -> None:
    with pytest.raises(adapters.AdapterError):
        workspace.prepare(link, CHANGE_ID, run_id=RUN_ID)
    # Refused before anything is fetched or written.
    assert cli.calls == []
    assert not workspace.work_dir(RUN_ID, CHANGE_ID).exists()
    # A payload in hand does not get past the host check either.
    with pytest.raises(adapters.AdapterError):
        workspace.prepare(link, CHANGE_ID, run_id=RUN_ID, payload={**PULL, "files": FILES})
    assert cli.calls == []
