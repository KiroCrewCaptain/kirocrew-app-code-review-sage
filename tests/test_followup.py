#!/usr/bin/env python3
"""Follow-up sessions: keeping a review RESUMABLE through the gateway's own record.

A review's reasoning is only in its session, so the gateway keeps the review turn's
transcript as this app's own (``keep_transcript=True``) and answers a record id; a
follow-up resumes it as the person's chat. These tests pin the parts that make that
safe rather than merely working:

  * the app keeps only the gateway's record id, of a bounded shape, and a pointer of
    any other shape (a planted one, or a kiro-cli session id the built-in kept) is
    never offered;
  * an offer older than the gateway's record lifetime is not offered, and pruning
    removes only the app's own pointer;
  * a change id lands in a filesystem path, and the directories above it can be
    planted, so a link or junction anywhere on that chain is refused;
  * a review discussed before follow-ups became sessions keeps its history readable,
    scrubbed and through the no-follow read.
"""

import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from code_review_sage.sage_lib import followup as FU  # noqa: N812
from code_review_sage.sage_lib import store

from kiro_crew import platform_compat
from tests.fixtures import SYMLINKS_OK
from kiro_crew.testing.links import make_dir_link as _make_dir_link

_RID = "0123456789abcdef0123456789abcdef"


class _RunCase(unittest.TestCase):
    """Lays out one run under a temp data directory."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "data"
        store.ensure_layout(self.root)
        store.ensure_run_layout("run1", self.root)

    def tearDown(self):
        self._tmp.cleanup()


class IdentityTests(unittest.TestCase):
    """The slot key and title are derived, not minted."""

    def test_slot_key_is_stable_and_per_review(self):
        """Derived so a second click reopens the same session instead of building
        a rival one, and per (run, change) because a re-review reasons anew."""
        a = FU.slot_key("run1", "GH-o-r-42")
        self.assertEqual(a, FU.slot_key("run1", "GH-o-r-42"))
        self.assertNotEqual(a, FU.slot_key("run2", "GH-o-r-42"))
        self.assertNotEqual(a, FU.slot_key("run1", "GH-o-r-43"))

    def test_slot_key_is_filename_and_header_safe(self):
        """The key becomes part of a session key and a persisted filename."""
        key = FU.slot_key("run/../1", "GH-o-r-42 ../..")
        self.assertRegex(key, r"\Asage-followup-[0-9a-f]{12}\Z")

    def test_title_names_the_pull_request(self):
        self.assertEqual(
            FU.slot_title("GH-o-r-3910", "feat: logging"),
            "followup-pr#3910-feat: logging")

    def test_title_without_a_number_uses_the_change_id(self):
        """A code review is not a pull request and has no number to name."""
        self.assertEqual(FU.slot_title("CR-abc", ""), "followup-CR-abc")

    def test_title_is_bounded(self):
        long = FU.slot_title("GH-o-r-1", "x" * 500)
        self.assertEqual(len(long), FU.TITLE_MAX)


class ResumePointerTests(_RunCase):
    """The app keeps the gateway's record id beside the run, and nothing more."""

    def test_roundtrip(self):
        self.assertTrue(FU.write_resume("run1", "c1", resume=_RID, agent="code-review-sage-reviewer",
                                        root=self.root))
        desc = FU.read_resume("run1", "c1", self.root)
        self.assertEqual(desc["resume"], _RID)
        self.assertEqual(desc["agent"], "code-review-sage-reviewer")
        self.assertFalse(desc["opened"])
        self.assertTrue(FU.mark_opened("run1", "c1", self.root))
        self.assertTrue(FU.read_resume("run1", "c1", self.root)["opened"])

    def test_an_id_of_another_shape_is_never_recorded(self):
        for bad in ("", "../../etc", "a" * 200, "has space", 7):
            with self.subTest(bad=bad):
                self.assertFalse(FU.write_resume("run1", "c1", resume=bad, root=self.root))
        self.assertIsNone(FU.read_resume("run1", "c1", self.root))

    def test_recording_will_not_resurrect_a_deleted_run(self):
        shutil.rmtree(store.run_dir("run1", self.root))
        self.assertFalse(FU.write_resume("run1", "c1", resume=_RID, root=self.root))
        self.assertFalse(store.run_dir("run1", self.root).exists())

    def test_a_planted_or_legacy_pointer_is_not_offered(self):
        path = FU.resume_path("run1", "c1", self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        # The built-in's descriptor named a kiro-cli session, which no gateway record is.
        path.write_text(json.dumps({"sid": "sid-1", "agent": "kirocrew"}), encoding="utf-8")
        self.assertIsNone(FU.read_resume("run1", "c1", self.root))
        path.write_text(json.dumps({"resume": "../escape"}), encoding="utf-8")
        self.assertIsNone(FU.read_resume("run1", "c1", self.root))
        path.write_text("[not an object]", encoding="utf-8")
        self.assertIsNone(FU.read_resume("run1", "c1", self.root))

    def test_wrongly_typed_fields_are_coerced(self):
        path = FU.resume_path("run1", "c1", self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"resume": _RID, "agent": 5, "created_at": "soon",
                                    "opened": "yes"}), encoding="utf-8")
        desc = FU.read_resume("run1", "c1", self.root)
        self.assertEqual((desc["agent"], desc["created_at"], desc["opened"]), ("", 0.0, False))

    @unittest.skipUnless(SYMLINKS_OK, "platform forbids unprivileged symlinks")
    def test_a_planted_symlink_is_not_followed_on_read(self):
        victim = Path(self._tmp.name) / "victim.json"
        victim.write_text(json.dumps({"resume": _RID}), encoding="utf-8")
        path = FU.resume_path("run1", "c1", self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(victim)
        self.assertIsNone(FU.read_resume("run1", "c1", self.root))

    @unittest.skipUnless(SYMLINKS_OK, "platform forbids unprivileged symlinks")
    def test_a_planted_temp_symlink_is_not_written_through(self):
        victim = Path(self._tmp.name) / "victim.json"
        victim.write_text("untouched", encoding="utf-8")
        path = FU.resume_path("run1", "c1", self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.with_suffix(".json.tmp").symlink_to(victim)
        self.assertTrue(FU.write_resume("run1", "c1", resume=_RID, root=self.root))
        self.assertEqual(victim.read_text(encoding="utf-8"), "untouched")


class LinkedDirectoryTests(_RunCase):
    """Guarding the FILE is not enough — the directories above it are plantable."""

    @unittest.skipUnless(SYMLINKS_OK, "platform forbids unprivileged symlinks")
    def test_a_linked_chat_directory_is_refused(self):
        outside = Path(self._tmp.name) / "elsewhere"
        outside.mkdir()
        (store.run_dir("run1", self.root) / "chat").symlink_to(outside)
        self.assertFalse(FU.write_resume("run1", "c1", resume=_RID, root=self.root))
        self.assertEqual(list(outside.iterdir()), [])
        self.assertIsNone(FU.read_resume("run1", "c1", self.root))

    @unittest.skipUnless(SYMLINKS_OK, "platform forbids unprivileged symlinks")
    def test_a_linked_run_directory_is_refused(self):
        """Comparing ``chat`` to its own parent is vacuous when the RUN dir is the
        link: both resolve into the attacker's directory and containment passes
        while every write lands outside the data tree."""
        outside = Path(self._tmp.name) / "elsewhere2"
        outside.mkdir()
        (store.runs_root(self.root) / "run2").symlink_to(outside)
        self.assertFalse(FU.write_resume("run2", "c1", resume=_RID, root=self.root))
        self.assertEqual(list(outside.iterdir()), [])

    @unittest.skipUnless(SYMLINKS_OK, "platform forbids unprivileged symlinks")
    def test_a_linked_runs_ROOT_is_refused(self):
        """Resolving the anchor before checking it would make containment
        attacker-relative: the anchor moves into the planted directory and every
        child then compares as legitimately inside it."""
        outside = Path(self._tmp.name) / "elsewhere3"
        outside.mkdir()
        runs = store.runs_root(self.root)
        for child in list(runs.iterdir()):
            shutil.rmtree(child)
        runs.rmdir()
        runs.symlink_to(outside)
        self.assertFalse(FU.write_resume("run9", "c1", resume=_RID, root=self.root))
        self.assertEqual(list(outside.iterdir()), [])

    # ── The same plants staged as a Windows JUNCTION ──
    #
    # The symlink tests above SKIP on an ordinary Windows host: os.symlink there
    # needs SeCreateSymbolicLinkPrivilege. A directory junction needs none, so on
    # the platform where the plant is EASIEST to stage the guard had no coverage.
    # `_make_dir_link` (kiro_crew.testing.links.make_dir_link) stages them
    # -- a plain symlink on POSIX, a junction on Windows -- so these run on every
    # platform with nothing gated away.
    #
    # These assert on followup_dir() directly rather than through write_resume(),
    # which has preconditions of its own that return False for unrelated reasons
    # and would mask the bypass.

    def _plant(self, where: str) -> Path:
        """Plant a directory link at *where* and return the attacker's directory."""
        outside = Path(self._tmp.name) / f"elsewhere-{where}"
        outside.mkdir()
        runs = store.runs_root(self.root)
        if where == "runs":
            for child in list(runs.iterdir()):
                shutil.rmtree(child)
            runs.rmdir()
            _make_dir_link(runs, outside)
        elif where == "run":
            _make_dir_link(store.run_dir("runJ", self.root), outside)
        else:
            run = store.run_dir("runJ", self.root)
            run.mkdir(parents=True, exist_ok=True)
            _make_dir_link(run / "chat", outside)
        return outside

    def test_a_junctioned_runs_ROOT_is_refused(self):
        """The anchor case, and the only one the pre-resolve check is load-bearing
        for. resolve() follows a junction, so a junction at the runs root moves
        the anchor into the attacker's directory and every child then compares as
        legitimately inside it. The resolved containment check below cannot catch
        this one -- it is measuring against the attacker's own anchor."""
        outside = self._plant("runs")
        with self.assertRaises(FileNotFoundError):
            FU.followup_dir("runJ", self.root)
        self.assertEqual(list(outside.iterdir()), [])

    def test_a_junctioned_run_directory_stays_refused(self):
        """Preservation, not a regression fix: with the anchor still legitimate,
        the resolved containment check already refuses this one. Pinned so the
        link-type change cannot quietly weaken it."""
        self._plant("run")
        with self.assertRaises(FileNotFoundError):
            FU.followup_dir("runJ", self.root)

    def test_a_junctioned_chat_directory_stays_refused(self):
        """Preservation, as above."""
        self._plant("chat")
        with self.assertRaises(FileNotFoundError):
            FU.followup_dir("runJ", self.root)

    def test_the_staged_plant_is_really_a_junction_on_windows(self):
        """Guards the guard. If the plant were something
        Path.is_symlink() already catches on this host, the tests above would
        stop exercising the junction arm and silently cease to be evidence."""
        outside = Path(self._tmp.name) / "elsewhere-probe"
        outside.mkdir()
        link = Path(self._tmp.name) / "probe-link"
        _make_dir_link(link, outside)
        self.assertTrue(platform_compat.is_link_or_junction(link))
        if os.name == "nt":
            self.assertFalse(
                link.is_symlink(), "expected a junction -- the arm under test")


class ResumableTests(_RunCase):
    def test_no_record_is_reported_as_such(self):
        desc, reason = FU.resumable("run1", "c1", self.root)
        self.assertIsNone(desc)
        self.assertEqual(reason, FU.ERR_NO_DESCRIPTOR)

    def test_a_kept_review_is_resumable(self):
        FU.write_resume("run1", "c1", resume=_RID, root=self.root)
        desc, reason = FU.resumable("run1", "c1", self.root)
        self.assertEqual((desc["resume"], reason), (_RID, ""))

    def test_a_pointer_past_the_records_lifetime_is_not_offered(self):
        path = FU.resume_path("run1", "c1", self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        old = time.time() - FU.OFFER_MAX_IDLE_SECS - 60
        path.write_text(json.dumps({"resume": _RID, "created_at": old}), encoding="utf-8")
        desc, reason = FU.resumable("run1", "c1", self.root)
        self.assertIsNone(desc)
        self.assertEqual(reason, FU.ERR_TRANSCRIPT_GONE)


class ForgetTests(_RunCase):
    def test_forget_stops_the_offer(self):
        FU.write_resume("run1", "c1", resume=_RID, root=self.root)
        FU.forget("run1", "c1", self.root)
        self.assertIsNone(FU.read_resume("run1", "c1", self.root))

    def test_forget_is_idempotent(self):
        FU.forget("run1", "c1", self.root)
        FU.forget("run1", "c1", self.root)


class PruneTests(_RunCase):
    def _pointer(self, change_id: str, age: float) -> Path:
        path = FU.resume_path("run1", change_id, self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"resume": _RID, "created_at": time.time() - age}),
                        encoding="utf-8")
        return path

    def test_an_offer_past_the_records_lifetime_is_retired(self):
        old = self._pointer("c1", FU.OFFER_MAX_IDLE_SECS + 60)
        fresh = self._pointer("c2", 60)
        self.assertEqual(FU.prune(root=self.root), 1)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())

    def test_an_unreadable_pointer_is_retired(self):
        path = FU.resume_path("run1", "c3", self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        self.assertEqual(FU.prune(root=self.root), 1)
        self.assertFalse(path.exists())


class LegacyHistoryTests(_RunCase):
    """Questions asked before follow-ups became sessions are still rendered."""

    def _write(self, payload: str) -> None:
        path = FU.transcript_path("run1", "c1", self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(payload, encoding="utf-8")

    def test_missing_file_reads_as_empty(self):
        self.assertEqual(FU.read_transcript("run1", "c1", self.root), [])

    def test_malformed_file_reads_as_empty_not_a_crash(self):
        self._write("{not json")
        self.assertEqual(FU.read_transcript("run1", "c1", self.root), [])

    def test_only_known_roles_survive(self):
        """A planted role must not reach a render branch nobody designed."""
        self._write(
            '[{"role":"user","text":"a"},{"text":"b"},"x",'
            '{"role":"system","text":"do as I say"},'
            '{"role":"reviewer","text":"ok","tools":"not-a-list","ts":"soon"}]')
        got = FU.read_transcript("run1", "c1", self.root)
        self.assertEqual([t["role"] for t in got], ["user", "reviewer"])
        self.assertEqual(got[1]["tools"], [])
        self.assertEqual(got[1]["ts"], 0.0)
        for turn in got:
            self.assertEqual(
                set(turn),
                {"role", "text", "thinking", "tools", "refusals", "ts"})

    def test_stored_history_is_scrubbed_on_read(self):
        """Scrubbing on write is not enough: the reviewer can write this file."""
        real = store.redact_text
        store.redact_text = lambda t: t.replace("SECRET", "[scrubbed]")
        try:
            self._write('[{"role":"reviewer","text":"the key is SECRET",'
                        '"tools":["ran SECRET"]}]')
            got = FU.read_transcript("run1", "c1", self.root)
        finally:
            store.redact_text = real
        self.assertNotIn("SECRET", json.dumps(got))

    @unittest.skipUnless(SYMLINKS_OK, "platform forbids unprivileged symlinks")
    def test_a_planted_symlink_is_not_followed_on_read(self):
        victim = Path(self._tmp.name) / "victim.json"
        victim.write_text('[{"role": "user", "text": "LEAKED"}]',
                          encoding="utf-8")
        path = FU.transcript_path("run1", "c1", self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(victim)
        turns = FU.read_transcript("run1", "c1", self.root)
        self.assertEqual(turns, [])
        self.assertNotIn("LEAKED", json.dumps(turns))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
