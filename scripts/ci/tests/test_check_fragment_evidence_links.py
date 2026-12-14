# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Positive, negative and boundary cases for check-fragment-evidence-links.py (HISS-15)."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from scripts.ci.tests import symlink_test_support as links  # noqa: E402
from scripts.lib.safe_subprocess import run  # noqa: E402

_SPEC = importlib.util.spec_from_file_location(
    "check_fragment_evidence_links", ROOT / "scripts/ci/check-fragment-evidence-links.py"
)
assert _SPEC is not None and _SPEC.loader is not None
module = importlib.util.module_from_spec(_SPEC)
sys.modules["check_fragment_evidence_links"] = module
_SPEC.loader.exec_module(module)

import precommit_scope  # noqa: E402  # on sys.path once the hook module has loaded

LEGACY = "changelog.d/fixed/legacy.md"
FRESH = "changelog.d/added/fresh.md"
LIST_ENTRY = f"""\
[[exception]]
path = "{LEGACY}"
category = "A"
entered = 2026-12-09
reason = "Category A, interval to the stated expiry: written before the gate"
expires = 2027-01-31
"""
# The index fixture runs git without the caller's GIT_* and with no global or system config,
# so a hook run (GIT_INDEX_FILE set) never touches the caller's repository.
TRACKED = frozenset({"scripts/ci/tool.py"})
SCOPE_VARIABLES = ("PRE_COMMIT_FROM_REF", "PRE_COMMIT_TO_REF", "EVENT", "BASE_SHA")
NO_GIT_ENV = {
    **{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
}
# A Git fixture that a pre-push run of this suite cannot hand its own push range.
FIXTURE_ENV = {key: value for key, value in NO_GIT_ENV.items() if key not in SCOPE_VARIABLES}


class FragmentEvidenceLinkTests(unittest.TestCase):
    """Run the check against a throw-away repository root."""

    def setUp(self) -> None:
        # pre-commit exports the run's scope (PRE_COMMIT_FROM_REF on a pre-push or pull-request
        # run, EVENT and BASE_SHA in the workflow); main() reads them, so each test starts
        # without them and sets only the ones it exercises.
        environment = mock.patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        for name in SCOPE_VARIABLES:
            os.environ.pop(name, None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "scripts/ci").mkdir(parents=True)
        (self.root / "scripts/ci/tool.py").write_text("print('x')\n", encoding="utf-8")
        list_file = self.root / module.LIST_FILE
        list_file.parent.mkdir(parents=True)
        list_file.write_text(LIST_ENTRY, encoding="utf-8")

    def fragment(self, path: str, text: str) -> str:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return path

    def check(
        self, path: str, changed: frozenset[str] = frozenset(), from_ref: bool = False
    ) -> list[str]:
        with mock.patch.dict(os.environ, {"LINT_EXCEPTIONS_TODAY": "2026-12-09"}):
            found: list[str] = module.findings([path], self.root, changed, from_ref, TRACKED)
        return found

    def test_link_to_tracked_file_passes(self) -> None:
        path = self.fragment(FRESH, "- **CI:** adds [`tool.py`](scripts/ci/tool.py).\n")
        self.assertEqual([], self.check(path))
        anchored = self.fragment(
            FRESH, "- see [tool](./scripts/ci/tool.py#L1) and [ci](scripts/ci)\n"
        )
        self.assertEqual([], self.check(anchored))

    def test_fragment_without_evidence_link_is_refused(self) -> None:
        for text in (
            "- **CI:** adds a tool.\n",
            "- see [docs](https://example.org/tool) and [top](#top)\n",
            "- see [tool](scripts/ci/missing.py)\n",
            "- see [adr](../docs/adr/0001-x.md)\n",
            "- see [abs](/etc/hostname)\n",
            "- see [tool](scripts/ci/tool.py\n",
            "- see [tool]( scripts/ci/tool.py\n  more text)\n",
            "- see [tool](<scripts/ci/tool.py)\n",
            "- see [tool](scripts/ci/tool.py>)\n",
        ):
            with self.subTest(text=text):
                found = self.check(self.fragment(FRESH, text))
                self.assertEqual(1, len(found))
                self.assertIn("no link to tracked evidence", found[0])

    def test_complete_link_forms_pass(self) -> None:
        for text in (
            "- see [tool](<scripts/ci/tool.py>)\n",
            '- see [tool](scripts/ci/tool.py "the tool")\n',
            "- see [tool](scripts/ci/../ci/tool.py)\n",
        ):
            with self.subTest(text=text):
                self.assertEqual([], self.check(self.fragment(FRESH, text)))

    def test_file_outside_the_index_does_not_count(self) -> None:
        (self.root / "scripts/ci/local.txt").write_text("local\n", encoding="utf-8")
        path = self.fragment(FRESH, "- see [notes](scripts/ci/local.txt)\n")
        found = self.check(path)
        self.assertEqual(1, len(found))
        self.assertIn("no link to tracked evidence", found[0])
        staged = TRACKED | {"scripts/ci/local.txt"}
        with mock.patch.dict(os.environ, {"LINT_EXCEPTIONS_TODAY": "2026-12-09"}):
            self.assertEqual([], module.findings([path], self.root, frozenset(), False, staged))

    def test_indexed_target_must_exist_inside_the_repository(self) -> None:
        # An indexed path that is gone from disk, or an indexed symlink that leaves the
        # repository, is no evidence a reader can open.
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        secret = Path(outside.name) / "secret.txt"
        secret.write_text("outside\n", encoding="utf-8")
        links.skip_without_symlinks(self.root / "scripts/ci")
        (self.root / "scripts/ci/escape.txt").symlink_to(secret)
        (self.root / "scripts/ci/inside.txt").symlink_to(self.root / "scripts/ci/tool.py")
        tracked = TRACKED | {"scripts/ci/gone.py", "scripts/ci/escape.txt", "scripts/ci/inside.txt"}
        with mock.patch.dict(os.environ, {"LINT_EXCEPTIONS_TODAY": "2026-12-09"}):
            for name in ("gone.py", "escape.txt"):
                with self.subTest(target=name):
                    path = self.fragment(FRESH, f"- see [it](scripts/ci/{name})\n")
                    found = module.findings([path], self.root, frozenset(), False, tracked)
                    self.assertEqual(1, len(found))
                    self.assertIn("no link to tracked evidence", found[0])
            path = self.fragment(FRESH, "- see [it](scripts/ci/inside.txt)\n")
            self.assertEqual([], module.findings([path], self.root, frozenset(), False, tracked))

    def test_scan_is_bounded(self) -> None:
        # Unclosed brackets made the earlier pattern quadratic in the line length.
        flood = self.fragment(FRESH, "[" * (module.MAX_CHARS - 1) + "\n")
        started = time.monotonic()
        found = self.check(flood)
        # 0.2 ms here; the quadratic pattern took 1.6 s on this input (2026-12-09).
        self.assertLess(time.monotonic() - started, 0.25)
        self.assertIn("no link to tracked evidence", found[0])
        oversized = self.fragment(FRESH, "x" * (module.MAX_CHARS + 1))
        found = self.check(oversized)
        self.assertEqual(1, len(found))
        self.assertIn(f"more than {module.MAX_CHARS}", found[0])

    def test_listed_fragment_passes_while_unchanged(self) -> None:
        path = self.fragment(LEGACY, "- **CI:** an old claim.\n")
        self.assertEqual([], self.check(path))

    def test_changed_listed_fragment_must_leave_the_list(self) -> None:
        path = self.fragment(LEGACY, "- **CI:** an old claim, now [linked](scripts/ci/tool.py).\n")
        for found in (self.check(path, changed=frozenset({path})), self.check(path, from_ref=True)):
            with self.subTest(found=found):
                self.assertEqual(1, len(found))
                self.assertIn("changed while listed", found[0])

    def test_expired_entry_no_longer_exempts(self) -> None:
        path = self.fragment(LEGACY, "- **CI:** an old claim.\n")
        with mock.patch.dict(os.environ, {"LINT_EXCEPTIONS_TODAY": "2027-01-31"}):
            self.assertEqual([], module.findings([path], self.root, frozenset(), False, TRACKED))
        with mock.patch.dict(os.environ, {"LINT_EXCEPTIONS_TODAY": "2027-02-01"}):
            found = module.findings([path], self.root, frozenset(), False, TRACKED)
        self.assertEqual(1, len(found))
        self.assertIn("no link to tracked evidence", found[0])

    def test_staged_paths_lists_the_index(self) -> None:
        path = self.fragment(FRESH, "- **CI:** adds a tool.\n")
        with mock.patch.dict(os.environ, NO_GIT_ENV, clear=True):
            for argv in (["git", "init", "-q"], ["git", "add", "--", path]):
                result = run(argv, allowed_executables=("git",), cwd=self.root, timeout_seconds=30)
                self.assertEqual(0, result.returncode)
            self.assertEqual(frozenset({path}), module.staged_paths(self.root))
            self.assertEqual(frozenset({path}), module.index_paths(self.root))

    def run_main(
        self, paths: list[str], pull_request: frozenset[str] | None = frozenset()
    ) -> tuple[int, str]:
        out = io.StringIO()
        with (
            mock.patch.object(module, "ROOT", self.root),
            mock.patch.object(module, "staged_paths", return_value=frozenset()),
            mock.patch.object(module, "pull_request_changes", return_value=pull_request),
            mock.patch.object(module, "index_paths", return_value=TRACKED),
            mock.patch.dict(os.environ, {"LINT_EXCEPTIONS_TODAY": "2026-12-09"}),
            contextlib.redirect_stdout(out),
        ):
            code: int = module.main(paths)
        return code, out.getvalue()

    def test_main_prints_findings_and_sets_the_exit_code(self) -> None:
        self.assertEqual((0, ""), self.run_main([]))
        linked = self.fragment(FRESH, "- **CI:** adds [`tool.py`](scripts/ci/tool.py).\n")
        self.assertEqual((0, ""), self.run_main([linked]))
        bare = self.fragment("changelog.d/fixed/bare.md", "- **CI:** a claim.\n")
        code, out = self.run_main([bare])
        self.assertEqual(1, code)
        self.assertEqual(1, len(out.splitlines()))
        self.assertTrue(out.startswith(f"{bare}: no link to tracked evidence"))
        err = io.StringIO()
        with (
            mock.patch.object(module, "ROOT", self.root),
            mock.patch.object(module, "staged_paths", return_value=None),
            contextlib.redirect_stderr(err),
        ):
            self.assertEqual(2, module.main([bare]))
        self.assertIn("git diff --cached failed", err.getvalue())

    def test_whole_tree_pull_request_run_sees_an_edited_listed_fragment(self) -> None:
        # The workflow runs the whole tree when a pull request changes a hook input; the
        # pull request's own file list still marks the listed fragment as changed.
        path = self.fragment(LEGACY, "- **CI:** an old claim.\n")
        self.assertEqual((0, ""), self.run_main([path], frozenset({"scripts/ci/tool.py"})))
        code, out = self.run_main([path], frozenset({path}))
        self.assertEqual(1, code)
        self.assertTrue(out.startswith(f"{path}: changed while listed"))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(2, self.run_main([path], None)[0])
        self.assertIn("pull request file list unreadable", err.getvalue())

    def git(self, *args: str) -> str:
        """Run git in the fixture repository with a fixed identity."""
        argv = ["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid"]
        result = run(
            [*argv, *args],
            allowed_executables=("git",),
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout_seconds=30,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        return str(result.stdout).strip()

    def merged_push_range(self) -> tuple[str, str]:
        """A branch pushed before master edited a listed fragment, then merged master."""
        self.fragment(LEGACY, "- **CI:** an old claim.\n")
        self.git("init", "-q", "-b", "master")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")
        self.git("checkout", "-q", "-b", "topic")
        self.fragment(FRESH, "- **CI:** adds [`tool.py`](scripts/ci/tool.py).\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "topic")
        pushed = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "master")
        self.fragment(LEGACY, "- **CI:** an old claim, reworded on master.\n")
        self.git("commit", "-q", "-am", "master edits the listed fragment")
        self.git("update-ref", "refs/remotes/origin/master", "master")
        self.git("checkout", "-q", "topic")
        self.git("merge", "-q", "--no-edit", "master")
        return pushed, self.git("rev-parse", "HEAD")

    def test_push_range_counts_only_the_branch_own_fragment_edits(self) -> None:
        with mock.patch.dict(os.environ, FIXTURE_ENV, clear=True):
            pushed, merged = self.merged_push_range()
            push = {"PRE_COMMIT_FROM_REF": pushed, "PRE_COMMIT_TO_REF": merged}
            with mock.patch.dict(os.environ, push):
                # Master's own edit of the listed fragment came in with the merge.
                self.assertEqual((0, ""), self.run_main([LEGACY]))
            self.fragment(LEGACY, "- **CI:** an old claim, reworded on the branch.\n")
            self.git("commit", "-q", "-am", "branch edits the listed fragment")
            push["PRE_COMMIT_TO_REF"] = self.git("rev-parse", "HEAD")
            with mock.patch.dict(os.environ, push):
                code, out = self.run_main([LEGACY])
        self.assertEqual(1, code)
        self.assertTrue(out.startswith(f"{LEGACY}: changed while listed"))

    def test_a_range_without_a_default_branch_or_a_to_ref_counts_every_fragment(self) -> None:
        with mock.patch.dict(os.environ, FIXTURE_ENV, clear=True):
            pushed, merged = self.merged_push_range()
            self.git("update-ref", "-d", "refs/remotes/origin/master")
            for scope in (
                {"PRE_COMMIT_FROM_REF": pushed, "PRE_COMMIT_TO_REF": merged},
                {"PRE_COMMIT_FROM_REF": pushed},
            ):
                with self.subTest(scope=sorted(scope)), mock.patch.dict(os.environ, scope):
                    code, out = self.run_main([LEGACY])
                    self.assertEqual(1, code)
                    self.assertTrue(out.startswith(f"{LEGACY}: changed while listed"))

    def test_an_unreadable_push_range_is_an_error(self) -> None:
        err = io.StringIO()
        with mock.patch.dict(os.environ, FIXTURE_ENV, clear=True):
            self.merged_push_range()
            unknown = {"PRE_COMMIT_FROM_REF": "0" * 40, "PRE_COMMIT_TO_REF": "HEAD"}
            with mock.patch.dict(os.environ, unknown), contextlib.redirect_stderr(err):
                self.assertEqual(2, self.run_main([LEGACY])[0])
        self.assertIn("push range unreadable", err.getvalue())

    def test_local_run_does_not_import_the_ci_dependency(self) -> None:
        # precommit_scope imports PyYAML at module level; a local run sets no EVENT and must
        # not need it. A None entry in sys.modules makes that import fail, as a missing
        # PyYAML would.
        with mock.patch.dict(sys.modules, {"precommit_scope": None}):
            self.assertEqual(frozenset(), module.pull_request_changes())
            with mock.patch.dict(os.environ, {"EVENT": "pull_request"}):
                with self.assertRaises(ImportError):
                    module.pull_request_changes()

    def test_pull_request_changes_reads_the_workflow_base(self) -> None:
        base = "a" * 40
        with mock.patch.object(precommit_scope, "changed_files", return_value=[LEGACY]) as diff:
            with mock.patch.dict(os.environ, {"EVENT": "pull_request", "BASE_SHA": base}):
                self.assertEqual(frozenset({LEGACY}), module.pull_request_changes())
            diff.assert_called_once_with(base)
            with mock.patch.dict(os.environ, {"EVENT": "push", "BASE_SHA": base}):
                self.assertEqual(frozenset(), module.pull_request_changes())
            diff.assert_called_once_with(base)
        with mock.patch.object(precommit_scope, "changed_files", return_value=None):
            with mock.patch.dict(os.environ, {"EVENT": "pull_request", "BASE_SHA": ""}):
                self.assertIsNone(module.pull_request_changes())


if __name__ == "__main__":
    unittest.main()
