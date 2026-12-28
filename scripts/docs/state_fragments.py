#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Apply the state fragments of ``docs/state.d/`` to ``docs/state.md`` (ADR-3668).

A pull request adds one file per bug-state change instead of editing the shared
ledger. The render at landing (``make docs-render``, ADR-2197) puts each row at
the top of the table of its section, moves or replaces the row named by
``replaces:`` and deletes the fragment. ``old-row:`` holds a digest of the
replaced row, so a row that changed meanwhile is refused, not overwritten.
Fragments are applied in the order of ``scripts/docs/fragment-order.py``, oldest
first, so the newest row ends on top. A check that reads rows of the ledger
reads ``ledger_view()``, which has the pending fragments applied.

Modes:
  --lint               every pending fragment is well formed, applies, and the
                       result passes scripts/ci/check-state-md-rows.sh; in a
                       shallow clone, where the landing order cannot be read,
                       new rows apply first and each fragment after the one
                       whose row it replaces, and the output says so
  --check              exit 1 while a fragment waits for the render
  --write              apply the fragments and delete them
  --verify-render BASE docs/state.md equals the fragments of BASE applied to
                       the docs/state.md of BASE, and none of them is left
--write and --verify-render refuse a shallow clone: it has no landing order.

Exit: 0 ok; 1 a finding; 2 the inputs cannot be read or a tool did not run.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import itertools
import math
import os
import re
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from scripts.lib.safe_subprocess import (  # noqa: E402
    CommandOutputLimitExceeded,
    CommandTimedOut,
    CommandValidationError,
)
from scripts.lib.safe_subprocess import run as run_command  # noqa: E402

LEDGER = "docs/state.md"
FRAGMENTS = "docs/state.d"
FORMAT_PAGE = "_README.md"
ROW_GATE = REPO_ROOT / "scripts" / "ci" / "check-state-md-rows.sh"
TIMEOUT_S = 120
# git show prints the whole ledger, which is over 3 MiB.
MAX_OUTPUT_BYTES = 64 * 1024 * 1024
SECTIONS = {
    "open": "Open bugs",
    "closed": "Recently closed",
    "not-affected": "Confirmed not-affected (or already-fixed upstream of the fork's master)",
    "deferred-dataset": "Deferred (waiting on external dataset access)",
    "deferred-trigger": "Deferred (waiting on external trigger)",
}
# The id that opens a row, as scripts/ci/check-state-md-rows.sh reads it.
BUG_ID = r"T-[A-Z0-9._-]+|T[0-9]+-[0-9]+|Netflix(?:/vmaf)?#[0-9]+"
# The live list under "Open bugs" has no header row; its rows have the columns of
# the "Recently closed" table. It may be empty: an older table further down the
# section, with other columns, is not the list.
LIVE_LIST_CELLS = 6
HEADER_KEYS = ("section", "replaces", "old-row")
# Choices between fragments that write equal rows for one id, before
# ``dependency_order`` asks for the landing order instead.
ORDER_CHOICES = 1024
ROW_ID_RE = re.compile(rf"^\| (?:\*\*|\*)?({BUG_ID})")
SEPARATOR_RE = re.compile(r"^\|\s*:?-+:?\s*\|")
UPDATED_RE = re.compile(r"^_Updated[ :].*_$")


class FragmentError(ValueError):
    """A fragment, or the ledger it applies to, cannot be used."""


class InputError(FragmentError):
    """The history or a tool is not usable, so nothing was judged."""


@dataclass(frozen=True)
class Fragment:
    """One pending state change."""

    name: str
    section: str
    row: str
    row_id: str
    replaces: str
    old_row: str
    updated: str


def row_id(line: str) -> str:
    """The bug id that opens a table row, or an empty string."""
    match = ROW_ID_RE.match(line)
    return match.group(1) if match else ""


def row_digest(row: str) -> str:
    """The value of ``old-row``: twelve hex digits that identify a row's text."""
    return hashlib.sha256(row.strip().encode("utf-8")).hexdigest()[:12]


def cell_count(row: str) -> int:
    """Cells of a table row; an escaped pipe is text, not a boundary."""
    return row.strip().replace("\\|", "").count("|") - 1


def front_matter(name: str, lines: list[str]) -> tuple[dict[str, str], list[str]]:
    """Split a fragment into its ``key: value`` header and its body."""
    if not lines or lines[0] != "---" or "---" not in lines[1:]:
        raise FragmentError(f"{name}: starts without a '---' header block")
    end = lines.index("---", 1)
    meta: dict[str, str] = {}
    for line in lines[1:end]:
        key, sep, value = line.partition(":")
        if not sep or key not in HEADER_KEYS or key in meta:
            raise FragmentError(f"{name}: header line {line!r}; keys are {', '.join(HEADER_KEYS)}")
        meta[key] = value.strip()
    return meta, lines[end + 1 :]


def parse_body(name: str, body: list[str]) -> tuple[str, str]:
    """The optional ``_Updated`` line and the one table row of a fragment."""
    text = [line.rstrip() for line in body if line.strip()]
    updated = text.pop(0) if text and UPDATED_RE.match(text[0]) else ""
    if len(text) != 1 or not text[0].startswith("| ") or not text[0].endswith("|"):
        raise FragmentError(
            f"{name}: the body is an optional '_Updated: ..._' line and exactly one "
            "table row '| ... |' on one line"
        )
    return updated, text[0]


def parse_fragment(name: str, content: str) -> Fragment:
    """Read one fragment; refuse an unknown section or a row without a bug id."""
    text = content.replace("\r\n", "\n")
    if "\r" in text:
        raise FragmentError(f"{name}: holds a carriage return without a line feed")
    meta, body = front_matter(name, text.split("\n"))
    if meta.get("section") not in SECTIONS:
        raise FragmentError(f"{name}: section must be one of {', '.join(SECTIONS)}")
    updated, row = parse_body(name, body)
    if not row_id(row):
        raise FragmentError(f"{name}: the row must open with a bug id, '| **T-NAME-DATE** ...'")
    replaces = meta.get("replaces", "")
    if "replaces" in meta and not re.fullmatch(BUG_ID, replaces):
        raise FragmentError(f"{name}: replaces must name one bug id, not {replaces!r}")
    old_row = meta.get("old-row", "")
    if old_row and not replaces:
        raise FragmentError(f"{name}: old-row goes with replaces")
    return Fragment(name, meta["section"], row, row_id(row), replaces, old_row, updated)


def drop_row(lines: list[str], index: int) -> None:
    """Remove a row without leaving two blank lines behind."""
    del lines[index]
    if 0 < index < len(lines) and not lines[index - 1].strip() and not lines[index].strip():
        del lines[index]


def refuse_changed_row(frag: Fragment, current: str) -> None:
    """Refuse to overwrite a row that is not the one the fragment was written against."""
    digest = row_digest(current)
    if frag.old_row == digest:
        return
    reason = (
        f"{frag.replaces} changed since this fragment was written (old-row {frag.old_row})"
        if frag.old_row
        else f"replaces {frag.replaces} without old-row"
    )
    raise FragmentError(
        f"{frag.name}: {reason}; read the current row, carry over what still holds, then set "
        f"'old-row: {digest}'"
    )


def section_heading(lines: list[str], index: int) -> str:
    """The ``## `` heading above a line, or an empty string."""
    return next((line for line in reversed(lines[:index]) if line.startswith("## ")), "")


def replaced_index(lines: list[str], frag: Fragment) -> int | None:
    """The line of the row ``replaces`` names; refuse a second row for one id."""
    if frag.row_id != frag.replaces and any(row_id(line) == frag.row_id for line in lines):
        raise FragmentError(
            f"{frag.name}: {frag.row_id} already has a row; add 'replaces: {frag.row_id}'"
        )
    if not frag.replaces:
        return None
    old = [i for i, line in enumerate(lines) if row_id(line) == frag.replaces]
    if len(old) != 1:
        raise FragmentError(
            f"{frag.name}: replaces {frag.replaces}, which has {len(old)} rows in {LEDGER}"
        )
    refuse_changed_row(frag, lines[old[0]])
    return old[0]


def update_in_place(lines: list[str], frag: Fragment, old: int) -> bool:
    """Update a row whose table is not the first one of its section and has its own shape.

    Such a row cannot move to the top of the section, so it stays where it is.
    """
    if section_heading(lines, old) != f"## {SECTIONS[frag.section]}":
        return False
    cells = cell_count(lines[old])
    if cell_count(frag.row) != cells or cells == insertion_point(lines, frag.section)[1]:
        return False
    lines[old] = frag.row
    return True


def put_row(lines: list[str], frag: Fragment) -> None:
    """Take out the replaced row and put the new one on top of its section."""
    old = replaced_index(lines, frag)
    if old is not None and update_in_place(lines, frag, old):
        return
    if old is not None:
        drop_row(lines, old)
    index, cells = insertion_point(lines, frag.section)
    found = cell_count(frag.row)
    if found != cells:
        raise FragmentError(
            f"{frag.name}: the row has {found} cells, rows of section {frag.section} have "
            f"{cells} (write a literal pipe as \\|)"
        )
    if lines[index - 1].startswith("## "):
        below = [""] if "".join(lines[index : index + 1]).strip() else []
        lines[index:index] = ["", frag.row, *below]
    else:
        lines.insert(index, frag.row)


def insertion_point(lines: list[str], section: str) -> tuple[int, int]:
    """Where a new row goes in a section, and how many cells its rows have.

    That is the top of the first table. A first line that opens with a bug id is
    a row of a list without a header. The live list of open bugs may have no row
    left; the next one goes directly under the heading.
    """
    heading = f"## {SECTIONS[section]}"
    if heading not in lines:
        raise FragmentError(f"{LEDGER}: heading {heading!r} is missing")
    start = lines.index(heading) + 1
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("## ")), len(lines))
    first = next((i for i in range(start, end) if lines[i].startswith("|")), None)
    if first is not None and row_id(lines[first]):
        return first, LIVE_LIST_CELLS
    if section == "open" and (first is None or cell_count(lines[first]) != LIVE_LIST_CELLS):
        return start, LIVE_LIST_CELLS
    if first is None:
        raise FragmentError(f"{LEDGER}: no table under {heading!r}")
    has_separator = first + 1 < end and SEPARATOR_RE.match(lines[first + 1])
    return first + (2 if has_separator else 1), cell_count(lines[first])


def add_updated(lines: list[str], updated: str) -> None:
    """Put an ``_Updated`` line above the newest one, unless the ledger holds it.

    Two fragments of one render may carry the same line; it appears once.
    """
    if updated in lines:
        return
    newest = next((i for i, line in enumerate(lines) if line.startswith("_Updated")), None)
    if newest is None:
        raise FragmentError(f"{LEDGER}: no '_Updated' line to put the new one above")
    lines[newest:newest] = [updated, ""]


def apply_fragment(text: str, frag: Fragment) -> str:
    """The ledger text with one fragment applied."""
    lines = text.split("\n")
    put_row(lines, frag)
    if frag.updated:
        add_updated(lines, frag.updated)
    return "\n".join(lines)


def refuse_two_replacers(fragments: list[Fragment]) -> None:
    """Refuse a second fragment for one replaced row; no order can fit both."""
    replaced: dict[str, str] = {}
    for frag in fragments:
        if frag.replaces and frag.replaces in replaced:
            raise FragmentError(
                f"{frag.name} and {replaced[frag.replaces]} both replace {frag.replaces}; "
                "keep one fragment"
            )
        if frag.replaces:
            replaced[frag.replaces] = frag.name


def apply_all(text: str, fragments: list[Fragment]) -> str:
    """Apply fragments in order; two may not replace the same row."""
    refuse_two_replacers(fragments)
    for frag in fragments:
        text = apply_fragment(text, frag)
    return text


def run_tool(argv: list[str], *, merge_streams: bool = False) -> tuple[int, str, str]:
    """Exit status, stdout and stderr of a command; one that cannot run raises.

    The variables a git hook exports (``GIT_DIR``, ``GIT_INDEX_FILE``) name
    another checkout, so the command does not inherit them.
    """
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    try:
        result = run_command(
            argv,
            allowed_executables=(argv[0],),
            env=env,
            capture_output=True,
            stderr_to_stdout=merge_streams,
            text=True,
            check=False,
            timeout_seconds=TIMEOUT_S,
            max_output_bytes=MAX_OUTPUT_BYTES,
        )
    except (CommandValidationError, CommandTimedOut, CommandOutputLimitExceeded) as exc:
        raise InputError(f"{argv[0]} did not complete: {exc}") from exc
    return result.returncode, str(result.stdout), str(result.stderr or "")


def git(root: Path, *args: str) -> str:
    """Run git in ``root``; a failure raises."""
    status, out, err = run_tool(["git", "-C", str(root), *args])
    if status != 0:
        raise InputError(f"git {' '.join(args)}: {err.strip()}")
    return out


def in_landing_order(root: Path, names: list[str]) -> list[str]:
    """``names`` oldest first (fragment-order.py); uncommitted ones last, by name."""
    if len(names) <= 1:
        return names
    source = Path(__file__).resolve().with_name("fragment-order.py")
    spec = importlib.util.spec_from_file_location("fragment_order", source)
    if spec is None or spec.loader is None:
        raise InputError(f"cannot load {source}")
    order = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(order)
    try:
        landed = order.landing_order(root, root / FRAGMENTS)
    except order.OrderError as exc:
        raise InputError(str(exc)) from exc
    known = [Path(p).name for p in landed if Path(p).parent.as_posix() == FRAGMENTS]
    first = [name for name in known if name in names]
    return first + sorted(set(names) - set(first))


def is_shallow(root: Path) -> bool:
    """Whether ``root`` is a shallow clone, whose history has no landing order."""
    return git(root, "rev-parse", "--is-shallow-repository").strip() == "true"


def refuse_shallow(root: Path, names: list[str]) -> None:
    """Refuse to render a fragment in a shallow clone, even a single one.

    ``in_landing_order`` asks git only for two or more names, so one fragment
    would render where two are refused.
    """
    if names and (root / ".git").exists() and is_shallow(root):
        raise InputError(
            f"{root} is a shallow clone, which has no landing order; "
            "run 'git fetch --unshallow' and render again"
        )


def refuse_unusable_name(entry: Path) -> None:
    """Refuse a file the render would skip, or whose name git prints quoted.

    A quoted name matches no path pattern of the gates that recognise a render.
    """
    if entry.is_symlink() or not entry.is_file() or entry.suffix != ".md":
        raise FragmentError(f"{FRAGMENTS}/{entry.name}: only regular *.md files belong here")
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]*", entry.name):
        raise FragmentError(
            f"{FRAGMENTS}/{entry.name}: name the file with ASCII letters, digits, '.', '_' and "
            "'-', starting with a letter or digit"
        )
    if entry.name.startswith("_") and entry.name != FORMAT_PAGE:
        raise FragmentError(
            f"{FRAGMENTS}/{entry.name}: the render skips names that start with '_'; "
            f"only {FORMAT_PAGE} has one"
        )


def is_fragment_name(name: str) -> bool:
    """A ``*.md`` file of the fragment directory; ``_`` files are not fragments."""
    return name.endswith(".md") and not name.startswith("_")


def pending(root: Path) -> list[str]:
    """Names of the fragments waiting in the working tree, in no order.

    An entry the render would skip without a word (a subdirectory, a symbolic
    link, another file suffix, a hidden ``*.md`` file, a ``_`` name other than
    the format page) is refused; other hidden files are left alone.
    """
    directory = root / FRAGMENTS
    if not directory.is_dir():
        return []
    entries = sorted(p for p in directory.iterdir() if p.suffix == ".md" or p.name[0] != ".")
    for entry in entries:
        refuse_unusable_name(entry)
    return [entry.name for entry in entries if is_fragment_name(entry.name)]


def read_fragment(path: Path) -> str:
    """The text of a fragment; bytes that are not UTF-8 are a finding."""
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise FragmentError(f"{path.name}: is not UTF-8 text: {exc}") from exc


def parse_pending(root: Path, names: list[str]) -> list[Fragment]:
    """The named fragments of the working tree, parsed, in the order given."""
    return [parse_fragment(name, read_fragment(root / FRAGMENTS / name)) for name in names]


def load(root: Path) -> list[Fragment]:
    """The pending fragments, parsed, in the order they apply."""
    return parse_pending(root, in_landing_order(root, pending(root)))


def row_gate(text: str) -> None:
    """Run the row gate (ids, duplicates, status against section, markup) on ``text``."""
    with tempfile.TemporaryDirectory(prefix="state-fragments-") as scratch:
        result_file = Path(scratch) / "state.md"
        result_file.write_text(text, encoding="utf-8")
        status, output, _ = run_tool(["bash", str(ROW_GATE), str(result_file)], merge_streams=True)
    if status != 0:
        raise FragmentError(
            f"{LEDGER} with the fragments applied fails check-state-md-rows.sh:\n{output}"
        )


def render(root: Path, fragments: list[Fragment]) -> str:
    """The ledger with every pending fragment applied, gated."""
    text = (root / LEDGER).read_text(encoding="utf-8")
    result = apply_all(text, fragments)
    if fragments:
        row_gate(result)
    return result


def content(text: str) -> list[tuple[str, str]]:
    """Every line of the ledger with the section it is in, whatever the order."""
    found = []
    heading = ""
    for line in filter(str.strip, text.split("\n")):
        heading = line if line.startswith("## ") else heading
        found.append((heading, line))
    return sorted(found)


def refuse_unchanged(before: str, fragments: list[Fragment], after: str) -> None:
    """Refuse fragments that leave the ledger as it is.

    Their render would delete files and not touch the ledger, and the gates
    would not recognise that commit as a render. A row replaced by its own text
    only moves inside its table, which records nothing either. Only the lint
    asks this; the render applies what landed.
    """
    text = before
    for frag in fragments:
        applied = apply_fragment(text, frag)
        if content(applied) == content(text):
            raise FragmentError(f"{frag.name}: changes nothing in {LEDGER}; delete the fragment")
        text = applied
    if fragments and content(after) == content(before):
        raise FragmentError(f"the pending fragments together change nothing in {LEDGER}")


def writers_first(text: str, fragments: list[Fragment]) -> dict[str, list[str]]:
    """For each replaced id the fragments that may write the replaced row first.

    ``old-row`` names the text of that row. A row the ledger ``text`` holds
    already needs no writer, and neither does one that nothing writes.
    """
    held = {row_id(line) for line in text.split("\n")}
    found = {}
    for frag in fragments:
        if frag.replaces and frag.replaces not in held:
            found[frag.replaces] = [
                other.name
                for other in fragments
                if other is not frag
                and other.row_id == frag.replaces
                and row_digest(other.row) == frag.old_row
            ]
    return {bug: names for bug, names in found.items() if names}


def sorted_by_rows(fragments: list[Fragment], first: dict[str, str]) -> list[Fragment]:
    """Sort so that a row is written, then replaced, then its id is written again.

    ``first`` names the writer whose row is replaced. New rows go first and ties
    go by name. Fragments that wait for each other are missing in the result.
    """
    replacer = {frag.replaces: frag.name for frag in fragments if frag.replaces}
    before: dict[str, set[str]] = {frag.name: set() for frag in fragments}
    for frag in fragments:
        if frag.replaces in first:
            before[frag.name].add(first[frag.replaces])
        if frag.row_id in replacer and first.get(frag.row_id) != frag.name:
            before[frag.name].add(replacer[frag.row_id])
        before[frag.name].discard(frag.name)
    waiting = sorted(fragments, key=lambda frag: (bool(frag.replaces), frag.name))
    order: list[Fragment] = []
    for _ in range(len(fragments)):
        placed = {frag.name for frag in order}
        ready = next((frag for frag in waiting if before[frag.name] <= placed), None)
        if ready is None:
            break
        waiting.remove(ready)
        order.append(ready)
    return order


def dependency_order(text: str, fragments: list[Fragment]) -> list[Fragment]:
    """An order in which the fragments fit the ledger ``text``, if there is one.

    An id is replaced at most once, so the rows fix the order. Only where two
    fragments write the same text for a replaced id, either can be the first,
    and each choice is tried. Without a fitting order the longest one found
    comes first: ``apply_all`` then names a row that does not fit.
    """
    writers = writers_first(text, fragments)
    if math.prod(len(names) for names in writers.values()) > ORDER_CHOICES:
        raise FragmentError(
            f"more than {ORDER_CHOICES} orders are possible because fragments write equal "
            "rows for one id; run this in a clone with history, which has the landing order"
        )
    best: list[Fragment] = []
    for choice in itertools.product(*writers.values()):
        best = max(
            best, sorted_by_rows(fragments, dict(zip(writers, choice, strict=True))), key=len
        )
        if len(best) == len(fragments):
            break
    return best + [frag for frag in fragments if frag not in best]


def load_without_history(root: Path) -> tuple[list[Fragment], bool]:
    """The pending fragments, and whether they are in landing order.

    A shallow clone and a source tree without ``.git`` have no landing order:
    there ``dependency_order`` decides.
    """
    names = pending(root)
    if len(names) <= 1 or ((root / ".git").exists() and not is_shallow(root)):
        return load(root), True
    text = (root / LEDGER).read_text(encoding="utf-8")
    return dependency_order(text, parse_pending(root, names)), False


def ledger_view(root: Path = REPO_ROOT) -> str:
    """docs/state.md as it reads once the pending fragments are applied.

    Every check that reads rows of the ledger reads this, so a row that waits as
    a fragment counts and a faulty one fails in the pull request that adds it,
    not after the render. ``--lint`` runs the row gate; this does not.
    """
    fragments, _ = load_without_history(root)
    return apply_all((root / LEDGER).read_text(encoding="utf-8"), fragments)


def lint(root: Path) -> int:
    """Apply the pending fragments to a copy of the ledger and gate the result."""
    fragments, ordered = load_without_history(root)
    note = "" if ordered else " (no history: applied in dependency order, not in landing order)"
    after = render(root, fragments)
    refuse_unchanged((root / LEDGER).read_text(encoding="utf-8"), fragments, after)
    print(f"state_fragments: {len(fragments)} pending fragment(s) pass{note}")
    return 0


def replace_ledger(root: Path, text: str) -> None:
    """Swap in the new ledger whole, so an interrupted render leaves no partial file."""
    ledger = root / LEDGER
    staged = ledger.with_name(f".{ledger.name}.tmp")
    try:
        staged.write_text(text, encoding="utf-8")
        staged.chmod(ledger.stat().st_mode & 0o777)
        staged.replace(ledger)
    finally:
        staged.unlink(missing_ok=True)


def write(root: Path) -> int:
    """Apply the pending fragments and consume them; nothing pending changes nothing.

    A render that stopped between the two steps is not resumed: the next one
    refuses a new row that is already in the ledger. Restore both paths from git
    (``git restore docs/state.md docs/state.d``) and render again.
    """
    refuse_shallow(root, pending(root))
    fragments = load(root)
    result = render(root, fragments)
    if fragments:
        replace_ledger(root, result)
    for frag in fragments:
        (root / FRAGMENTS / frag.name).unlink()
    print(f"state_fragments: applied {len(fragments)} fragment(s) to {LEDGER}")
    return 0


def check(root: Path) -> int:
    """Fail while a fragment waits for the render."""
    waiting = pending(root)
    if not waiting:
        print(f"state_fragments: {LEDGER} is current")
        return 0
    print(f"state_fragments: {LEDGER} is stale, {len(waiting)} fragment(s) not applied:")
    for name in waiting:
        print(f"  {FRAGMENTS}/{name}")
    print("Run 'make docs-render' on a render-only branch (pull requests leave them).")
    return 1


def verify_render(root: Path, base: str) -> int:
    """The head ledger is exactly the render of the fragments on ``base``."""
    listed = git(root, "ls-tree", "--name-only", base, f"{FRAGMENTS}/").splitlines()
    names = [Path(p).name for p in listed if is_fragment_name(Path(p).name)]
    refuse_shallow(root, names)
    fragments = [
        parse_fragment(name, git(root, "show", f"{base}:{FRAGMENTS}/{name}"))
        for name in in_landing_order(root, names)
    ]
    expected = apply_all(git(root, "show", f"{base}:{LEDGER}"), fragments)
    left = sorted(set(names) & set(pending(root)))
    if left or expected != (root / LEDGER).read_text(encoding="utf-8"):
        print(f"state_fragments: {LEDGER} is not the render of the fragments on {base}")
        return 1
    print(f"state_fragments: {LEDGER} is the render of {len(names)} fragment(s) on {base}")
    return 0


def run_mode(args: argparse.Namespace, root: Path) -> int:
    """Run the mode the arguments select."""
    if args.check:
        return check(root)
    if args.write:
        return write(root)
    if args.verify_render:
        return verify_render(root, args.verify_render)
    return lint(root)


def main(argv: list[str] | None = None) -> int:
    """Parse the arguments and report a refusal as a CI annotation."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--lint", action="store_true")
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--verify-render", metavar="BASE")
    parser.add_argument("--root", type=Path, default=REPO_ROOT)
    args = parser.parse_args(argv)
    try:
        return run_mode(args, args.root.resolve())
    except InputError as exc:
        print(f"state_fragments: {exc}", file=sys.stderr)
        return 2
    except FragmentError as exc:
        print(f"::error title=ADR-3668 state fragment::{exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"state_fragments: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
