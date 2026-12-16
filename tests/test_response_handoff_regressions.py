from __future__ import annotations

import json
import re

from code_review_sage.sage_lib import results
from code_review_sage.sage_lib import review_driver as D
from code_review_sage.sage_lib import store


def _record(change_id):
    return {
        "schema": "code-review-sage-result",
        "version": 1,
        "change_id": change_id,
        "platform": "github",
        "repo_identity": "github.com/o/r",
        "revision": "1",
        "phase1": {"gate_verdict": "PASS", "design_risk": "low", "criticality": "low"},
        "blast_radius": {"rating": "SMALL", "signals": {}},
        "counts": {"red": 0, "yellow": 0},
        "findings": [],
        "deep_reviewed": True,
        "files_covered": ["f"],
        "coverage_complete": True,
    }


def _response(task, change_id):
    match = re.search(r'"capability": "([^"]+)"', task)
    assert match is not None, "task lacks a capability field"
    capability = match.group(1)
    return json.dumps(
        {
            "schema": D._RESPONSE_SCHEMA,
            "version": D._RESPONSE_VERSION,
            "capability": capability,
            "change_id": change_id,
            "record": _record(change_id),
        }
    )


def test_envelope_after_many_narration_braces_decodes():
    response = "narration { probe\n" * (D._MAX_ENVELOPE_CANDIDATES * 2)
    response += _response('"capability": "issued-token"', "CR-1")
    envelope = D._decode_worker_envelope(response, "CR-1", "issued-token")
    assert envelope is not None
    assert envelope["record"] == _record("CR-1")


def test_brace_heavy_finding_survives_envelope_extraction(tmp_path):
    snippet = " ".join(["{}"] * D._MAX_ENVELOPE_CANDIDATES) + ' "quoted" \\ {}'
    record = _record("CR-1")
    record["findings"] = [{"severity": "red", "snippet": snippet}]
    record["counts"] = {"red": 1, "yellow": 0}
    response = json.loads(_response('"capability": "issued-token"', "CR-1"))
    response["record"] = record
    root = tmp_path / "app"

    accepted, error = D._persist_worker_response(
        "```json\n" + json.dumps(response) + "\n```",
        change_id="CR-1",
        capability="issued-token",
        root=root,
        run_id="brace-heavy",
    )

    assert error == ""
    assert accepted == record
    assert results.read_result("CR-1", root, "brace-heavy") == record


def test_candidate_budget_counts_complete_objects():
    response = _response('"capability": "issued-token"', "CR-1")
    suffix = '\n{"unrelated": {"snippet": "' + "{}" * 64 + '"}}'
    within_budget = response + suffix * (D._MAX_ENVELOPE_CANDIDATES - 1)
    envelope = D._decode_worker_envelope(within_budget, "CR-1", "issued-token")
    assert envelope is not None
    assert envelope["record"] == _record("CR-1")
    beyond_budget = D._decode_worker_envelope(within_budget + suffix, "CR-1", "issued-token")
    assert beyond_budget is not None
    assert "record" not in beyond_budget


def test_a_record_path_replaced_during_the_post_fails_that_post_not_the_batch(tmp_path):
    # The confirmed delivery is written back over the run-scoped record. A path
    # that is no longer a file by then (replaced with a directory here) fails that
    # change's delivery record, never the batch, and the report still renders both
    # accepted records.
    first = "https://github.com/o/r/pull/1"
    second = "https://github.com/o/r/pull/2"
    first_id = D._cid(first)
    second_id = D._cid(second)
    root = tmp_path / "app"
    run_id = "replaced-path"
    posted = []

    def dispatch(task, timeout):
        change_id = first_id if first in task else second_id
        return {"ok": True, "output": _response(task, change_id), "error": ""}

    def poster(link, payload):
        posted.append(link)
        if link == first:
            path = results.result_path(first_id, root, run_id)
            path.unlink()
            path.mkdir()
        return {"ok": True, "error": ""}

    out = D.run_review(
        [first, second],
        dispatch=dispatch,
        poster=poster,
        root=root,
        run_id=run_id,
        post=True,
        concurrency=1,
        confirm=lambda *_: "confirmed-draft",
        archiver=lambda *_: None,
        generate_report=True,
    )
    assert posted == [first, second]
    failed, succeeded = out["per_change"]
    assert failed["post_ok"] is False
    assert "could not record confirmed delivery" in failed["post_error"]
    assert succeeded["post_ok"] is True
    report = store.run_dir(run_id, root) / "report" / "report.json"
    assert len(json.loads(report.read_text(encoding="utf-8"))["rows"]) == 2


def test_confirmed_delivery_write_failure_does_not_abort_batch(tmp_path, monkeypatch):
    first = "https://github.com/o/r/pull/1"
    second = "https://github.com/o/r/pull/2"
    first_id = D._cid(first)
    second_id = D._cid(second)
    root = tmp_path / "app"
    run_id = "confirm-write-failure"
    real_write = results.write_result

    def write_result(record, *args, **kwargs):
        # The confirmed write is the only one carrying `posted_review_id`; fail it
        # for the first change the way an over-cap record would.
        if record.get("change_id") == first_id and "posted_review_id" in record:
            raise ValueError("record exceeds the size cap")
        return real_write(record, *args, **kwargs)

    monkeypatch.setattr(results, "write_result", write_result)

    def dispatch(task, timeout):
        change_id = first_id if first in task else second_id
        return {"ok": True, "output": _response(task, change_id), "error": ""}

    out = D.run_review(
        [first, second],
        dispatch=dispatch,
        poster=lambda link, payload: {"ok": True, "error": ""},
        root=root,
        run_id=run_id,
        post=True,
        concurrency=1,
        confirm=lambda *_: "confirmed-draft",
        archiver=lambda *_: None,
        generate_report=True,
    )
    failed, succeeded = out["per_change"]
    assert failed["post_ok"] is False
    assert "could not record confirmed delivery" in failed["post_error"]
    assert succeeded["post_ok"] is True
    report = store.run_dir(run_id, root) / "report" / "report.json"
    assert len(json.loads(report.read_text(encoding="utf-8"))["rows"]) == 2


def test_refusal_write_failure_returns_refusal_not_exception(tmp_path, monkeypatch):
    # A record with no `revision` is refused before the poster runs. The refusal
    # write can itself fail (the refusal fields push a near-cap record over it),
    # and that must still come back as this change's refusal.
    link = "https://github.com/o/r/pull/1"
    change_id = D._cid(link)
    record = _record(change_id)
    del record["revision"]
    root = tmp_path / "app"
    results.write_result(record, root, "refusal-write")

    def write_result(rec, *args, **kwargs):
        raise ValueError("record exceeds the size cap")

    monkeypatch.setattr(results, "write_result", write_result)

    def poster(link, payload):
        raise AssertionError("no draft may be posted for a refused record")

    out = D.post_recorded(
        change_id,
        link,
        poster=poster,
        root=root,
        run_id="refusal-write",
        accepted_record=record,
    )
    assert out["post_ok"] is False
    assert out["post_error"]
    assert results.read_result(change_id, root, "refusal-write") == record


def test_write_result_stops_encoding_at_the_cap(tmp_path, monkeypatch):
    # Indentation multiplies a deeply nested worker value: ~200 KB of compact
    # JSON grows to tens of MB indented. The size refusal must come from
    # streaming past the cap, not from building the whole string first.
    nested: object = [0] * 100_000
    for _ in range(300):
        nested = [nested]
    record = _record("CR-1")
    record["extra"] = nested
    encoded = []

    # Defined before the patch below, so the base is still the real encoder.
    class CountingEncoder(json.JSONEncoder):
        def iterencode(self, o, _one_shot=False):
            for chunk in super().iterencode(o, _one_shot):
                encoded.append(len(chunk))
                yield chunk

    monkeypatch.setattr(results.json, "JSONEncoder", CountingEncoder)
    try:
        results.write_result(record, tmp_path / "app", "cap")
    except ValueError as exc:
        assert "exceeds durable reader limit" in str(exc)
    else:
        raise AssertionError("an over-cap record was written")
    assert sum(encoded) <= results._RECORD_MAX_BYTES + 4096
    assert not results.result_path("CR-1", tmp_path / "app", "cap").exists()


def test_write_result_bytes_match_indented_dumps(tmp_path):
    record = _record("CR-1")
    record["findings"] = [{"severity": "red", "snippet": "ünïcode {}"}]
    record["counts"] = {"red": 1, "yellow": 0}
    path = results.write_result(record, tmp_path / "app", "same-bytes")
    assert path.read_bytes() == json.dumps(record, indent=2).encode("utf-8")


# --- Identity-binding regression: the bug the prompt left behind ----------------
#
# The prompt's step-7 record field list omits the five change-identity fields
# (schema, version, change_id, platform, repo_identity), so a model that follows
# the prompt omits them even though results.REQUIRED_TOP needs all five. The
# envelope still carries the correct change_id and a verified capability, so the
# driver -- not the model -- knows the true identity and must bind it onto the
# record. Without that binding a valid review is discarded with "worker response
# record names a different change" (record.get('change_id') is None).


def _identity_free_record(change_id):
    """A record a prompt-following model writes: review content, no identity."""
    record = _record(change_id)
    for key in ("schema", "version", "change_id", "platform", "repo_identity"):
        record.pop(key, None)
    return record


def test_binder_fills_omitted_identity_from_driver_values(tmp_path):
    """An envelope the model produced (identity omitted) is accepted, not discarded.

    The envelope carries the correct change_id and a verified capability, so the
    driver binds the omitted identity fields and the record validates.
    """
    envelope = {
        "schema": D._RESPONSE_SCHEMA,
        "version": D._RESPONSE_VERSION,
        "capability": "issued-token",
        "change_id": "CR-1",
        "record": _identity_free_record("CR-1"),
    }
    root = tmp_path / "app"
    rec, error = D._persist_worker_response(
        json.dumps(envelope),
        change_id="CR-1",
        capability="issued-token",
        root=root,
        run_id="run-a",
        platform="github",
        repo_identity="github.com/o/r",
    )
    assert error == "", f"a valid review was discarded: {error!r}"
    assert rec is not None
    assert rec["change_id"] == "CR-1"
    assert rec["schema"] == "code-review-sage-result"
    assert rec["version"] == 1
    assert rec["platform"] == "github"
    assert rec["repo_identity"] == "github.com/o/r"
    # The on-disk file is keyed by the bound change_id, so it exists and matches.
    assert results.result_path("CR-1", root, "run-a").exists()


def test_record_with_wrong_change_id_is_rejected(tmp_path):
    """A present-but-wrong change_id is a path-safety failure, not a typo to fill.

    change_id keys the on-disk file (write_result), so a record that names a
    different change is rejected with the specific message naming both.
    """
    record = _identity_free_record("CR-1")
    record["change_id"] = "CR-OTHER"  # present but wrong
    envelope = {
        "schema": D._RESPONSE_SCHEMA,
        "version": D._RESPONSE_VERSION,
        "capability": "issued-token",
        "change_id": "CR-1",
        "record": record,
    }
    rec, error = D._persist_worker_response(
        json.dumps(envelope),
        change_id="CR-1",
        capability="issued-token",
        root=tmp_path / "app",
        run_id="run-a",
        platform="github",
        repo_identity="github.com/o/r",
    )
    assert rec is None
    assert "names a different change" in error
    assert "CR-OTHER" in error and "CR-1" in error
    # It must not write the record under the wrong id.
    assert not results.result_path("CR-1", tmp_path / "app", "run-a").exists()
    assert not results.result_path("CR-OTHER", tmp_path / "app", "run-a").exists()


def test_driver_records_an_identity_omitted_review(tmp_path):
    """Driver-level: a prompt-following review lands, not 'no_review_recorded'.

    The conftest fake target is empty, so this supplies its own prepare_workspace
    that carries platform/repo_identity -- the only path the binder fills.
    """
    import threading

    def _prepared(link, change_id, *, run_id=None, root=None):
        from code_review_sage.sage_lib import store, workspace

        directory = workspace.work_dir(run_id, change_id, root)
        store.mkdir_refusing_links(directory)
        return directory, {
            "change_id": change_id,
            "link": link,
            "target": {"platform": "github", "repo_identity": "github.com/o/r"},
        }

    def dispatch(task, timeout=0):
        # The model returns review content with NO identity fields.
        capability = re.search(r'"capability": "([^"]+)"', task).group(1)
        envelope = {
            "schema": D._RESPONSE_SCHEMA,
            "version": D._RESPONSE_VERSION,
            "capability": capability,
            "change_id": "CR-1",
            "record": _identity_free_record("CR-1"),
        }
        return {"ok": True, "output": json.dumps(envelope), "error": ""}

    def _poster(_link, _payload):
        return {"ok": True, "posted_comments": 0, "error": ""}

    out = D.run_review(
        ["CR-1"],
        dispatch=dispatch,
        prepare_workspace=_prepared,
        poster=_poster,
        root=tmp_path / "app",
        run_id="run-a",
        post=True,
        concurrency=1,
        generate_report=False,
    )
    rec = out["per_change"][0]
    assert rec["result_recorded"] is True
    assert rec["deep_reviewed"] is True
    assert rec.get("skipped_reason") != "no_review_recorded"
    persisted = results.read_result("CR-1", tmp_path / "app", "run-a")
    assert persisted["change_id"] == "CR-1"
    assert persisted["platform"] == "github"
    assert persisted["repo_identity"] == "github.com/o/r"


def test_coverage_followup_survives_identity_omitted_first_pass(tmp_path):
    """The coverage follow-up still matches base_digest when the first pass omits identity.

    Binding the first pass flows into base_record (json.loads(json.dumps(...))),
    so the follow-up's echoed base_digest still matches.
    """
    def _prepared(link, change_id, *, run_id=None, root=None):
        from code_review_sage.sage_lib import store, workspace

        directory = workspace.work_dir(run_id, change_id, root)
        store.mkdir_refusing_links(directory)
        return directory, {
            "change_id": change_id,
            "link": link,
            "target": {"platform": "github", "repo_identity": "github.com/o/r"},
        }

    first = _identity_free_record("CR-1")
    first["coverage_complete"] = False
    first["files_covered"] = ["a"]
    added = {"dimension": "correctness", "severity": "yellow", "file": "b",
             "line": 2, "snippet": "x", "observation": "o", "consequence": "c",
             "suggestion": "s"}
    second = _identity_free_record("CR-1")
    second["coverage_complete"] = True
    second["findings"] = [added]
    second["files_covered"] = ["b"]

    def dispatch(task, timeout=0):
        capability = re.search(r'"capability": "([^"]+)"', task).group(1)
        record = second if "INCOMPLETE file coverage" in task else first
        envelope = {
            "schema": D._RESPONSE_SCHEMA,
            "version": D._RESPONSE_VERSION,
            "capability": capability,
            "change_id": "CR-1",
            "record": record,
        }
        if "INCOMPLETE file coverage" in task:
            # Echo back the digest the driver embedded, so the test proves the
            # follow-up matches whatever the driver computed -- binding and all --
            # not a digest we recompute from the un-bound record.
            m = re.search(r"prior-record digest is `([^`]+)`", task)
            assert m is not None, "follow-up prompt lacks an embedded base digest"
            envelope["base_digest"] = m.group(1)
        return {"ok": True, "output": json.dumps(envelope), "error": ""}

    out = D.run_review(
        ["CR-1"],
        dispatch=dispatch,
        prepare_workspace=_prepared,
        poster=lambda link, payload: {"ok": True, "error": ""},
        root=tmp_path / "app",
        run_id="run-a",
        post=True,
        concurrency=1,
        generate_report=False,
    )
    rec = out["per_change"][0]
    assert rec["result_recorded"] is True
    assert rec["deep_rounds"] == 2
    persisted = results.read_result("CR-1", tmp_path / "app", "run-a")
    assert persisted["change_id"] == "CR-1"
    assert persisted["findings"] == [added]
    assert persisted["files_covered"] == ["a", "b"]
