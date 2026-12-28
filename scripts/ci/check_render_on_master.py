#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Check the rendered changelog, ADR index, rebase notes and state ledger (ADR-3295, ADR-3668).

A pull request carries fragments, never the render (ADR-2197). Since ADR-3295
the render lands as its own render-only pull request after a batch, so master
may sit between a landing and its render for a while. This check keeps that
window bounded and the last render exact:

1. ``make docs-render-check`` passes at HEAD: green.
2. Otherwise find the last first-parent commit that touched a rendered file.
   Its own tree must pass ``make docs-render-check``: a render that is not the
   render of its fragments (a hand edit, a stale render) is red.
3. The first first-parent commit after it starts the owed render. Older than
   the bound (24 hours by default): red. Within it: green with a warning.

With ``--group-base SHA`` the script checks the last first-parent render
commit in ``SHA..HEAD`` on its own tree, and replays every commit there that
rendered ``docs/state.md`` from its parent's fragments. ``SHA`` must be a full commit ID that
is an ancestor of ``HEAD``, otherwise the check fails. A group without a render
passes.

With ``--open-after-hours H`` the script decides whether the render workflow
(``.github/workflows/docs-render-pr.yml``, ADR-3373) opens or refreshes the
render pull request. It prints ``open=true`` when a render has been owed for
at least H hours or the last render is inexact, and ``open=false`` otherwise.
It also prints ``owed_since=<sha>`` (empty when current) and exits 0.

Usage: check_render_on_master.py [--root DIR] [--bound-hours H] [--now EPOCH]
       [--group-base SHA | --open-after-hours H]
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
import tempfile
import time
from collections.abc import Callable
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

# The files `make docs-render` writes; deliverables-check.sh keeps the same list
# (`rendered_paths`), without `_order.txt`, which no render writes.
RENDERED_PATHS = (
    "CHANGELOG.md",
    "docs/adr/README.md",
    "docs/adr/titles.md",
    "docs/research/titles.md",
    "docs/adr/by-tag",
    "docs/rebase-notes.md",
)
# docs/state.md is also edited by hand, so it does not mark a render. A render
# of it is the commit that consumes (deletes) a state fragment (ADR-3668).
STATE_LEDGER = "docs/state.md"
CONSUMED_DIR = "docs/state.d"
STATE_RENDERER = REPO_ROOT / "scripts" / "docs" / "state_fragments.py"
GIT_TIMEOUT_S = 120
RENDER_TIMEOUT_S = 900
# How a finding of the state renderer starts; any other failure is no verdict.
REPLAY_FINDINGS = (
    "::error title=ADR-3668 state fragment::",
    "state_fragments: docs/state.md is not the render",
)
DEFAULT_BOUND_HOURS = 24.0
TITLE = "ADR-3295 rendered docs"
FULL_COMMIT_ID_RE = re.compile(r"\A(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")


@dataclass(frozen=True)
class Verdict:
    """The outcome: exit status and the annotation lines to print."""

    status: int
    lines: tuple[str, ...]


def git_environment() -> dict[str, str]:
    """The caller's environment without GIT_* variables, which would point git
    at another repository (a hook's, a test's)."""
    return {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}


def git(root: Path, *args: str) -> str:
    """Run git in `root` and return stdout; a failure raises."""
    result = run_command(
        ["git", "-C", str(root), *args],
        allowed_executables=("git",),
        env=git_environment(),
        capture_output=True,
        text=True,
        check=True,
        timeout_seconds=GIT_TIMEOUT_S,
    )
    return str(result.stdout)


def render_check(tree: Path) -> tuple[bool, str]:
    """Run `make docs-render-check` in `tree`; return (passed, output)."""
    result = run_command(
        ["make", "-s", "-C", str(tree), "docs-render-check"],
        allowed_executables=("make",),
        env=git_environment(),
        capture_output=True,
        stderr_to_stdout=True,
        text=True,
        check=False,
        timeout_seconds=RENDER_TIMEOUT_S,
    )
    return result.returncode == 0, str(result.stdout).strip()


class ReplayError(RuntimeError):
    """The ledger replay did not run to a verdict."""


def ledger_replay(tree: Path) -> tuple[bool, str]:
    """Whether docs/state.md of `tree` is its parent's with the parent's fragments applied.

    Only exit 1 with a finding of the renderer is a mismatch. Any other failure
    says nothing about the ledger and raises.
    """
    try:
        result = run_command(
            [sys.executable, str(STATE_RENDERER), "--root", str(tree), "--verify-render", "HEAD^1"],
            allowed_executables=(sys.executable,),
            env=git_environment(),
            capture_output=True,
            stderr_to_stdout=True,
            text=True,
            check=False,
            timeout_seconds=RENDER_TIMEOUT_S,
        )
    except (CommandValidationError, CommandTimedOut, CommandOutputLimitExceeded) as exc:
        raise ReplayError(str(exc)) from exc
    output = str(result.stdout).strip()
    found = any(line.startswith(REPLAY_FINDINGS) for line in output.splitlines())
    if result.returncode != 0 and not (result.returncode == 1 and found):
        raise ReplayError(f"exit status {result.returncode}: {output}")
    return result.returncode == 0, output


def render_check_at(
    root: Path, commit: str, check: Callable[[Path], tuple[bool, str]] = render_check
) -> tuple[bool, str]:
    """Run `check` on the tree of `commit` in a disposable worktree."""
    scratch = Path(tempfile.mkdtemp(prefix="render-check-"))
    tree = scratch / "tree"
    try:
        git(root, "worktree", "add", "--detach", "--quiet", str(tree), commit)
        return check(tree)
    finally:
        run_command(
            ["git", "-C", str(root), "worktree", "remove", "--force", str(tree)],
            allowed_executables=("git",),
            env=git_environment(),
            capture_output=True,
            text=True,
            check=False,
            timeout_seconds=GIT_TIMEOUT_S,
        )
        shutil.rmtree(scratch, ignore_errors=True)
        git(root, "worktree", "prune")


def last_commit(root: Path, *selector: str) -> str:
    """The last first-parent commit that `selector` picks, or an empty string."""
    return git(root, "log", "--first-parent", "-n", "1", "--format=%H", *selector).strip()


def is_rendered(path: str) -> bool:
    """Whether `make docs-render` writes this file and nobody edits it by hand."""
    return any(path == output or path.startswith(f"{output}/") for output in RENDERED_PATHS)


def is_state_render(paths: list[str]) -> bool:
    """Whether a commit that deletes a fragment and changed `paths` is a render.

    A render changes the ledger and otherwise only what `make docs-render`
    writes. A pull request that withdraws a fragment, edits the ledger by hand
    and changes other files is none: its tree may owe a render. Neither is an
    edit of the format page, which no render writes.
    """
    if any(path.startswith(f"{CONSUMED_DIR}/_") for path in paths):
        return False
    return STATE_LEDGER in paths and all(
        is_rendered(path) or path == STATE_LEDGER or path.startswith(f"{CONSUMED_DIR}/")
        for path in paths
    )


def consuming_commits(root: Path, *revisions: str) -> list[tuple[str, list[str]]]:
    """The first-parent commits that delete a file of docs/state.d, newest first.

    Each comes with the paths it changed. The history between `revisions` is
    read whole: a fixed number of commits would lose a render behind as many
    withdrawn fragments.
    """
    deleting = git(
        root,
        "log",
        "--first-parent",
        "--format=%H",
        "--no-renames",
        "--diff-filter=D",
        "--end-of-options",
        *revisions,
        "--",
        CONSUMED_DIR,
    ).split()
    return [
        (sha, git(root, "diff", "--no-renames", "--name-only", f"{sha}^1", sha).splitlines())
        for sha in deleting
    ]


def last_render_commit(root: Path, revision: str = "HEAD") -> str:
    """The last first-parent commit that touched a rendered file or consumed a fragment.

    A commit that only deletes a fragment (a revert) is not a render, see
    `is_state_render`.
    """
    paths = last_commit(root, "--end-of-options", revision, "--", *RENDERED_PATHS)
    newer = consuming_commits(root, revision, *([f"^{paths}"] if paths else []))
    return next((sha for sha, changed in newer if is_state_render(changed)), paths)


def renders_ledger(changed: list[str]) -> bool:
    """Whether a commit that changed these paths wrote the ledger as a render."""
    return STATE_LEDGER in changed and any(is_rendered(path) for path in changed)


def fragment_rows(root: Path, commit: str, path: str) -> set[str]:
    """The table rows of every version that the fragment `path` had up to `commit`.

    A render can be older than the last edit of the fragment it consumed, and
    it can come from a branch: versions that only a merged branch had count too.
    """
    versions = git(
        root,
        *("log", "-s", "--full-history", "--diff-merges=separate", "--no-renames"),
        *("--diff-filter=AMT", "--format=%H", "--end-of-options", commit, "--", path),
    ).split()
    texts = (git(root, "show", f"{sha}:{path}") for sha in dict.fromkeys(versions))
    return {line.strip() for text in texts for line in text.splitlines() if line.startswith("|")}


def withdrawn_rows(root: Path, commit: str) -> set[str]:
    """The table rows of fragments that a change before `commit` deleted without a render."""
    rows: set[str] = set()
    for sha, changed in consuming_commits(root, f"{commit}^1"):
        if is_state_render(changed) or renders_ledger(changed):
            continue
        deleted = git(
            root,
            *("diff", "--no-renames", "--diff-filter=D", "--name-only"),
            *(f"{sha}^1", sha, "--", CONSUMED_DIR),
        ).splitlines()
        for path in deleted:
            rows |= fragment_rows(root, f"{sha}^1", path)
    return rows


def restores_withdrawn_row(root: Path, commit: str) -> bool:
    """Whether `commit` adds the row of a withdrawn fragment to the ledger.

    A render computed before the withdrawal does. The merge that lands it
    deletes no fragment, because the withdrawal already did.
    """
    diff = git(root, "diff", "--unified=0", f"{commit}^1", commit, "--", STATE_LEDGER)
    added = {line[1:].strip() for line in diff.splitlines() if line.startswith("+|")}
    return bool(added) and not added.isdisjoint(withdrawn_rows(root, commit))


def ledger_renders(root: Path, revision: str) -> list[str]:
    """The commits whose ledger must be a render, oldest first.

    These are the renders, the release cut and any other commit that writes the
    ledger with a rendered file, and a commit that puts a withdrawn row back. A
    pull request that edits the ledger by hand is none of them.
    """
    touching = git(
        root,
        *("log", "--first-parent", "--reverse", "--format=%H", "--end-of-options"),
        *(revision, "--", STATE_LEDGER),
    ).split()
    consuming = dict(consuming_commits(root, revision))
    selected = []
    for sha in touching:
        changed = git(root, "diff", "--no-renames", "--name-only", f"{sha}^1", sha).splitlines()
        if (
            (sha in consuming and is_state_render(changed))
            or renders_ledger(changed)
            or restores_withdrawn_row(root, sha)
        ):
            selected.append(sha)
    return selected


def first_commit_after(root: Path, commit: str) -> tuple[str, int] | None:
    """The first first-parent commit after `commit` and its committer time."""
    out = git(root, "log", "--first-parent", "--reverse", "--format=%H %ct", f"{commit}..HEAD")
    lines = out.splitlines()
    if not lines:
        return None
    sha, stamp = lines[0].split()
    return sha, int(stamp)


def judge_owed(root: Path, render: str, now: float, bound_hours: float) -> Verdict:
    """Steps 2 and 3: the last render is exact and the owed one is young enough."""
    exact, output = render_check_at(root, render)
    if not exact:
        return Verdict(
            1,
            (
                output,
                f"::error title={TITLE}::the last render commit {render[:12]} is not the "
                "render of its fragments (make docs-render-check fails on its tree)",
            ),
        )
    first = first_commit_after(root, render)
    if first is None:
        return Verdict(
            1, (f"::error title={TITLE}::HEAD is the last render commit and still fails",)
        )
    sha, stamp = first
    age_hours = (now - stamp) / 3600.0
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(stamp))
    owed = f"render owed since {sha[:12]} ({when}, {age_hours:.1f} h ago)"
    if age_hours > bound_hours:
        return Verdict(1, (f"::error title={TITLE}::{owed}; the bound is {bound_hours:g} h",))
    return Verdict(0, (f"::warning title={TITLE}::{owed}; within the {bound_hours:g} h bound",))


def judge(root: Path, now: float, bound_hours: float) -> Verdict:
    """The whole check for the HEAD of `root`."""
    passed, output = render_check(root)
    if passed:
        return Verdict(0, ("check_render_on_master: the render at HEAD is current",))
    render = last_render_commit(root)
    if not render:
        return Verdict(1, (output, f"::error title={TITLE}::no commit of HEAD carries a render"))
    verdict = judge_owed(root, render, now, bound_hours)
    return Verdict(verdict.status, (output, *verdict.lines))


def merge_group_base_error(root: Path, base: str) -> str | None:
    """Return an `::error` line when `base` is not a full ancestor commit ID of `HEAD`."""
    if not base:
        return f"::error title={TITLE}::missing merge-group base SHA"
    if FULL_COMMIT_ID_RE.fullmatch(base) is None:
        return f"::error title={TITLE}::merge-group base {base!r} is not a full commit ID"
    result = run_command(
        ["git", "-C", str(root), "merge-base", "--is-ancestor", "--end-of-options", base, "HEAD"],
        allowed_executables=("git",),
        env=git_environment(),
        capture_output=True,
        text=True,
        check=False,
        timeout_seconds=GIT_TIMEOUT_S,
    )
    if result.returncode == 0:
        return None
    if result.returncode == 1:
        return f"::error title={TITLE}::merge-group base {base[:12]} is not an ancestor of HEAD"
    stderr_lines = result.stderr.strip().splitlines()
    first_line = stderr_lines[0] if stderr_lines else "no stderr output"
    return (
        f"::error title={TITLE}::git merge-base --is-ancestor failed for "
        f"{base[:12]} (rc {result.returncode}): {first_line}"
    )


def judge_merge_group(root: Path, base: str) -> Verdict:
    """Check the last render in the group, and every ledger the group rendered.

    The render check compares the last render with the fragments in its own
    tree. docs/state.md has no such comparison once its fragments are gone, so
    each commit that rendered it is replayed from its parent: a change that
    landed before it in the group must not leave a row twice, lost or stale.
    `base` must be a full commit ID that is an ancestor of `HEAD`.
    """
    error = merge_group_base_error(root, base)
    if error is not None:
        return Verdict(1, (error,))
    revision = f"{base}..HEAD"
    render = last_render_commit(root, revision)
    ledgers = ledger_renders(root, revision)
    if not render and not ledgers:
        return Verdict(0, ("check_render_on_master: no render commit in the merge group",))
    checks = [(render, render_check, "the render of its fragments")] if render else []
    checks += [
        (sha, ledger_replay, f"{STATE_LEDGER} of its parent with the parent's fragments applied")
        for sha in ledgers
    ]
    for sha, check, expected in checks:
        try:
            exact, output = render_check_at(root, sha, check)
        except ReplayError as exc:
            line = f"the ledger replay of merge-group commit {sha[:12]} failed, nothing was judged"
            return Verdict(1, (str(exc), f"::error title={TITLE}::{line}"))
        if not exact:
            again = "Re-render after the group's preceding changes land."
            if check is ledger_replay:
                again += f" To land a withdrawn row, add it as a fragment in {CONSUMED_DIR}/."
            line = f"merge-group render commit {sha[:12]} is not {expected}. {again}"
            return Verdict(1, (output, f"::error title={TITLE}::{line}"))
    last = render or ledgers[-1]
    return Verdict(0, (f"check_render_on_master: merge-group render {last[:12]} is exact",))


def owed_age_hours(root: Path, now: float, render: str) -> tuple[str, float]:
    """The first commit of the owed render and its age, starting at the root without a render."""
    if render:
        first = first_commit_after(root, render)
    else:
        out = git(root, "log", "--first-parent", "--reverse", "--format=%H %ct", "HEAD")
        root_sha, root_stamp = out.splitlines()[0].split()
        first = (root_sha, int(root_stamp))
    if first is None:
        return (render, float("inf"))
    sha, stamp = first
    return sha, (now - stamp) / 3600.0


def decide_pull_request(root: Path, now: float, open_after_hours: float) -> Verdict:
    """Open once a render is overdue or the last render was inexact on its own tree."""
    passed, _ = render_check(root)
    if passed:
        return Verdict(0, ("open=false", "owed_since="))
    render = last_render_commit(root)
    sha, age = owed_age_hours(root, now, render)
    due = age >= open_after_hours
    if render and not due:
        exact, _ = render_check_at(root, render)
        due = not exact
    decision = "true" if due else "false"
    return Verdict(0, (f"open={decision}", f"owed_since={sha}", f"owed_hours={age:.1f}"))


def _bind_group_base_arg(argv: list[str]) -> list[str]:
    """Bind `--group-base <value>` as `--group-base=<value>` so `-` values reach validation."""
    bound: list[str] = []
    skip_next = False
    end_of_opts = False
    for index, arg in enumerate(argv):
        if skip_next:
            skip_next = False
            continue
        if arg == "--":
            end_of_opts = True
        if not end_of_opts and arg == "--group-base" and index + 1 < len(argv):
            bound.append(f"--group-base={argv[index + 1]}")
            skip_next = True
            continue
        bound.append(arg)
    return bound


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse the master check, merge-group check or render workflow decision mode."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=REPO_ROOT)
    parser.add_argument("--bound-hours", type=float, default=DEFAULT_BOUND_HOURS)
    parser.add_argument("--now", type=float, default=None, help="epoch seconds (tests)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--group-base", metavar="SHA", help="check renders in SHA..HEAD")
    mode.add_argument(
        "--open-after-hours",
        type=float,
        default=None,
        help="decide whether to open the render pull request instead of judging (ADR-3373)",
    )
    return parser.parse_args(_bind_group_base_arg(argv))


def main(argv: list[str]) -> int:
    """Print the selected mode's verdict and return its exit status."""
    args = parse_args(argv)
    root = args.root.resolve()
    now = time.time() if args.now is None else args.now
    if args.group_base is not None:
        verdict = judge_merge_group(root, args.group_base)
    elif args.open_after_hours is not None:
        verdict = decide_pull_request(root, now, args.open_after_hours)
    else:
        verdict = judge(root, now, args.bound_hours)
    for line in verdict.lines:
        if line:
            print(line)
    return verdict.status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
