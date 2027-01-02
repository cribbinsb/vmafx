#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""A state change is one new file, applied to docs/state.md at landing (ADR-3668).

Cases: a row lands at the top of its section's table, `replaces:` moves a row
and refuses one that changed since the fragment was written,
a malformed or colliding fragment is refused, the row gate runs on the result,
two branches that each add a fragment merge without a conflict while two direct
edits do not, the render consumes its fragments, and the real ledger takes a
row in every section.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import state_fragments as sf

from scripts.docs.tests.test_render_at_landing import git, init_repository, python, shallow_clone

ROOT = Path(__file__).resolve().parents[3]
LEDGER = """# State

_Updated: 2026-01-01 (older)._

## Open bugs

| **T-OLD-OPEN** | still broken | `t` | me | 2026-01-01 | open |

| Bug | Summary | Reproducer | Owner | Target |
|---|---|---|---|---|
| **T-OLD-TABLE** | from before the list | `t` | me | 0.1 |

## Deferred (waiting on external dataset access)

| Bug ID | What | Trigger |

## Recently closed

| ID and symptom | Resolution | Source | Branch or PR | Date | Status |
| --- | --- | --- | --- | --- | --- |
| **T-OLD-CLOSED** | done | ADR | PR #1 | 2026-01-01 | closed |

## Confirmed not-affected (or already-fixed upstream of the fork's master)

| Report | Verdict | Verification |
|---|---|---|

## Deferred (waiting on external trigger)

| ID | Item | Why deferred | Trigger to start |
|---|---|---|---|
"""


def open_row(bug: str) -> str:
    return f"| **{bug}** | symptom | `t` | me | 2026-12-24 | open |"


def table_row(bug: str) -> str:
    """A row of the older five-column table under "Open bugs"."""
    return f"| **{bug}** | symptom | `t` | me | 0.1 |"


def closed_row(bug: str) -> str:
    return f"| **{bug}** | fixed | ADR | PR #2 | 2026-12-24 | closed |"


def ledger_row(bug: str) -> str:
    """The row of ``bug`` in the small ledger, or the open row a test adds for it."""
    return next((line for line in LEDGER.split("\n") if sf.row_id(line) == bug), open_row(bug))


def fragment(section: str, row: str, replaces: str = "", updated: str = "", old: str = "") -> str:
    """A fragment; ``old`` is the replaced row it was written against."""
    header = f"---\nsection: {section}\n"
    if replaces:
        digest = sf.row_digest(old or ledger_row(replaces))
        header += f"replaces: {replaces}\nold-row: {digest}\n"
    return header + "---\n\n" + (f"{updated}\n\n" if updated else "") + row + "\n"


def apply(*contents: str, ledger: str = LEDGER) -> str:
    parsed = [sf.parse_fragment(f"f{i}.md", text) for i, text in enumerate(contents)]
    return str(sf.apply_all(ledger, parsed))


class Apply(unittest.TestCase):
    def test_a_row_lands_at_the_top_of_its_table(self) -> None:
        result = apply(fragment("open", open_row("T-NEW")))
        self.assertIn(f"## Open bugs\n\n{open_row('T-NEW')}\n| **T-OLD-OPEN**", result)
        result = apply(fragment("closed", closed_row("T-NEW")))
        self.assertIn(f"| --- |\n{closed_row('T-NEW')}\n| **T-OLD-CLOSED**", result)

    def test_updated_line_goes_above_the_newest(self) -> None:
        line = "_Updated: 2026-12-24 (new)._"
        result = apply(fragment("open", open_row("T-NEW"), updated=line))
        self.assertIn(f"{line}\n\n_Updated: 2026-01-01 (older)._", result)

    def test_replaces_moves_an_open_row_to_closed(self) -> None:
        result = apply(fragment("closed", closed_row("T-OLD-OPEN"), replaces="T-OLD-OPEN"))
        self.assertNotIn("still broken", result)
        self.assertEqual(result.count("**T-OLD-OPEN**"), 1)
        self.assertGreater(result.index("**T-OLD-OPEN**"), result.index("## Recently closed"))

    def test_a_table_without_separator_takes_a_row(self) -> None:
        result = apply(fragment("deferred-dataset", "| **T-DATA** | what | when |"))
        self.assertIn("| Bug ID | What | Trigger |\n| **T-DATA** | what | when |", result)

    def test_a_list_without_header_takes_a_row_of_six_cells(self) -> None:
        with self.assertRaisesRegex(sf.FragmentError, "have 6"):
            apply(fragment("open", table_row("T-FIVE")))
        kept = table_row("T-OLD-TABLE").replace("symptom", "seen again")
        result = apply(fragment("open", kept, replaces="T-OLD-TABLE"))
        self.assertIn(f"|---|---|---|---|---|\n{kept}\n", result)

    def test_the_live_list_outlives_its_last_row(self) -> None:
        close = fragment("closed", closed_row("T-OLD-OPEN"), replaces="T-OLD-OPEN")
        after = "\n\n| Bug | Summary |"
        for new in ("T-NEW", "T-OLD-OPEN"):
            old = "" if new == "T-NEW" else new
            first = [] if old else [close]
            row = open_row(new)
            result = apply(*first, fragment("open", row, replaces=old))
            self.assertIn(f"## Open bugs\n\n{row}{after}", result)
        with self.assertRaisesRegex(sf.FragmentError, "have 6"):
            apply(close, fragment("open", table_row("T-FIVE")))

    def test_an_open_section_without_any_table_takes_a_row(self) -> None:
        start = LEDGER.index("| **T-OLD-OPEN**")
        end = LEDGER.index("## Deferred (waiting on external dataset")
        row = open_row("T-NEW")
        for between, below in (("", "## Deferred"), ("Prose.\n\n", "Prose.\n")):
            ledger = LEDGER[:start] + between + LEDGER[end:]
            result = apply(fragment("open", row), ledger=ledger)
            self.assertIn(f"## Open bugs\n\n{row}\n\n{below}", result)
        ledger = LEDGER.replace(LEDGER[start - 1 : end], "Prose.\n\n")
        result = apply(fragment("open", row), ledger=ledger)
        self.assertIn(f"## Open bugs\n\n{row}\n\nProse.\n", result)

    def test_a_moved_row_takes_the_shape_of_its_new_section(self) -> None:
        text = fragment("closed", table_row("T-OLD-OPEN"), replaces="T-OLD-OPEN")
        with self.assertRaisesRegex(sf.FragmentError, "rows of section closed have 6"):
            apply(text)

    def test_add_then_close_in_one_render(self) -> None:
        result = apply(
            fragment("open", open_row("T-NEW")),
            fragment("closed", closed_row("T-NEW"), replaces="T-NEW"),
        )
        self.assertEqual(result.count("**T-NEW**"), 1)

    def test_an_escaped_pipe_is_one_cell(self) -> None:
        row = "| **T-PIPE** | a \\| b | `t` | me | 2026-12-24 | open |"
        self.assertIn(row, apply(fragment("open", row)))

    def test_the_same_updated_line_is_not_added_twice(self) -> None:
        line = "_Updated: 2026-12-24 (two bugs)._"
        result = apply(
            fragment("open", open_row("T-ONE"), updated=line),
            fragment("open", open_row("T-TWO"), updated=line),
        )
        self.assertEqual(result.count(line), 1)

    def test_windows_line_ends_are_read(self) -> None:
        text = fragment("open", open_row("T-NEW"))
        self.assertEqual(
            sf.parse_fragment("f.md", text.replace("\n", "\r\n")), sf.parse_fragment("f.md", text)
        )


class Refuse(unittest.TestCase):
    def refused(self, needle: str, *contents: str) -> None:
        with self.assertRaisesRegex(sf.FragmentError, needle):
            apply(*contents)

    def test_header_and_body(self) -> None:
        row = open_row("T-X")
        self.refused("header block", row)
        self.refused("section must be", fragment("opne", row))
        self.refused("keys are", "---\nsection: open\ncloses: T-X\n---\n" + row)
        self.refused("exactly one", fragment("open", row + "\n" + open_row("T-Y")))
        self.refused("exactly one", fragment("open", ""))
        self.refused("exactly one", fragment("open", "| **T-X** | unterminated"))
        self.refused("bug id", fragment("open", "| no id | a | b | c | d |"))
        self.refused("replaces must", fragment("open", row, replaces="T-A, T-B"))
        self.refused("carriage return", fragment("open", row.replace("symptom", "a\rb")))

    def test_cell_count_at_the_boundary(self) -> None:
        self.refused("5 cells", fragment("open", "| **T-X** | a | b | c | d |"))
        self.refused("7 cells", fragment("open", "| **T-X** | a | b | c | d | e | f |"))

    def test_an_id_that_has_a_row_needs_replaces(self) -> None:
        self.refused("add 'replaces: T-OLD-OPEN'", fragment("closed", closed_row("T-OLD-OPEN")))

    def test_replaces_must_name_a_row(self) -> None:
        self.refused("has 0 rows", fragment("closed", closed_row("T-X"), replaces="T-GONE"))

    def test_replaces_refuses_an_id_with_two_rows(self) -> None:
        twice = LEDGER.replace(
            "| **T-OLD-CLOSED**", f"{closed_row('T-OLD-OPEN')}\n| **T-OLD-CLOSED**"
        )
        move = fragment("closed", closed_row("T-OLD-OPEN"), replaces="T-OLD-OPEN")
        with self.assertRaisesRegex(sf.FragmentError, "has 2 rows"):
            apply(move, ledger=twice)

    def test_a_changed_row_is_not_overwritten(self) -> None:
        move = fragment("closed", closed_row("T-OLD-OPEN"), replaces="T-OLD-OPEN")
        newer = LEDGER.replace("still broken", "still broken, cause found")
        digest = sf.row_digest(ledger_row("T-OLD-OPEN").replace("broken", "broken, cause found"))
        with self.assertRaisesRegex(sf.FragmentError, f"changed since.*'old-row: {digest}'"):
            apply(move, ledger=newer)

    def test_replaces_needs_the_digest_and_the_refusal_prints_it(self) -> None:
        digest = sf.row_digest(ledger_row("T-OLD-OPEN"))
        row = closed_row("T-OLD-OPEN")
        bare = f"---\nsection: closed\nreplaces: T-OLD-OPEN\n---\n{row}\n"
        self.refused(f"without old-row.*'old-row: {digest}'", bare)
        self.refused("without old-row", bare.replace("---\n|", "old-row:\n---\n|"))
        self.refused("goes with replaces", bare.replace("replaces: T-OLD-OPEN", "old-row: 0"))

    def test_a_row_of_an_older_table_keeps_its_number_of_cells(self) -> None:
        # Six cells are the live list's: the row leaves the old table for the list.
        wide = open_row("T-OLD-TABLE")
        result = apply(fragment("open", wide, replaces="T-OLD-TABLE"))
        self.assertIn(f"## Open bugs\n\n{wide}\n| **T-OLD-OPEN**", result)
        self.assertEqual(result.count("**T-OLD-TABLE**"), 1)
        wider = "| **T-OLD-TABLE** | a | b | c | d | e | f |"
        self.refused("7 cells", fragment("open", wider, replaces="T-OLD-TABLE"))

    def test_two_fragments_may_not_replace_one_row(self) -> None:
        move = fragment("closed", closed_row("T-OLD-OPEN"), replaces="T-OLD-OPEN")
        self.refused("both replace T-OLD-OPEN", move, move)


class Repository(unittest.TestCase):
    """A temporary repository that holds the scripts, the gate and a small ledger."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="vmafx-state-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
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
        (self.root / "docs/state.d/_README.md").write_text("# not a fragment\n")
        (self.root / "docs/state.md").write_text(LEDGER)
        init_repository(self.root)
        self.commit("start")

    def commit(self, message: str) -> None:
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", message)

    def add(self, name: str, content: str) -> None:
        (self.root / "docs/state.d" / name).write_text(content)
        self.commit(f"add {name}")

    def run_mode(self, *args: str) -> tuple[int, str]:
        result = python(self.root, "state_fragments.py", *args)
        return result.returncode, f"{result.stdout}{result.stderr}"

    def ledger(self) -> str:
        return (self.root / "docs/state.md").read_text()

    def branches(self, change: Callable[[str], None]) -> int:
        """Two branches from master each run `change`; the exit code of their merge."""
        for bug in ("T-LEFT", "T-RIGHT"):
            git(self.root, "switch", "-q", "-c", bug, "master")
            change(bug)
        return git(self.root, "merge", "--no-edit", "T-LEFT", check=False).returncode

    def test_two_branches_adding_an_entry_merge(self) -> None:
        def add_fragment(bug: str) -> None:
            updated = f"_Updated: 2026-12-24 ({bug})._"
            self.add(f"{bug}.md", fragment("open", open_row(bug), updated=updated))

        self.assertEqual(self.branches(add_fragment), 0)
        self.assertEqual(self.run_mode("--write")[0], 0)
        for bug in ("T-LEFT", "T-RIGHT"):
            self.assertEqual(self.ledger().count(f"**{bug}**"), 1)

    def test_two_direct_edits_conflict(self) -> None:
        def edit_ledger(bug: str) -> None:
            text = apply(fragment("open", open_row(bug)), ledger=self.ledger())
            (self.root / "docs/state.md").write_text(text)
            self.commit(f"edit {bug}")

        self.assertNotEqual(self.branches(edit_ledger), 0)

    def test_render_takes_the_oldest_first_and_consumes(self) -> None:
        self.add("z-first.md", fragment("open", open_row("T-FIRST")))
        self.add("a-second.md", fragment("open", open_row("T-SECOND")))
        self.assertEqual(self.run_mode("--check")[0], 1)
        self.assertEqual(self.run_mode("--write")[0], 0)
        rendered = self.ledger()
        self.assertLess(rendered.index("T-SECOND"), rendered.index("T-FIRST"))
        left = sorted(p.name for p in (self.root / "docs/state.d").iterdir())
        self.assertEqual(left, ["_README.md"])
        self.assertEqual(self.run_mode("--write")[0], 0)
        self.assertEqual(self.ledger(), rendered)
        self.assertEqual(self.run_mode("--check")[0], 0)

    def test_lint_runs_the_row_gate_on_the_result_and_writes_nothing(self) -> None:
        self.add("wrong.md", fragment("open", "| **T-WRONG** | a | b | c | 2026-12-24 | closed |"))
        code, out = self.run_mode("--lint")
        self.assertEqual(code, 1, out)
        self.assertIn("check-state-md-rows", out)
        self.assertEqual(self.ledger(), LEDGER)
        self.assertEqual(self.run_mode("--write")[0], 1)
        self.assertTrue((self.root / "docs/state.d/wrong.md").is_file())

    def shallow_clone(self) -> Path:
        temporary = tempfile.TemporaryDirectory(prefix="vmafx-state-shallow-")
        self.addCleanup(temporary.cleanup)
        clone = Path(temporary.name) / "clone"
        shallow_clone(self.root, clone)
        return clone

    def test_lint_passes_in_a_shallow_clone_and_says_which_order_it_used(self) -> None:
        # The Docs job checks out one commit. "a-" closes the bug "z-" opened.
        self.add("z-open.md", fragment("open", open_row("T-NEW")))
        self.add("a-close.md", fragment("closed", closed_row("T-NEW"), replaces="T-NEW"))
        clone = self.shallow_clone()
        result = python(clone, "state_fragments.py", "--lint")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("2 pending fragment(s) pass (no history", result.stdout)
        self.assertNotIn("shallow", self.run_mode("--lint")[1])

    def test_an_id_is_freed_before_another_fragment_takes_it(self) -> None:
        ledger = apply(fragment("open", open_row("T-A")), fragment("open", open_row("T-B")))
        frees = fragment("open", open_row("T-C"), replaces="T-B")
        takes = fragment("open", open_row("T-B").replace("symptom", "other"), replaces="T-A")
        waiting = [
            sf.parse_fragment("z-rename.md", takes),
            sf.parse_fragment("a-free.md", frees),
        ]
        order = sf.dependency_order(ledger, waiting)
        self.assertEqual([frag.name for frag in order], ["a-free.md", "z-rename.md"])
        self.assertIn("| other |", sf.apply_all(ledger, order))

    def test_of_two_writers_of_an_id_the_awaited_one_goes_first(self) -> None:
        ledger = apply(fragment("open", open_row("T-A")), fragment("open", open_row("T-B")))
        early = open_row("T-X").replace("symptom", "early")
        late = open_row("T-X").replace("symptom", "late")
        waiting = [
            sf.parse_fragment("a-late.md", fragment("open", late, replaces="T-A")),
            sf.parse_fragment("b-early.md", fragment("open", early, replaces="T-B")),
            sf.parse_fragment("c.md", fragment("open", open_row("T-Y"), replaces="T-X", old=early)),
        ]
        order = sf.dependency_order(ledger, waiting)
        self.assertEqual([frag.name for frag in order], ["b-early.md", "c.md", "a-late.md"])
        self.assertIn("| late |", sf.apply_all(ledger, order))

    def test_a_fragment_that_fits_but_blocks_the_rest_goes_later(self) -> None:
        # "a-new" fits first, but then "b-rename" and "c-move" have no place left.
        ledger = apply(fragment("open", open_row("T-B")))
        same = open_row("T-X")
        moved = open_row("T-B").replace("symptom", "moved")
        waiting = [
            sf.parse_fragment("a-new.md", fragment("open", same)),
            sf.parse_fragment("b-rename.md", fragment("open", same, replaces="T-B")),
            sf.parse_fragment(
                "c-move.md", fragment("open", moved, replaces="T-X", old=same.strip())
            ),
        ]
        order = sf.dependency_order(ledger, waiting)
        self.assertEqual([frag.name for frag in order], ["b-rename.md", "c-move.md", "a-new.md"])
        self.assertIn("| moved |", sf.apply_all(ledger, order))

    def test_a_row_that_never_fits_is_named_and_every_fragment_is_kept(self) -> None:
        new = [
            sf.parse_fragment(f"n{number}.md", fragment("open", open_row(f"T-N{number}")))
            for number in range(12)
        ]
        never = fragment("open", open_row("T-OTHER"), replaces="T-GONE", old=open_row("T-GONE"))
        order = sf.dependency_order(LEDGER, [sf.parse_fragment("blocked.md", never), *new])
        self.assertEqual(len(order), 13)
        self.assertEqual(order[-1].name, "blocked.md")
        with self.assertRaisesRegex(sf.FragmentError, "T-GONE"):
            sf.apply_all(LEDGER, order)

    def test_a_ring_of_renames_goes_before_the_new_rows_it_frees(self) -> None:
        # Each of the new rows fits at the start and then blocks the ring for good.
        size = 40
        text = [open_row(f"T-X{number}") for number in range(size)]
        renamed = [row.replace("symptom", "renamed") for row in text]
        waiting = [
            sf.parse_fragment(f"a{number:02}.md", fragment("open", text[number]))
            for number in range(1, size)
        ]
        for number in range(size):
            old = renamed[number] if number else text[0]
            ring = fragment(
                "open", renamed[(number + 1) % size], replaces=f"T-X{number}", old=old.strip()
            )
            waiting.append(sf.parse_fragment(f"z{number:02}.md", ring))
        ledger = apply(fragment("open", text[0]))
        order = sf.dependency_order(ledger, waiting)
        self.assertEqual(len(order), len(waiting))
        self.assertIn(renamed[0].strip(), sf.apply_all(ledger, order))

    def test_a_row_replaced_by_its_own_text_does_not_wait_for_itself(self) -> None:
        row = open_row("T-X")
        waiting = [
            sf.parse_fragment("a-same.md", fragment("open", row, replaces="T-X", old=row.strip())),
            sf.parse_fragment("b-new.md", fragment("open", row)),
        ]
        order = sf.dependency_order(LEDGER, waiting)
        self.assertEqual([frag.name for frag in order], ["b-new.md", "a-same.md"])

    def test_too_many_equal_rows_ask_for_history(self) -> None:
        # Two fragments write each row, and nothing says which one is replaced.
        waiting = []
        for number in range(11):
            row = open_row(f"T-X{number}")
            moved = fragment(
                "open", open_row(f"T-Y{number}"), replaces=f"T-X{number}", old=row.strip()
            )
            waiting += [
                sf.parse_fragment(f"{name}{number:02}.md", content)
                for name, content in (
                    ("a", fragment("open", row)),
                    ("b", fragment("open", row)),
                    ("c", moved),
                )
            ]
        fits = sf.dependency_order(LEDGER, waiting[:-3])
        self.assertIn("T-X9", sf.apply_all(LEDGER, fits))
        with self.assertRaisesRegex(sf.FragmentError, "clone with history"):
            sf.dependency_order(LEDGER, waiting)

    def test_the_shallow_lint_follows_the_rows_not_the_names(self) -> None:
        # "a-" replaces the row that "b-" writes when it replaces the old one.
        self.add("c-open.md", fragment("open", open_row("T-ONE")))
        self.add("a-last.md", fragment("closed", closed_row("T-TWO"), replaces="T-TWO"))
        self.add("b-first.md", fragment("open", open_row("T-TWO"), replaces="T-ONE"))
        result = python(self.shallow_clone(), "state_fragments.py", "--lint")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("3 pending fragment(s) pass (no history", result.stdout)

    def test_two_updates_of_one_row_are_refused_in_a_shallow_clone(self) -> None:
        self.add("o.md", fragment("open", open_row("T-ONE")))
        for name in ("a.md", "b.md"):
            self.add(name, fragment("open", open_row("T-ONE"), replaces="T-ONE"))
        result = python(self.shallow_clone(), "state_fragments.py", "--lint")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("both replace T-ONE", result.stderr)

    def test_git_reads_the_named_root_not_the_checkout_of_a_hook(self) -> None:
        other = self.shallow_clone()
        self.add("only.md", fragment("open", open_row("T-NEW")))
        here = git(self.root, "rev-parse", "HEAD").stdout.strip()
        hook = {"GIT_DIR": str(other / ".git"), "GIT_INDEX_FILE": str(other / ".git/index")}
        with mock.patch.dict("os.environ", hook):
            self.assertEqual(sf.git(self.root, "rev-parse", "HEAD").strip(), here)
            self.assertEqual(self.run_mode("--write")[0], 0)

    def test_a_tool_that_does_not_complete_is_no_finding(self) -> None:
        failures = (
            sf.CommandTimedOut(("git",), 1, "", ""),
            sf.CommandOutputLimitExceeded(("git",), 1, "", ""),
            sf.CommandValidationError("refused"),
        )
        for failure in failures:
            with (
                self.subTest(type(failure).__name__),
                mock.patch.object(sf, "run_command", side_effect=failure),
                self.assertRaisesRegex(sf.InputError, "git did not complete"),
            ):
                sf.git(self.root, "rev-parse", "HEAD")

    def test_git_output_over_the_default_limit_is_read(self) -> None:
        size = 5 * 1024 * 1024
        (self.root / "large.txt").write_text("x" * size)
        git(self.root, "add", "large.txt")
        self.assertEqual(len(sf.git(self.root, "show", ":large.txt")), size)

    def test_the_shallow_lint_still_refuses_and_the_render_needs_history(self) -> None:
        self.add("a.md", fragment("open", open_row("T-NEW")))
        self.add("b.md", fragment("open", open_row("T-NEW")))
        clone = self.shallow_clone()
        lint = python(clone, "state_fragments.py", "--lint")
        self.assertEqual(lint.returncode, 1, lint.stdout + lint.stderr)
        self.assertIn("T-NEW already has a row", lint.stderr)
        render = python(clone, "state_fragments.py", "--write")
        self.assertEqual(render.returncode, 2, render.stdout + render.stderr)
        self.assertIn("is a shallow clone", render.stderr)
        self.assertEqual((clone / "docs/state.md").read_text(), LEDGER)

    def test_one_fragment_does_not_render_in_a_shallow_clone(self) -> None:
        clone = self.shallow_clone()
        nothing = python(clone, "state_fragments.py", "--write")
        self.assertEqual(nothing.returncode, 0, nothing.stdout + nothing.stderr)
        self.add("only.md", fragment("open", open_row("T-NEW")))
        clone = self.shallow_clone()
        self.assertEqual(python(clone, "state_fragments.py", "--lint").returncode, 0)
        for mode in (["--write"], ["--verify-render", "HEAD"]):
            with self.subTest(mode=mode[0]):
                result = python(clone, "state_fragments.py", *mode)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("is a shallow clone", result.stderr)
        self.assertEqual((clone / "docs/state.md").read_text(), LEDGER)
        self.assertTrue((clone / "docs/state.d/only.md").is_file())

    def test_an_entry_the_render_would_skip_is_refused(self) -> None:
        directory = self.root / "docs/state.d"
        (directory / ".hidden").write_text("left alone\n")
        self.assertEqual(self.run_mode("--lint")[0], 0)
        entries: tuple[tuple[str, Callable[[Path], object]], ...] = (
            ("sub.md", lambda path: path.mkdir()),
            ("link.md", lambda path: path.symlink_to("_README.md")),
            ("row.txt", lambda path: path.write_text("row\n")),
        )
        for name, make in entries:
            with self.subTest(name):
                make(directory / name)
                code, out = self.run_mode("--lint")
                self.assertEqual(code, 1, out)
                self.assertIn(f"docs/state.d/{name}: only regular", out)
                if name == "sub.md":
                    (directory / name).rmdir()
                else:
                    (directory / name).unlink()

    def test_a_name_git_would_quote_or_hide_is_refused(self) -> None:
        for name in ("a-\u00fc.md", "two words.md", ".hidden.md"):
            with self.subTest(name):
                path = self.root / "docs/state.d" / name
                path.write_text(fragment("open", open_row("T-NEW")))
                code, out = self.run_mode("--lint")
                self.assertEqual(code, 1, out)
                self.assertIn("name the file with ASCII", out)
                path.unlink()
        (self.root / "docs/state.d/a-1_b.c.md").write_text(fragment("open", open_row("T-NEW")))
        self.assertEqual(self.run_mode("--lint")[0], 0)

    def test_an_underscore_name_other_than_the_format_page_is_refused(self) -> None:
        self.assertEqual(self.run_mode("--lint")[0], 0)
        (self.root / "docs/state.d/_fix.md").write_text(fragment("open", open_row("T-NEW")))
        code, out = self.run_mode("--lint")
        self.assertEqual(code, 1, out)
        self.assertIn("_fix.md: the render skips names that start with '_'", out)

    def test_a_fragment_that_changes_nothing_is_refused(self) -> None:
        row = "| **T-OLD-CLOSED** | done | ADR | PR #1 | 2026-01-01 | closed |"
        self.add("same.md", fragment("closed", row, replaces="T-OLD-CLOSED"))
        code, out = self.run_mode("--lint")
        self.assertEqual(code, 1, out)
        self.assertIn("same.md: changes nothing", out)

    def test_a_row_replaced_by_its_own_text_is_refused_although_it_moves(self) -> None:
        row = "| **T-OLD-CLOSED** | done | ADR | PR #1 | 2026-01-01 | closed |"
        ledger = self.root / "docs/state.md"
        text = ledger.read_text()
        ledger.write_text(text.replace(row, f"{closed_row('T-NEWER')}\n{row}"))
        self.add("same.md", fragment("closed", row, replaces="T-OLD-CLOSED"))
        code, out = self.run_mode("--lint")
        self.assertEqual(code, 1, out)
        self.assertIn("same.md: changes nothing", out)

    def test_fragments_that_cancel_each_other_are_refused(self) -> None:
        row = "| **T-OLD-CLOSED** | done | ADR | PR #1 | 2026-01-01 | closed |"
        self.add("a.md", fragment("closed", closed_row("T-NEW"), replaces="T-OLD-CLOSED"))
        self.add("b.md", fragment("closed", row, replaces="T-NEW", old=closed_row("T-NEW")))
        code, out = self.run_mode("--lint")
        self.assertEqual(code, 1, out)
        self.assertIn("together change nothing", out)

    def test_a_cancelled_change_that_moves_the_row_is_refused(self) -> None:
        row = "| **T-OLD-CLOSED** | done | ADR | PR #1 | 2026-01-01 | closed |"
        ledger = self.root / "docs/state.md"
        ledger.write_text(ledger.read_text().replace(row, f"{closed_row('T-NEWER')}\n{row}"))
        there = closed_row("T-NEW")
        away = fragment("closed", there, replaces="T-OLD-CLOSED")
        back = fragment("closed", row, replaces="T-NEW", old=there)
        self.assertNotEqual(apply(away, back, ledger=self.ledger()), self.ledger())
        self.add("a.md", away)
        self.add("b.md", back)
        code, out = self.run_mode("--lint")
        self.assertEqual(code, 1, out)
        self.assertIn("together change nothing", out)

    def test_an_interrupted_render_is_refused_until_git_restores_it(self) -> None:
        self.add("new.md", fragment("open", open_row("T-NEW")))
        with (
            mock.patch.object(Path, "unlink", side_effect=OSError("stopped")),
            self.assertRaises(OSError),
        ):
            sf.write(self.root)
        self.assertIn("T-NEW", self.ledger())
        code, out = self.run_mode("--write")
        self.assertEqual(code, 1, out)
        self.assertIn("T-NEW already has a row", out)
        git(self.root, "restore", "docs/state.md", "docs/state.d")
        self.assertEqual(self.run_mode("--write")[0], 0)
        self.assertEqual(self.ledger().count("**T-NEW**"), 1)

    def test_a_failed_ledger_write_keeps_ledger_and_fragments(self) -> None:
        self.add("new.md", fragment("open", open_row("T-NEW")))
        with (
            mock.patch.object(Path, "replace", side_effect=OSError("disk full")),
            self.assertRaises(OSError),
        ):
            sf.write(self.root)
        self.assertEqual(self.ledger(), LEDGER)
        self.assertTrue((self.root / "docs/state.d/new.md").is_file())
        self.assertFalse((self.root / "docs/.state.md.tmp").exists())

    def test_two_branches_that_replace_one_row_do_not_lose_the_first(self) -> None:
        # The first is rendered before the second merges, so git sees no conflict.
        first = closed_row("T-OLD-OPEN").replace("fixed", "fixed by the first branch")
        second = closed_row("T-OLD-OPEN").replace("fixed", "fixed by the second branch")
        self.add("first.md", fragment("closed", first, replaces="T-OLD-OPEN"))
        self.assertEqual(self.run_mode("--write")[0], 0)
        self.add("second.md", fragment("closed", second, replaces="T-OLD-OPEN"))
        for mode in ("--lint", "--write"):
            with self.subTest(mode=mode):
                code, out = self.run_mode(mode)
                self.assertEqual(code, 1, out)
                self.assertIn("T-OLD-OPEN changed since this fragment was written", out)
        self.assertIn("fixed by the first branch", self.ledger())
        self.assertTrue((self.root / "docs/state.d/second.md").is_file())

    def test_a_fragment_that_is_not_utf8_is_named(self) -> None:
        (self.root / "docs/state.d/latin.md").write_bytes(b"---\nsection: open\n---\n| \xe9 |\n")
        code, out = self.run_mode("--lint")
        self.assertEqual(code, 1, out)
        self.assertIn("latin.md: is not UTF-8", out)

    def test_a_direct_edit_of_the_row_is_reported(self) -> None:
        self.add("new.md", fragment("open", open_row("T-OLD-OPEN")))
        code, out = self.run_mode("--lint")
        self.assertEqual(code, 1, out)
        self.assertIn("replaces: T-OLD-OPEN", out)

    def test_verify_render_accepts_the_render_and_nothing_else(self) -> None:
        self.add("new.md", fragment("open", open_row("T-NEW")))
        base = str(git(self.root, "rev-parse", "HEAD").stdout).strip()
        self.assertEqual(self.run_mode("--write")[0], 0)
        self.assertEqual(self.run_mode("--verify-render", base)[0], 0)
        git(self.root, "checkout", base, "--", "docs/state.d/new.md")
        self.assertEqual(self.run_mode("--verify-render", base)[0], 1, "a fragment is left")
        (self.root / "docs/state.d/new.md").unlink()
        self.assertEqual(self.run_mode("--verify-render", base)[0], 0)
        (self.root / "docs/state.md").write_text(self.ledger() + "\nhand edit\n")
        self.assertEqual(self.run_mode("--verify-render", base)[0], 1)


class MakeTargets(unittest.TestCase):
    """Each documentation target runs the mode it stands for."""

    def test_the_targets_call_the_script(self) -> None:
        makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
        modes = {
            "docs-render": "--write",
            "docs-render-check": "--check",
            "docs-fragments-check": "--lint",
        }
        for target, mode in modes.items():
            with self.subTest(target):
                recipe = makefile.split(f"\n{target}:", 1)[1].split("\n\n", 1)[0]
                called = f"\t@python3 scripts/docs/state_fragments.py {mode}"
                self.assertIn(called, recipe.split("\n"))


class RealLedger(unittest.TestCase):
    def test_a_new_open_row_opens_the_live_list(self) -> None:
        ledger = (ROOT / "docs/state.md").read_text(encoding="utf-8")
        row = "| **T-PROBE** — symptom | evidence | ADR | `fix/x` | 2026-12-25 | open |"
        lines = apply(fragment("open", row), ledger=ledger).split("\n")
        first = next(
            i for i in range(lines.index("## Open bugs"), len(lines)) if lines[i][:1] == "|"
        )
        self.assertEqual(lines[first], row)

    def test_every_open_row_can_be_updated_in_its_own_shape(self) -> None:
        ledger = (ROOT / "docs/state.md").read_text(encoding="utf-8")
        body = ledger.split("\n## Open bugs\n")[1].split("\n## ")[0]
        rows = [line for line in body.split("\n") if sf.row_id(line)]
        self.assertGreater(len(rows), 1)
        for row in rows:
            changed = row.replace("| ", "| updated ", 2).replace("| updated ", "| ", 1)
            with self.subTest(sf.row_id(row)):
                text = fragment("open", changed, replaces=sf.row_id(row), old=row)
                result = apply(text, ledger=ledger).split("\n")
                self.assertEqual(result.count(changed), 1)
                if sf.cell_count(row) == sf.LIVE_LIST_CELLS:
                    self.assertLess(result.index(changed), result.index(rows[-1]))
                else:
                    self.assertEqual(result.index(changed), ledger.split("\n").index(row))

    def test_every_section_takes_a_row(self) -> None:
        ledger = (ROOT / "docs/state.md").read_text(encoding="utf-8")
        cells = {"open": 6, "closed": 6, "not-affected": 3}
        cells.update({"deferred-dataset": 3, "deferred-trigger": 4})
        self.assertEqual(set(cells), set(sf.SECTIONS))
        rows = [
            fragment(section, f"| **T-PROBE-{i}** " + "| x " * (count - 1) + "|")
            for i, (section, count) in enumerate(cells.items())
        ]
        result = apply(*rows, ledger=ledger)
        sf.row_gate(result)
        self.assertEqual(len(result.split("\n")), len(ledger.split("\n")) + len(cells))


if __name__ == "__main__":
    unittest.main()
