#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Checks that read rows of docs/state.md read the pending fragments too (ADR-3668).

Cases: the view holds a waiting row and not the row it replaces, with and
without git; a faulty fragment is refused; a waiting Metal-only row fails the
Metal report contract before the render; and no Python file names the ledger
without a recorded reason, so a new reader cannot miss the fragments unseen.
"""

from __future__ import annotations

import importlib.util
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from scripts.docs import state_fragments as sf  # noqa: E402 -- path set above

OLD_ROW = "| **T-OLD-OPEN** | still broken | `t` | me | 0.1 | none |"
LEDGER = f"""# State

_Updated: 2026-01-01 (older)._

## Open bugs

| Bug | Summary | Reproducer | Owner | Target | Notes |
|---|---|---|---|---|---|
{OLD_ROW}
"""
OWN = "works on a ledger of its own, or only names the path"
SCAN = "reads or skips the page as text and handles docs/state.d/ itself"
# Every Python file that names the ledger as a path and does not use the view.
KNOWN = {
    "ffmpeg-patches/test/check_input_contract.py": "skips the ledger page and docs/state.d/",
    "scripts/ci/check-old-org-refs.py": SCAN,
    "scripts/ci/check_python_dependency_locks.py": SCAN,
    "scripts/ci/check_render_on_master.py": "looks for commits that render the ledger",
    "scripts/ci/tests/test_check_old_org_refs.py": OWN,
    "scripts/ci/tests/test_check_render_on_master.py": OWN,
    "scripts/ci/tests/test_deliverables_render_only.py": OWN,
    "scripts/ci/tests/test_issue_reference_provenance.py": OWN,
    "scripts/ci/tests/test_markdownlint_fragment_scope.py": OWN,
    "scripts/ci/tests/test_open_render_pr.py": OWN,
    "scripts/ci/tests/test_pr_gates_merge_base.py": OWN,
    "scripts/ci/tests/test_python_dependency_locks.py": OWN,
    "scripts/dev/project_modernization_audit.py": "local listing with ledger line numbers, no gate",
    "scripts/dev/resolve-state-md-conflict.py": "repairs a conflict in the page itself",
    "scripts/dev/test-resolve-state-md-conflict.py": OWN,
    "scripts/dev/test_project_modernization_audit.py": OWN,
    "scripts/docs/mkdocs_math_hook.py": "names the built page",
    "scripts/docs/state_fragments.py": "defines the view",
    "scripts/docs/tests/test_check_math.py": OWN,
    "scripts/docs/tests/test_hardware_needs.py": "expects the ledger's name in a message",
    "scripts/docs/tests/test_search_scope.py": "names the built page",
    "scripts/docs/tests/test_state_fragments.py": "tests the render on the real page",
    "scripts/docs/tests/test_state_ledger_readers.py": OWN,
}
NAMED = re.compile(r"""["'/]state\.md["']""")


def unrecorded(files: dict[str, str], known: dict[str, str]) -> list[str]:
    """Files that name the ledger, do not read the view and have no recorded reason."""
    return sorted(
        path
        for path, text in files.items()
        if NAMED.search(text) and path not in known and "ledger_view(" not in text
    )


def load(relative: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location("reader_under_test", ROOT / relative)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Tree(unittest.TestCase):
    """A source tree without ``.git``, as in a release archive."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="vmafx-state-view-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / sf.FRAGMENTS).mkdir(parents=True)
        self.write_ledger(LEDGER)

    def write_ledger(self, text: str) -> None:
        (self.root / sf.LEDGER).write_text(text, encoding="utf-8")

    def add(self, name: str, row: str, header: str = "") -> None:
        text = f"---\nsection: open\n{header}---\n\n{row}\n"
        (self.root / sf.FRAGMENTS / name).write_text(text, encoding="utf-8")


class View(Tree):
    def test_without_fragments_it_is_the_ledger(self) -> None:
        self.assertEqual(sf.ledger_view(self.root), LEDGER)
        shutil.rmtree(self.root / sf.FRAGMENTS)
        self.assertEqual(sf.ledger_view(self.root), LEDGER)

    def test_waiting_rows_count_and_a_replaced_one_does_not(self) -> None:
        # By name the replacing fragment comes first; without git it still applies last.
        header = f"replaces: T-OLD-OPEN\nold-row: {sf.row_digest(OLD_ROW)}\n"
        self.add("a.md", "| **T-OLD-OPEN** | cause found | `t` | me | 0.1 | none |", header)
        self.add("b.md", "| **T-NEW** | symptom | `t` | me | 0.1 | none |")
        view = sf.ledger_view(self.root)
        self.assertIn("cause found", view)
        self.assertIn("**T-NEW**", view)
        self.assertNotIn("still broken", view)
        self.assertEqual((self.root / sf.LEDGER).read_text(encoding="utf-8"), LEDGER)

    def test_a_faulty_fragment_is_refused(self) -> None:
        self.add("short.md", "| **T-NEW** | symptom |")
        with self.assertRaisesRegex(sf.FragmentError, "2 cells"):
            sf.ledger_view(self.root)


class Readers(Tree):
    def failures(self, bug: str) -> int:
        """Failures of the Metal report contract while ``bug`` waits as a fragment."""
        shutil.copyfile(ROOT / sf.LEDGER, self.root / sf.LEDGER)
        for path in (ROOT / sf.FRAGMENTS).glob("*.md"):
            shutil.copyfile(path, self.root / sf.FRAGMENTS / path.name)
        cells = "**RC3 (Metal only)** symptom | `t` | ADR | 2026-12-25 | open"
        self.add("probe.md", f"| **{bug}** | {cells} |")
        module = load("core/test/test_metal_report_rows_contract.py")
        self.assertIn(bug, module.METAL_ONLY_ROW.findall(sf.ledger_view(self.root)))
        case = module.MetalReportRowsContract("test_every_open_metal_only_row_is_measured")
        result = unittest.TestResult()
        with mock.patch.object(module, "ROOT", self.root):
            case.run(result)
        return len(result.failures) + len(result.errors)

    def test_an_unmapped_metal_row_fails_before_the_render(self) -> None:
        self.assertEqual(self.failures("T-METAL-PROBE-2026-12-25"), 1)

    def test_every_file_that_names_the_ledger_is_recorded(self) -> None:
        paths = sf.git(ROOT, "ls-files", "*.py").splitlines()
        files = {p: (ROOT / p).read_text(encoding="utf-8") for p in paths if (ROOT / p).is_file()}
        self.assertEqual(unrecorded(files, KNOWN), [], "read the rows through ledger_view()")
        stale = [p for p in KNOWN if p in files and not NAMED.search(files[p])]
        self.assertEqual(stale, [], "these no longer name the ledger; drop them from KNOWN")

    def test_a_direct_read_is_found_and_the_view_is_not(self) -> None:
        direct = 'text = (ROOT / "docs" / "state.md").read_text()'
        viewed = 'text = ledger_view(ROOT)  # "docs/state.md"'
        files = {"new.py": direct, "viewed.py": viewed, "known.py": direct}
        self.assertEqual(unrecorded(files, {"known.py": "reason"}), ["new.py"])


if __name__ == "__main__":
    unittest.main()
