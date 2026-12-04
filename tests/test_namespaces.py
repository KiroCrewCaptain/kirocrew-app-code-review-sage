"""Unit tests for namespaced learnings + config-driven model/effort settings.

Two features under test:
  1. Learnings grouped by namespace ("default" maps to common/ for backward
     compat; user namespaces live under namespaces/<name>/). Reviews load the
     UNION of the configured active namespaces.
  2. The review model + thinking effort are read from config.json's "review"
     section, with a fall-through to the agent default.
"""
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from code_review_sage.sage_lib import learning as L  # noqa: N812
from code_review_sage.sage_lib import review_pool, store

from kiro_crew.slugs import SLUG_CHARS


def _pattern(title, **kw):
    p = {"title": title, "scope": "common", "repo_identity": "github.com/o/r",
         "dimension": "security", "impact": "high", "guidance": "guard carefully",
         "symptom_why": "it broke prod", "example": {"repo": "r", "ref": "#1", "text": "ex"}}
    p.update(kw)
    return p


def _set_active(root, names):
    """Write review.active_namespaces into the isolated root's config.json."""
    cfg_path = store.data_dir(root) / "config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg.setdefault("review", {})["active_namespaces"] = names
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


class TestNamespaceManagement(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = Path(self.tmp) / "apps" / "code-review-sage"
        store.ensure_layout(self.root)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_default_namespace_always_present(self):
        self.assertEqual(L.list_namespaces(self.root), ["default"])

    def test_default_maps_to_common(self):
        # 'default' resolves to the common/ dir (backward compat with pre-namespace data).
        # `as_posix()` so the suffix assert holds on Windows, where str() renders backslashes.
        self.assertTrue(
            L.common_file(self.root, "default").as_posix().endswith("/common/learned-patterns.md")
        )
        self.assertEqual(L.common_file(self.root, "default"), L.common_file(self.root))

    def test_create_and_list(self):
        res = L.create_namespace("proj-a", self.root)
        self.assertTrue(res["ok"])
        self.assertIn("proj-a", L.list_namespaces(self.root))
        # non-default namespaces live under namespaces/<name>/
        self.assertTrue(
            L.common_file(self.root, "proj-a")
            .as_posix()
            .endswith("/namespaces/proj-a/learned-patterns.md")
        )

    def test_create_rejects_invalid_name(self):
        self.assertFalse(L.create_namespace("x", self.root)["ok"])           # too short
        self.assertFalse(L.create_namespace("Bad Name!", self.root)["ok"])   # spaces/punct
        self.assertFalse(L.create_namespace("default", self.root)["ok"])     # reserved

    def test_create_duplicate_rejected(self):
        L.create_namespace("dup", self.root)
        self.assertFalse(L.create_namespace("dup", self.root)["ok"])

    def test_delete_namespace(self):
        L.create_namespace("temp", self.root)
        self.assertTrue(L.delete_namespace("temp", self.root)["ok"])
        self.assertNotIn("temp", L.list_namespaces(self.root))

    def test_delete_namespace_waits_out_a_file_held_open_briefly(self):
        # Windows WinError 32 once, then free; modelled by ``winerror`` on any OS.
        L.create_namespace("temp", self.root)
        real_rmtree = shutil.rmtree
        calls = []

        def held_once(path, *a, **k):
            calls.append(path)
            if len(calls) == 1:
                exc = PermissionError(13, "held", str(path))
                exc.winerror = 32
                raise exc
            return real_rmtree(path, *a, **k)

        with patch("shutil.rmtree", side_effect=held_once):
            self.assertTrue(L.delete_namespace("temp", self.root)["ok"])
        self.assertEqual(len(calls), 2)
        self.assertNotIn("temp", L.list_namespaces(self.root))

    def test_delete_namespace_held_past_the_retry_answers_not_ok_and_keeps_it(self):
        L.create_namespace("temp", self.root)

        def always_held(path, *a, **k):
            exc = PermissionError(13, "held", str(path))
            exc.winerror = 32
            raise exc

        with patch("shutil.rmtree", side_effect=always_held), patch("time.sleep"):
            res = L.delete_namespace("temp", self.root)  # answers, never raises
        self.assertFalse(res["ok"])
        self.assertIn("held open by another process", res["error"])
        self.assertIn("temp", L.list_namespaces(self.root))
        self.assertTrue(L.delete_namespace("temp", self.root)["ok"])  # a later delete finishes

    def test_cannot_delete_default(self):
        self.assertFalse(L.delete_namespace("default", self.root)["ok"])

    def test_delete_rejects_path_traversal(self):
        # A crafted name must never escape namespaces/ and rmtree an arbitrary dir.
        for evil in ["../common", "../../etc", "..", "a/../../b", "/abs/path"]:
            res = L.delete_namespace(evil, self.root)
            self.assertFalse(res["ok"], f"{evil!r} should be rejected")
        # the real common ruleset is still present (nothing was deleted)
        self.assertTrue(L.common_file(self.root).exists())

    def test_namespace_dir_rejects_traversal(self):
        with self.assertRaises(ValueError):
            L._namespace_dir("../common", self.root)
        with self.assertRaises(ValueError):
            L._namespace_dir("a/b", self.root)

    def test_create_rejects_traversal(self):
        self.assertFalse(L.create_namespace("../evil", self.root)["ok"])

    def test_a_name_in_another_script_is_refused_naming_the_character(self):
        # The name is the namespace's directory, so the rule stays a
        # lowercase ASCII slug; the refusal carries a code and the refused
        # character so the dashboard can say why in the user's language.
        cases = [
            ("\u8bba\u6587", "\u8bba"),  # Han
            # The capital as typed, not the lowercase that looks like Latin "o".
            ("\u041e\u0442\u0447\u0435\u0442", "\u041e"),
            ("\u0627\u0644\u0641\u0631\u064a\u0642", "\u0627"),  # Arabic
            ("Mu\u0308nchen", "\u00fc"),  # NFD: the letter, not the mark
            ("\u0130stanbul", "\u0130"),  # not the U+0307 lowercasing produces
            ("team/a", "/"),
            ("a\u202eb", "U+202E"),  # never echoed raw
        ]
        for typed, char in cases:
            res = L.create_namespace(typed, self.root)
            self.assertFalse(res["ok"], typed)
            self.assertEqual(res["code"], "invalid_namespace_name", typed)
            self.assertEqual(res["char"], char, typed)
        self.assertEqual(L.list_namespaces(self.root), ["default"])

    def test_a_refusal_on_shape_names_no_character(self):
        for typed in ("x", "-team", "team-", "a" * 65):
            res = L.create_namespace(typed, self.root)
            self.assertEqual((res["code"], res["char"]), ("invalid_namespace_name", ""), typed)

    def test_the_rule_itself_is_unchanged_ascii(self):
        # The regex's middle class is exactly the shared slug alphabet and nothing
        # outside ASCII is admitted: the refusal is explained, not widened.
        for code in range(0x110000):
            if 0xD800 <= code <= 0xDFFF:
                continue
            ch = chr(code)
            self.assertEqual(bool(L._NS_NAME_RE.match("a" + ch + "a")), ch in SLUG_CHARS, repr(ch))

    def test_the_local_slug_rule_is_the_gateways(self):
        # The app restates the gateway's slug alphabet and its refused-character
        # report instead of importing a private host module, so the two are pinned
        # equal here: a gateway that tightens either makes this fail, not drift.
        from kiro_crew.slugs import refused_slug_char

        self.assertEqual(L._SLUG_CHARS, SLUG_CHARS)
        typed = [
            "\u8bba\u6587", "\u041e\u0442\u0447\u0435\u0442", "Mu\u0308nchen", "\u0130stanbul",
            "team/a", "a\u202eb", "a\u200bb", "Team A", "proj-a", "x", "", "a b\tc", "\U0001f600",
        ]
        for name in typed:
            self.assertEqual(L.refused_slug_char(name), refused_slug_char(name), repr(name))


class TestNamespacedStaging(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = Path(self.tmp) / "apps" / "code-review-sage"
        store.ensure_layout(self.root)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_stage_isolated_per_namespace(self):
        L.create_namespace("proj-a", self.root)
        L.stage_learning(_pattern("A-lesson"), "fix_introduce", self.root, namespace="proj-a")
        # the candidate landed in proj-a, NOT in default
        self.assertEqual(L.candidate_count(self.root, namespace="proj-a"), 1)
        self.assertEqual(L.candidate_count(self.root), 0)

    def test_consolidate_per_namespace(self):
        L.create_namespace("proj-a", self.root)
        L.stage_learning(_pattern("A-lesson"), "fix_introduce", self.root, namespace="proj-a")
        merged = "# ns\n\n" + L.render_pattern(L._normalize_pattern(_pattern("A-lesson")))
        res = L.consolidate_apply(merged, self.root, namespace="proj-a")
        self.assertTrue(res["ok"])
        self.assertEqual(res["namespace"], "proj-a")
        self.assertEqual(len(L.list_patterns(root=self.root, namespace="proj-a")), 1)
        # default namespace untouched
        self.assertEqual(len(L.list_patterns(root=self.root)), 0)


class TestActiveNamespaceUnion(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = Path(self.tmp) / "apps" / "code-review-sage"
        store.ensure_layout(self.root)
        # seed a pattern in default (common) and one in proj-a
        L.consolidate_apply("# c\n\n" + L.render_pattern(L._normalize_pattern(_pattern("Default-lesson"))),
                            self.root)
        L.create_namespace("proj-a", self.root)
        L.consolidate_apply("# n\n\n" + L.render_pattern(L._normalize_pattern(_pattern("ProjA-lesson"))),
                            self.root, namespace="proj-a")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_default_only_active_by_default(self):
        _set_active(self.root, ["default"])
        titles = [p["title"] for p in L.list_patterns_for_review(self.root)]
        self.assertEqual(titles, ["Default-lesson"])

    def test_union_of_active_namespaces(self):
        _set_active(self.root, ["default", "proj-a"])
        titles = sorted(p["title"] for p in L.list_patterns_for_review(self.root))
        self.assertEqual(titles, ["Default-lesson", "ProjA-lesson"])

    def test_inactive_namespace_excluded(self):
        # proj-a active only -> default's pattern is NOT loaded
        _set_active(self.root, ["proj-a"])
        titles = [p["title"] for p in L.list_patterns_for_review(self.root)]
        self.assertEqual(titles, ["ProjA-lesson"])


class TestConfigDrivenSettings(unittest.TestCase):
    """The reviewer model + effort are read from the review config section."""

    def test_effort_defaults_to_max(self):
        with patch.object(review_pool, "_get_review_settings",
                          return_value={"model": None, "effort": "max"}):
            self.assertEqual(review_pool.reviewer_info()["effort"], "max")

    def test_config_effort_override(self):
        with patch.object(review_pool, "_get_review_settings",
                          return_value={"model": None, "effort": "high"}):
            self.assertEqual(review_pool.reviewer_info()["effort"], "high")

    def test_config_model_override_wins(self):
        # an explicit config model beats whatever the agent json pins.
        with patch.object(review_pool, "_get_review_settings",
                          return_value={"model": "example-model-1", "effort": "max"}):
            info = review_pool.reviewer_info()
            self.assertEqual(info["model"], "example-model-1")
            self.assertEqual(info["model_source"], "config")

    def test_no_config_model_uses_agent_default_source(self):
        # No model is named: the review session runs the reviewer agent's model, or
        # the host's default.
        with patch.object(review_pool, "_get_review_settings",
                          return_value={"model": None, "effort": "max"}):
            info = review_pool.reviewer_info()
            self.assertEqual(info["model_source"], "agent-default")
            self.assertEqual(info["model"], "")
            self.assertEqual(info["agent"], review_pool.REVIEW_AGENT)

    def test_invalid_effort_falls_back(self):
        # _get_review_settings sanitizes; simulate a bad stored value via a tmp config.
        tmp = tempfile.mkdtemp()
        try:
            root = Path(tmp) / "apps" / "code-review-sage"
            store.ensure_layout(root)
            cfg_path = store.data_dir(root) / "config.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"]["effort"] = "ludicrous"
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            with patch.object(store, "app_root", return_value=root):
                # An invalid stored effort is sanitized back to the default
                # (_DEFAULT_EFFORT = "" = inherit the model/provider default).
                self.assertEqual(review_pool._get_review_settings()["effort"],
                                 review_pool._DEFAULT_EFFORT)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
