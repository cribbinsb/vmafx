#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Contract tests for ``scripts/docs/agents_cochange_check.py``."""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.docs import agents_cochange_check as cochange  # noqa: E402
from scripts.lib.safe_subprocess import run as run_command  # noqa: E402

GIT = shutil.which("git") or "/usr/bin/git"
COMMIT_FLAGS = (
    "-c",
    "user.name=fixture",
    "-c",
    "user.email=fixture@example.invalid",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "core.hooksPath=/dev/null",
)
MAX_TEST_ENV_KEYS = 4_096

WORKFLOW = ".github/workflows/security-scans.yml"
GATE_SCRIPT = "scripts/ci/osv-lockfile-gate.py"
CONTRACT_TEST = "scripts/ci/test_security_workflow_contract.py"
TOPIC_PAGE = "scripts/ci/AGENTS.d/osv-lockfile-gate.md"


def isolate_pre_commit_env(test_case: unittest.TestCase) -> None:
    """Clear inherited ``PRE_COMMIT_*`` variables for the duration of ``test_case``."""
    test_case.enterContext(mock.patch.dict(os.environ))
    for key in tuple(os.environ)[:MAX_TEST_ENV_KEYS]:
        if key.startswith("PRE_COMMIT_"):
            del os.environ[key]


def make_page(paths: tuple[str, ...], invariant: str = "Gate contract holds.") -> str:
    """Render minimal valid ``AGENTS.d`` topic page content."""
    entries = "".join(f"  - {entry}\n" for entry in paths)
    return f"---\npaths:\n{entries}invariant: {invariant}\n---\n# Topic gate\n\nBody.\n"


class CochangeRepoFixture(unittest.TestCase):
    """Disposable Git repository fixture isolated from caller Git and hook variables."""

    def setUp(self) -> None:
        """Initialize an isolated temporary Git repository with one baseline commit."""
        isolate_pre_commit_env(self)
        temporary = tempfile.TemporaryDirectory(prefix="vmafx-agents-cochange-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.git("init", "--quiet", "-b", "master")
        self.write_file("scripts/ci/AGENTS.d/_index.md", "# CI notes\n\nShared rules.\n")
        self.write_file(WORKFLOW, "name: Security Scans\n")
        self.write_file(GATE_SCRIPT, "print('ok')\n")
        self.write_file(TOPIC_PAGE, make_page((GATE_SCRIPT, WORKFLOW)))
        self.git("add", "--", ".")
        self.base_sha = self.commit("baseline")

    def git_env(self) -> dict[str, str]:
        """Build a scrubbed Git environment ignoring caller global and system config."""
        environment = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        environment.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        environment["HOME"] = str(self.root)
        environment["XDG_CONFIG_HOME"] = str(self.root / ".config")
        return environment

    def git(self, *arguments: str) -> str:
        """Run ``git`` in ``self.root`` with isolated environment and return stdout."""
        result = run_command(
            (GIT, "-C", str(self.root), *arguments),
            allowed_executables=(GIT,),
            env=self.git_env(),
            capture_output=True,
            text=True,
            check=True,
            timeout_seconds=30.0,
        )
        return result.stdout.strip()

    def write_file(self, rel_path: str, content: str) -> Path:
        """Write UTF-8 text to ``self.root / rel_path``, creating parent directories."""
        target = self.root / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def commit(self, message: str) -> str:
        """Commit staged changes without caller hooks or signing and return HEAD SHA."""
        self.git(*COMMIT_FLAGS, "commit", "--quiet", "-m", message)
        return self.git("rev-parse", "HEAD")

    def run_check(
        self,
        *,
        root: Path | None = None,
        from_ref: str | None = None,
        to_ref: str | None = None,
    ) -> tuple[int, str, str]:
        """Invoke ``agents_cochange_check.main`` and return ``(rc, stdout, stderr)``."""
        overrides: dict[str, str] = {}
        if from_ref is not None:
            overrides["PRE_COMMIT_FROM_REF"] = from_ref
        if to_ref is not None:
            overrides["PRE_COMMIT_TO_REF"] = to_ref
        out, err = io.StringIO(), io.StringIO()
        target = self.root if root is None else root
        with (
            mock.patch.dict(os.environ, overrides),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            status = cochange.main(["--root", str(target)])
        return status, out.getvalue(), err.getvalue()


class PositiveCochangeTests(CochangeRepoFixture):
    """Positive cases: uncovered co-changed tests naming an explicit governed path fail."""

    def test_positive_pr_3770_shape_via_pre_commit_refs(self) -> None:
        """Editing the workflow and adding a test naming it without listing fails with exit 1."""
        self.write_file(WORKFLOW, "name: Security Scans\n# updated\n")
        self.write_file(CONTRACT_TEST, f'WORKFLOW = "{WORKFLOW}"\n')
        self.git("add", "--", WORKFLOW, CONTRACT_TEST)
        head_sha = self.commit("edit workflow and contract test")
        status, out, err = self.run_check(from_ref=self.base_sha, to_ref=head_sha)
        self.assertEqual(status, 1, err)
        self.assertEqual(out, "")
        self.assertIn(CONTRACT_TEST, err)
        self.assertIn(WORKFLOW, err)
        self.assertIn(TOPIC_PAGE, err)
        self.assertIn("python3 scripts/docs/agents_index.py --write scripts/ci", err)

    def test_positive_pathlib_join_and_shell_and_go_test_shapes(self) -> None:
        """All three test basename shapes and Path `/` segment joins are detected."""
        self.write_file(WORKFLOW, "name: Security Scans\n# v2\n")
        self.write_file(
            CONTRACT_TEST,
            'SECURITY_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "security-scans.yml"\n',
        )
        self.write_file("scripts/ci/tests/test-security.sh", f"grep -q name {WORKFLOW}\n")
        self.write_file("pkg/gate/security_test.go", f'const wf = "{WORKFLOW}"\n')
        self.git(
            "add",
            "--",
            WORKFLOW,
            CONTRACT_TEST,
            "scripts/ci/tests/test-security.sh",
            "pkg/gate/security_test.go",
        )
        head_sha = self.commit("three test shapes")
        status, _, err = self.run_check(from_ref=self.base_sha, to_ref=head_sha)
        self.assertEqual(status, 1, err)
        self.assertIn(CONTRACT_TEST, err)
        self.assertIn("scripts/ci/tests/test-security.sh", err)
        self.assertIn("pkg/gate/security_test.go", err)

    def test_positive_staged_mode_without_pre_commit_variables(self) -> None:
        """Staged index mode detects an uncovered co-changed test when ref vars are unset."""
        self.write_file(GATE_SCRIPT, "print('changed')\n")
        self.write_file("scripts/ci/tests/test_gate_cli.py", f'TARGET = "{GATE_SCRIPT}"\n')
        self.git("add", "--", GATE_SCRIPT, "scripts/ci/tests/test_gate_cli.py")
        status, out, err = self.run_check()
        self.assertEqual(status, 1, err)
        self.assertEqual(out, "")
        self.assertIn("scripts/ci/tests/test_gate_cli.py", err)
        self.assertIn(GATE_SCRIPT, err)
        self.assertIn(TOPIC_PAGE, err)


class NegativeCochangeTests(CochangeRepoFixture):
    """Negative cases: covered tests or unedited governed paths exit 0 cleanly."""

    def test_negative_test_explicitly_listed_in_paths(self) -> None:
        """Listing the test explicitly in `paths:` satisfies the check."""
        self.write_file(TOPIC_PAGE, make_page((GATE_SCRIPT, CONTRACT_TEST, WORKFLOW)))
        self.write_file(WORKFLOW, "name: Security Scans\n# changed\n")
        self.write_file(CONTRACT_TEST, f'WORKFLOW = "{WORKFLOW}"\n')
        self.git("add", "--", TOPIC_PAGE, WORKFLOW, CONTRACT_TEST)
        head_sha = self.commit("test listed")
        status, out, err = self.run_check(from_ref=self.base_sha, to_ref=head_sha)
        self.assertEqual(status, 0, err)
        self.assertEqual(out, "")
        self.assertEqual(err, "")

    def test_negative_test_covered_by_fnmatch_glob(self) -> None:
        """A page whose `paths:` glob covers the changed test file passes."""
        self.write_file(
            TOPIC_PAGE, make_page((GATE_SCRIPT, "scripts/ci/tests/test_*.py", WORKFLOW))
        )
        self.write_file(WORKFLOW, "name: Security Scans\n# changed\n")
        self.write_file("scripts/ci/tests/test_osv_contract.py", f'WF = "{WORKFLOW}"\n')
        self.git("add", "--", TOPIC_PAGE, WORKFLOW, "scripts/ci/tests/test_osv_contract.py")
        head_sha = self.commit("test covered by glob")
        status, out, err = self.run_check(from_ref=self.base_sha, to_ref=head_sha)
        self.assertEqual(status, 0, err)
        self.assertEqual(out, "")
        self.assertEqual(err, "")

    def test_negative_test_names_governed_path_not_in_change(self) -> None:
        """Naming a governed path that is untouched in the diff is not flagged."""
        self.write_file(GATE_SCRIPT, "print('only script changed')\n")
        self.write_file(CONTRACT_TEST, f'WORKFLOW = "{WORKFLOW}"\n')
        self.git("add", "--", GATE_SCRIPT, CONTRACT_TEST)
        head_sha = self.commit("workflow untouched")
        status, out, err = self.run_check(from_ref=self.base_sha, to_ref=head_sha)
        self.assertEqual(status, 0, err)
        self.assertEqual(out, "")
        self.assertEqual(err, "")

    def test_negative_underscore_pages_non_tests_and_partial_names_ignored(self) -> None:
        """`_area-*.md` files, non-test helpers and hyphen-prefixed filenames do not trigger."""
        self.write_file("scripts/ci/AGENTS.d/_area-gates.md", "# Gates\n\nGate pages.\n")
        self.write_file("osv-scanner.toml", "# config\n")
        self.write_file(TOPIC_PAGE, make_page(("osv-scanner.toml",)))
        self.write_file("scripts/ci/helper.py", 'CFG = "osv-scanner.toml"\n')
        self.write_file("scripts/ci/tests/test_canary.py", 'CFG = "canary-osv-scanner.toml"\n')
        self.git("add", "--", ".")
        head_sha = self.commit("underscore and partial name")
        status, _, err = self.run_check(from_ref=self.base_sha, to_ref=head_sha)
        self.assertEqual(status, 0, err)
        self.assertEqual(err, "")


class BoundaryCochangeTests(CochangeRepoFixture):
    """Boundary cases: empty diffs, staged mode, glob-only pages, caps and Git errors."""

    def test_boundary_empty_change_prints_note_and_exits_zero(self) -> None:
        """Empty staged set (`--all-files` mode) and empty ref range print note and exit 0."""
        status, out, err = self.run_check(from_ref="", to_ref="")
        self.assertEqual(status, 0, err)
        self.assertEqual(err, "")
        self.assertEqual(len(out.splitlines()), 1)
        self.assertIn("no diff to compare", out)
        self.assertIn("pull-request runs", out)
        status_ref, out_ref, err_ref = self.run_check(from_ref=self.base_sha, to_ref=self.base_sha)
        self.assertEqual(status_ref, 0, err_ref)
        self.assertIn("no diff to compare", out_ref)

    def test_boundary_staged_mode_clean_when_page_covers_test(self) -> None:
        """Staged mode without `PRE_COMMIT_*` passes once the page lists the staged test."""
        self.write_file(TOPIC_PAGE, make_page((GATE_SCRIPT, CONTRACT_TEST, WORKFLOW)))
        self.write_file(WORKFLOW, "name: Security Scans\n# staged\n")
        self.write_file(CONTRACT_TEST, f'WORKFLOW = "{WORKFLOW}"\n')
        self.git("add", "--", TOPIC_PAGE, WORKFLOW, CONTRACT_TEST)
        status, out, err = self.run_check()
        self.assertEqual(status, 0, err)
        self.assertEqual(out, "")
        self.assertEqual(err, "")

    def test_boundary_page_with_only_glob_entries(self) -> None:
        """A page whose `paths:` holds only wildcard globs has no explicit paths to trigger."""
        self.write_file(TOPIC_PAGE, make_page((".github/workflows/*.yml", "scripts/ci/[o]sv-*.py")))
        self.write_file(WORKFLOW, "name: Security Scans\n# glob only\n")
        self.write_file(CONTRACT_TEST, f'WORKFLOW = "{WORKFLOW}"\n')
        self.git("add", "--", TOPIC_PAGE, WORKFLOW, CONTRACT_TEST)
        head_sha = self.commit("glob-only page")
        status, out, err = self.run_check(from_ref=self.base_sha, to_ref=head_sha)
        self.assertEqual(status, 0, err)
        self.assertEqual(out, "")
        self.assertEqual(err, "")

    def test_boundary_root_level_agents_d_omits_directory_argument(self) -> None:
        """A root-level `AGENTS.d/<slug>.md` finding recommends `--write` with no trailing dir."""
        self.write_file("AGENTS.d/root-gate.md", make_page((WORKFLOW,)))
        self.write_file(WORKFLOW, "name: Security Scans\n# root page\n")
        self.write_file(CONTRACT_TEST, f'WORKFLOW = "{WORKFLOW}"\n')
        self.git("add", "--", "AGENTS.d/root-gate.md", WORKFLOW, CONTRACT_TEST)
        status, _, err = self.run_check()
        self.assertEqual(status, 1, err)
        self.assertIn("(`python3 scripts/docs/agents_index.py --write`)", err)

    def test_boundary_caps_exceeded_fail_closed_with_exit_two(self) -> None:
        """Exceeding `MAX_CHANGED_FILES`, `MAX_PAGES`, `MAX_PAGE_ENTRIES` or `MAX_FILE_BYTES` exits 2."""
        self.write_file("scripts/ci/AGENTS.d/extra.md", make_page((GATE_SCRIPT, WORKFLOW)))
        self.write_file(WORKFLOW, "name: Security Scans\n# cap check\n")
        self.write_file(CONTRACT_TEST, f'WORKFLOW = "{WORKFLOW}"\n')
        self.git("add", "--", "scripts/ci/AGENTS.d/extra.md", WORKFLOW, CONTRACT_TEST)
        for attr in ("MAX_CHANGED_FILES", "MAX_PAGES", "MAX_PAGE_ENTRIES", "MAX_FILE_BYTES"):
            with self.subTest(cap=attr), mock.patch.object(cochange, attr, 1):
                status, _, err = self.run_check()
                self.assertEqual(status, 2, err)
                self.assertIn(attr, err)

    def test_boundary_git_failure_and_malformed_front_matter_exit_two(self) -> None:
        """Git errors, invalid refs and malformed front matter fail closed with exit 2."""
        with tempfile.TemporaryDirectory(prefix="vmafx-not-git-") as plain_dir:
            status, _, err = self.run_check(root=Path(plain_dir))
            self.assertEqual(status, 2)
            self.assertNotEqual(err.strip(), "")
        for from_ref, to_ref in (("deadbeef" * 5, self.base_sha), ("--bad", self.base_sha)):
            with self.subTest(from_ref=from_ref):
                status, _, err = self.run_check(from_ref=from_ref, to_ref=to_ref)
                self.assertEqual(status, 2)
                self.assertNotEqual(err.strip(), "")
        self.write_file(TOPIC_PAGE, "# Missing front matter\n")
        self.git("add", "--", TOPIC_PAGE)
        status, _, err = self.run_check()
        self.assertEqual(status, 2)
        self.assertIn("front-matter", err)


class MergeCochangeTests(CochangeRepoFixture):
    """Merge commits: only the resolution set is checked, as ``pre-commit`` selects it."""

    def start_merge_bringing_a_violation(self) -> None:
        """Merge a ``master`` side that adds an uncovered test naming a changed governed path."""
        self.write_file(GATE_SCRIPT, "print('master side')\n")
        self.write_file("scripts/ci/tests/test_gate_cli.py", f'TARGET = "{GATE_SCRIPT}"\n')
        self.git("add", "--", GATE_SCRIPT, "scripts/ci/tests/test_gate_cli.py")
        self.commit("master side")
        self.git("checkout", "--quiet", "-b", "feature", self.base_sha)
        self.write_file("README.md", "feature side\n")
        self.git("add", "--", "README.md")
        self.commit("feature side")
        self.git(*COMMIT_FLAGS, "merge", "--quiet", "--no-commit", "--no-ff", "master")

    def test_merge_resolution_edit_skips_the_other_side_changes(self) -> None:
        """A page edited in the resolution is not checked against what ``master`` brought."""
        self.start_merge_bringing_a_violation()
        self.write_file(TOPIC_PAGE, make_page((GATE_SCRIPT, WORKFLOW), "Merged contract."))
        self.git("add", "--", TOPIC_PAGE)
        status, out, err = self.run_check()
        self.assertEqual(status, 0, err)
        self.assertEqual((out, err), ("", ""))

    def test_merge_resolution_editing_a_test_skips_the_other_side_changes(self) -> None:
        """A test edited in the resolution runs the hook without charging it ``master``'s test."""
        self.start_merge_bringing_a_violation()
        self.write_file("scripts/ci/tests/test_unrelated.py", 'NAME = "unrelated"\n')
        self.git("add", "--", "scripts/ci/tests/test_unrelated.py")
        status, out, err = self.run_check()
        self.assertEqual(status, 0, err)
        self.assertEqual((out, err), ("", ""))

    def test_merge_resolution_adding_an_uncovered_test_still_fails(self) -> None:
        """A test the resolution itself adds is checked; the other side's test is not."""
        self.start_merge_bringing_a_violation()
        self.write_file(WORKFLOW, "name: Security Scans (merged)\n")
        self.write_file("scripts/ci/tests/test_gate_merge.py", f'TARGET = "{WORKFLOW}"\n')
        self.git("add", "--", WORKFLOW, "scripts/ci/tests/test_gate_merge.py")
        status, _, err = self.run_check()
        self.assertEqual(status, 1, err)
        self.assertIn("scripts/ci/tests/test_gate_merge.py", err)
        self.assertNotIn("scripts/ci/tests/test_gate_cli.py", err)

    def test_merge_without_resolution_edits_is_an_empty_change(self) -> None:
        """A clean merge with nothing of its own prints the empty-diff note and exits 0."""
        self.start_merge_bringing_a_violation()
        status, out, err = self.run_check()
        self.assertEqual(status, 0, err)
        self.assertEqual(out.strip(), cochange.EMPTY_DIFF_MESSAGE)

    def test_merge_head_naming_no_commit_fails_closed(self) -> None:
        """A ``MERGE_HEAD`` that holds no commit id exits 2 instead of guessing a scope."""
        self.write_file(GATE_SCRIPT, "print('changed')\n")
        self.git("add", "--", GATE_SCRIPT)
        (self.root / ".git" / "MERGE_HEAD").write_text("not-a-commit\n", encoding="utf-8")
        status, _, err = self.run_check()
        self.assertEqual(status, 2)
        self.assertIn("MERGE_HEAD", err)


class PushRangeCochangeTests(CochangeRepoFixture):
    """Push ranges: what a merged ``master`` brought is checked on ``master``, not in the push."""

    def push_over_a_master_merge(self) -> tuple[str, str, str]:
        """Return ``(remote head, master, merge)`` for a feature that merged a violating master."""
        self.write_file(GATE_SCRIPT, "print('master side')\n")
        self.write_file("scripts/ci/tests/test_gate_cli.py", f'TARGET = "{GATE_SCRIPT}"\n')
        self.git("add", "--", GATE_SCRIPT, "scripts/ci/tests/test_gate_cli.py")
        master_sha = self.commit("master side")
        self.git("checkout", "--quiet", "-b", "feature", self.base_sha)
        self.write_file("README.md", "feature side\n")
        self.git("add", "--", "README.md")
        remote_head = self.commit("feature side")
        self.git(*COMMIT_FLAGS, "merge", "--quiet", "--no-edit", "master")
        return remote_head, master_sha, self.git("rev-parse", "HEAD")

    def test_push_range_skips_what_the_master_merge_brought(self) -> None:
        """A push of a clean ``master`` merge has nothing of its own to check."""
        remote_head, master_sha, merge_sha = self.push_over_a_master_merge()
        self.git("update-ref", "refs/remotes/origin/master", master_sha)
        status, out, err = self.run_check(from_ref=remote_head, to_ref=merge_sha)
        self.assertEqual(status, 0, err)
        self.assertEqual(out.strip(), cochange.EMPTY_DIFF_MESSAGE)

    def test_push_range_own_commit_after_the_merge_still_fails(self) -> None:
        """A violation the branch adds after the merge is reported; master's test is not."""
        remote_head, master_sha, _ = self.push_over_a_master_merge()
        self.git("update-ref", "refs/remotes/origin/master", master_sha)
        self.write_file(WORKFLOW, "name: Security Scans (feature)\n")
        self.write_file("scripts/ci/tests/test_gate_push.py", f'TARGET = "{WORKFLOW}"\n')
        self.git("add", "--", WORKFLOW, "scripts/ci/tests/test_gate_push.py")
        head_sha = self.commit("feature workflow test")
        status, _, err = self.run_check(from_ref=remote_head, to_ref=head_sha)
        self.assertEqual(status, 1, err)
        self.assertIn("scripts/ci/tests/test_gate_push.py", err)
        self.assertNotIn("scripts/ci/tests/test_gate_cli.py", err)

    def test_push_range_prefers_origin_head_over_a_stale_master_ref(self) -> None:
        """``origin/HEAD`` names the default branch even when ``origin/master`` lags behind."""
        remote_head, master_sha, merge_sha = self.push_over_a_master_merge()
        self.git("update-ref", "refs/remotes/origin/master", self.base_sha)
        self.git("update-ref", "refs/remotes/origin/HEAD", master_sha)
        status, out, err = self.run_check(from_ref=remote_head, to_ref=merge_sha)
        self.assertEqual(status, 0, err)
        self.assertEqual(out.strip(), cochange.EMPTY_DIFF_MESSAGE)

    def test_push_range_without_a_default_branch_ref_checks_the_whole_range(self) -> None:
        """With no ``origin`` default-branch ref the whole range counts, as before."""
        remote_head, _, merge_sha = self.push_over_a_master_merge()
        status, _, err = self.run_check(from_ref=remote_head, to_ref=merge_sha)
        self.assertEqual(status, 1, err)
        self.assertIn("scripts/ci/tests/test_gate_cli.py", err)


if __name__ == "__main__":
    unittest.main()
