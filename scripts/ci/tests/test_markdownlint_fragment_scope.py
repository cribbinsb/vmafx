#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""The Markdown Lint job skips every fragment tree the pre-commit hook skips.

`.pre-commit-config.yaml` excludes `docs/rebase-notes.d/` (a fragment is a body-only
`##` section, so MD041 fires on every one). The `Markdown Lint` job of
`lint-and-format.yml` listed only `changelog.d/` and the ADR index fragments, so it
failed on master once a PR added a rebase-note fragment. Both lists must name the same
trees: each `keep -vE` filter of the job names every fragment directory.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import yaml  # type: ignore[import-untyped]  # no PyYAML stubs in the hook environment

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from scripts.docs.tests.test_render_at_landing import git, init_repository  # noqa: E402
from scripts.docs.tests.test_state_fragments import LEDGER, fragment, open_row  # noqa: E402
from scripts.lib.safe_subprocess import run  # noqa: E402

WORKFLOW = ROOT / ".github/workflows/lint-and-format.yml"
BASH = Path(shutil.which("bash") or "/bin/bash")
FRAGMENT_DIRS = ("docs/rebase-notes.d/", "docs/adr/_index_fragments/", "docs/state.d/")


def exclusion_filters(text: str) -> list[str]:
    """The `keep -vE '^(...)'` filters of the Markdown Lint job."""
    return re.findall(r"keep -vE '\^\((docs/adr/README[^']*)\)'", text)


class MarkdownLintFragmentScope(unittest.TestCase):
    def setUp(self) -> None:
        self.text = (ROOT / ".github/workflows/lint-and-format.yml").read_text(encoding="utf-8")

    def test_every_filter_names_every_fragment_dir(self) -> None:
        filters = exclusion_filters(self.text)
        self.assertGreaterEqual(len(filters), 4)
        for flt in filters:
            for d in FRAGMENT_DIRS:
                self.assertIn(d.replace(".", r"\."), flt, d)

    def test_pre_commit_excludes_the_same_dirs(self) -> None:
        cfg = (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
        for d in FRAGMENT_DIRS:
            self.assertIn(d, cfg)

    def test_state_rows_are_skipped_and_the_format_page_is_linted(self) -> None:
        # docs/state.d/_README.md is a page, a sibling fragment is one table row (ADR-3668).
        cfg = (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
        (hook,) = [
            line.split("exclude:", 1)[1].strip().strip("'")
            for line in cfg.splitlines()
            if "exclude:" in line and r"docs/state\.d/" in line
        ]
        patterns = [f"^({flt})" for flt in exclusion_filters(self.text)] + [hook]
        self.assertGreaterEqual(len(patterns), 5)
        for pattern in patterns:
            self.assertRegex("docs/state.d/T-EXAMPLE.md", pattern)
            self.assertNotRegex("docs/state.d/_README.md", pattern)
            self.assertNotRegex("docs/state.md", pattern)

    def test_filter_extraction_refuses_a_missing_dir(self) -> None:
        planted = "keep -vE '^(docs/adr/README\\.md|docs/adr/_index_fragments/)'"
        (flt,) = exclusion_filters(planted)
        self.assertNotIn(r"docs/rebase-notes\.d/", flt)


class PendingStateFragmentsAreLintedInTheLedger(unittest.TestCase):
    """The job's own detect step, run in a small repository (ADR-3668)."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="vmafx-md-scope-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "repo"
        for relative in (
            "scripts/docs/fragment-order.py",
            "scripts/docs/state_fragments.py",
            "scripts/ci/check-state-md-rows.sh",
        ):
            (self.root / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / relative, self.root / relative)
        shutil.copytree(ROOT / "scripts/lib", self.root / "scripts/lib")
        (self.root / "scripts/__init__.py").write_text("")
        (self.root / "docs/state.d").mkdir(parents=True)
        (self.root / "docs/state.d/_README.md").write_text("# format\n")
        (self.root / "docs/state.md").write_text(LEDGER)
        init_repository(self.root)
        self.commit("start")
        self.base = git(self.root, "rev-parse", "HEAD").stdout.strip()

    def commit(self, message: str) -> None:
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", message)

    def detect(self) -> tuple[int, list[str], str]:
        """Exit code, the files handed to markdownlint, and the log of the detect step."""
        job = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["markdownlint"]
        (script,) = [step["run"] for step in job["steps"] if step.get("id") == "detect"]
        output = self.root.parent / "output"
        output.write_text("")
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(
            GH_EVENT_NAME="push",
            PR_BASE_REF="",
            PUSH_BEFORE_SHA=self.base,
            GITHUB_OUTPUT=str(output),
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_SYSTEM=os.devnull,
        )
        result = run(
            [str(BASH), "-e", "-c", script],
            allowed_executables=(BASH,),
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
            timeout_seconds=120,
            check=False,
        )
        listed = output.read_text().split("files<<EOF\n")[-1].split("EOF")[0].split()
        return result.returncode, listed, f"{result.stdout}{result.stderr}"

    def test_a_row_with_a_bare_url_reaches_the_linter_in_the_ledger(self) -> None:
        row = open_row("T-NEW").replace("symptom", "see https://example.org/bare")
        (self.root / "docs/state.d/new.md").write_text(fragment("open", row))
        self.commit("add entry")
        code, listed, log = self.detect()
        self.assertEqual(code, 0, log)
        self.assertEqual(listed, ["docs/state.md"])
        self.assertIn(row, (self.root / "docs/state.md").read_text())

    def test_other_changed_pages_stay_in_the_list(self) -> None:
        (self.root / "docs/state.d/new.md").write_text(fragment("open", open_row("T-NEW")))
        (self.root / "docs/page.md").write_text("# Page\n")
        self.commit("add entry and page")
        code, listed, log = self.detect()
        self.assertEqual((code, listed), (0, ["docs/page.md", "docs/state.md"]), log)

    def test_without_a_pending_fragment_the_ledger_is_not_added(self) -> None:
        (self.root / "docs/page.md").write_text("# Page\n")
        self.commit("add page")
        code, listed, log = self.detect()
        self.assertEqual((code, listed), (0, ["docs/page.md"]), log)

    def test_a_fragment_that_does_not_apply_fails_the_step(self) -> None:
        (self.root / "docs/state.d/new.md").write_text("no header\n")
        self.commit("add broken entry")
        code, _, log = self.detect()
        self.assertNotEqual(code, 0, log)


if __name__ == "__main__":
    unittest.main()
