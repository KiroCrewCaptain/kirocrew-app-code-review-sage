"""The app reaches Kiro Crew only through public surfaces.

An app outside Kiro Crew cannot rely on a private gateway name: it moves with the
wheel, and the pinned tree then breaks silently on the first release that moves it.
So the app's code reaches the gateway through two public surfaces only:

* the App Kit context its hooks are handed (``ctx``), bound once in
  ``sage_lib/_host.py``;
* the backend SDK, ``kiro_crew.apps.backend_sdk``, which ``sage_lib/_host.py`` names
  by its one spelling and looks up by name (``sdk`` / ``require_sdk``).

So: no module has an ``import kiro_crew`` / ``from kiro_crew ...`` statement or an
``import_module("kiro_crew...")`` call outside the resolver; the only ``kiro_crew``
string in code is the SDK package name in the resolver; every name handed to
``sdk(...)`` is one the SDK publishes at or below the level the app requires; and
nothing reads the gateway's dashboard state or a private attribute off it.
"""

from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]
CODE_DIRS = ("backend", "sage_lib")
_RESOLVER = APP_ROOT / "sage_lib" / "_host.py"
_SDK = "kiro_crew.apps.backend_sdk"
_HOST_NAME = re.compile(r"kiro_crew(\.[A-Za-z_]+)*")


def _files() -> list[Path]:
    return sorted(p for d in CODE_DIRS for p in (APP_ROOT / d).rglob("*.py"))


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _imports(tree: ast.Module) -> list[str]:
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if a.name.split(".")[0] == "kiro_crew"]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module.split(".")[0] == "kiro_crew":
                found.append(node.module)
        elif isinstance(node, ast.Call):
            name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            if name in {"import_module", "__import__"} and node.args:
                arg = node.args[0]
                if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
                    found.append(f"<computed import at line {node.lineno}>")
                elif arg.value.split(".")[0] == "kiro_crew":
                    found.append(arg.value)
    return found


def _docstrings(tree: ast.Module) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                ids.add(id(body[0].value))
    return ids


def _sdk_names(tree: ast.Module) -> list[str]:
    """Every literal name handed to ``_host.sdk`` / ``require_sdk`` in *tree*."""
    names: list[str] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        if node.func.attr not in {"sdk", "require_sdk"}:
            continue
        if ast.unparse(node.func.value) not in {"_host", "_lib_host"}:
            continue
        if node.args and isinstance(node.args[0], ast.Constant):
            names.append(str(node.args[0].value))
    return names


class TestNoHostImports(unittest.TestCase):
    def test_no_module_imports_kiro_crew(self) -> None:
        files = _files()
        self.assertGreater(len(files), 20, "the scan found too few modules")
        for path in files:
            found = _imports(_tree(path))
            if path == _RESOLVER:
                # The resolver's one call is `importlib.import_module(SDK)`, on a name
                # this scan cannot see through.
                found = [f for f in found if not f.startswith("<computed import")]
            with self.subTest(module=path.relative_to(APP_ROOT).as_posix()):
                self.assertEqual(found, [])

    def test_the_only_host_name_is_the_backend_sdk_in_the_resolver(self) -> None:
        for path in _files():
            tree = _tree(path)
            allowed = _docstrings(tree)
            stray = [
                node.value
                for node in ast.walk(tree)
                if isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and _HOST_NAME.fullmatch(node.value)
                and id(node) not in allowed
            ]
            expected = [_SDK] if path == _RESOLVER else []
            with self.subTest(module=path.relative_to(APP_ROOT).as_posix()):
                self.assertEqual(stray, expected)

    def test_every_sdk_name_is_published_at_the_level_the_app_requires(self) -> None:
        from kiro_crew.apps import backend_sdk

        from code_review_sage.sage_lib import _host

        published = set(backend_sdk.__all__)
        levels = getattr(backend_sdk, "_EXPORT_LEVELS", {})
        seen: set[str] = set()
        for path in _files():
            for name in _sdk_names(_tree(path)):
                seen.add(name)
                with self.subTest(name=name, module=path.relative_to(APP_ROOT).as_posix()):
                    self.assertIn(name, published)
                    self.assertLessEqual(
                        levels.get(name, backend_sdk.BACKEND_SDK_LEVEL), _host.REQUIRED_SDK_LEVEL
                    )
        self.assertGreater(len(seen), 10, "the scan found too few SDK names")

    def test_the_resolver_has_no_host_import_of_its_own(self) -> None:
        tree = _tree(_RESOLVER)
        names = [
            a.name if isinstance(node, ast.Import) else (node.module or "")
            for node in tree.body
            if isinstance(node, (ast.Import, ast.ImportFrom))
            for a in (node.names if isinstance(node, ast.Import) else [None])  # type: ignore[list-item]
        ]
        self.assertEqual(
            sorted(n for n in names if n),
            ["__future__", "importlib", "os", "pathlib", "threading", "typing"],
        )

    def test_the_resolver_offers_no_lookup_of_an_arbitrary_module(self) -> None:
        from code_review_sage.sage_lib import _host

        self.assertFalse(hasattr(_host, "attr"))
        self.assertFalse(hasattr(_host, "module"))

    def test_nothing_reads_the_dashboard_state_or_a_private_attribute_of_it(self) -> None:
        private = re.compile(
            r"http_app|_slots\b|seed_conversation|mutate_folders|resumable_sid|state\.notify"
        )
        for path in _files():
            tree = _tree(path)
            docs = _docstrings(tree)
            code = "\n".join(
                ast.unparse(node)
                for node in tree.body
                if not (isinstance(node, ast.Expr) and id(node.value) in docs)
            )
            with self.subTest(module=path.relative_to(APP_ROOT).as_posix()):
                self.assertIsNone(private.search(code))

    def test_nothing_names_the_builtin_package(self) -> None:
        for path in _files():
            text = path.read_text(encoding="utf-8")
            with self.subTest(module=path.relative_to(APP_ROOT).as_posix()):
                self.assertNotIn("apps.builtins", text)


if __name__ == "__main__":
    unittest.main()
