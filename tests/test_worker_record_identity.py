"""A worker record is bound to the change the driver prepared, not to what
the model chose to repeat. Before this, a worker that left the change's
identity out (or wrote another change_id inside `record`) had its whole review
refused, and one that left `url` out produced a report the PR pane could not
scope, so it read "nothing flagged" over real findings."""
from __future__ import annotations

import json

from code_review_sage.sage_lib import review_driver as D

_TARGET = {
    "platform": "github",
    "repo_identity": "github.com/o/r",
    "change_id": "GH-o-r-7",
    "url": "https://github.com/o/r/pull/7",
    "title": "Fix the thing",
    "target_branch": "main",
    "revision": "abc123",
    "is_fix": True,
}
_BLAST = {"rating": "LARGE", "signals": {"loc_added": 10}}


def _bare_record(change_id):
    # What a worker actually returned: no identity, blast_radius in phase1.
    return {
        "change_id": change_id,
        "phase1": {
            "gate_verdict": "PASS",
            "design_risk": "low",
            "criticality": "low",
            "blast_radius": {"rating": "SMALL"},
        },
        "counts": {"red": 0, "yellow": 1},
        "findings": [{"severity": "🟡", "file": "f", "line": 1, "headline": "h"}],
        "deep_reviewed": True,
        "files_covered": ["f"],
        "coverage_complete": True,
    }


def _envelope(record):
    return json.dumps({
        "schema": D._RESPONSE_SCHEMA,
        "version": D._RESPONSE_VERSION,
        "capability": "tok",
        "change_id": "GH-o-r-7",
        "record": record,
    })


def _persist(record, tmp_path, prepared=None):
    return D._persist_worker_response(
        _envelope(record), change_id="GH-o-r-7", capability="tok",
        root=tmp_path / "app", run_id="r1",
        prepared=prepared if prepared is not None
        else {"target": _TARGET, "blast_radius": _BLAST},
    )


def test_record_takes_identity_from_the_prepared_target(tmp_path):
    accepted, error = _persist(_bare_record("GH-o-r-7"), tmp_path)
    assert error == ""
    for key in ("platform", "repo_identity", "url", "title", "revision",
                "target_branch", "is_fix"):
        assert accepted[key] == _TARGET[key]
    assert accepted["schema"] == "code-review-sage-result"
    assert accepted["version"] == 1
    assert "blast_radius" not in accepted["phase1"]
    assert accepted["blast_radius"] == {"rating": "SMALL"}


def test_record_change_id_is_bound_to_the_driver_id(tmp_path):
    accepted, error = _persist(_bare_record("something-else"), tmp_path)
    assert error == ""
    assert accepted["change_id"] == "GH-o-r-7"


def test_worker_cannot_override_the_prepared_url(tmp_path):
    record = _bare_record("GH-o-r-7")
    record["url"] = "https://github.com/evil/r/pull/1"
    record["revision"] = "deadbeef"
    accepted, error = _persist(record, tmp_path)
    assert error == ""
    assert accepted["url"] == _TARGET["url"]
    assert accepted["revision"] == _TARGET["revision"]


def test_prepared_blast_radius_fills_a_missing_one(tmp_path):
    record = _bare_record("GH-o-r-7")
    record["phase1"].pop("blast_radius")
    accepted, error = _persist(record, tmp_path)
    assert error == ""
    assert accepted["blast_radius"] == _BLAST


def test_review_prompt_names_the_record_top_level_keys():
    task = D.build_review_task("https://github.com/o/r/pull/7",
                               change_id="GH-o-r-7", capability="tok")
    for key in ("schema", "version", "platform", "repo_identity"):
        assert f"`{key}`" in task
    assert "never inside `phase1`" in task
