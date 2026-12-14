#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Refuse changelog fragments whose claims link no tracked evidence.

A fragment under ``changelog.d/<type>/`` states what a change does, and the rendered
``CHANGELOG.md`` carries that claim to readers, so the fragment links the tracked file or
test that shows it. A fragment is linked when its text holds a complete Markdown link
``[text](target)`` whose target names a file or directory in the Git index (no URL scheme,
not a bare ``#anchor``, not outside the repository); a file on disk that is not tracked or
staged does not count. The render places fragments in the root ``CHANGELOG.md``, so
targets are relative to the repository root.

Fragments written before this check are listed in
``.config/lint-exceptions.d/changelog-fragment-evidence-link.toml`` (format and expiry:
``scripts/ci/lint_exceptions.py``) until the next release cut archives them. A listed
fragment passes while it is unchanged. Once it changes, it must gain its link and leave the
list in the same commit. A fragment counts as changed when it is staged, when the pull-request
workflow runs the whole tree (there ``EVENT`` names a pull-request event and the pull
request's files since ``BASE_SHA`` count as changed, ``scripts/ci/precommit_scope.py``), or
when pre-commit runs on a ref range (``PRE_COMMIT_FROM_REF`` and ``PRE_COMMIT_TO_REF``, as on
a pre-push run) and the branch changed it. A push range of a branch that merged ``master``
also carries master's own fragment edits, so a fragment in the range counts only when it also
differs from the default branch, the scope ``scripts/docs/agents_cochange_check.py`` gives
AGENTS.d co-change. With ``PRE_COMMIT_FROM_REF`` alone, or no default-branch ref to compare
with, every fragment pre-commit passes counts as changed.

Exit 0 when every fragment passes, 1 on a finding, 2 when Git cannot be read.
"""

from __future__ import annotations

import itertools
import os
import posixpath
import re
import sys
from collections.abc import Collection, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import lint_exceptions  # noqa: E402  # the shared exception list reader, beside this file

from scripts.docs import agents_cochange_check  # noqa: E402  # the branch-own range scope
from scripts.lib.safe_subprocess import run as run_command  # noqa: E402

RULE = "changelog-fragment-evidence-link"
LIST_FILE = lint_exceptions.LIST_DIR / f"{RULE}.toml"
# A complete inline link: [text](target), the target bare or in a paired <>, an optional
# "title", and the closing parenthesis. Link text excludes "[" so a run of unclosed brackets
# costs linear time.
LINK = re.compile(
    r"\[[^\[\]\n]*\]\(\s*(?:<([^<>\s]+)>|([^()<>\s]+))(?:\s+(?:\"[^\"\n]*\"|'[^'\n]*'))?\s*\)"
)
SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
MAX_LINKS = 256
MAX_CHARS = 32768  # the largest fragment is under 3 KB; a cap bounds the scan regardless


def link_targets(text: str) -> list[str]:
    """The targets of the Markdown links in ``text``, at most ``MAX_LINKS``."""
    return [
        match.group(1) or match.group(2)
        for match in itertools.islice(LINK.finditer(text), MAX_LINKS)
    ]


def index_directories(tracked: Collection[str]) -> frozenset[str]:
    """Every directory that holds a path of ``tracked``."""
    directories: set[str] = set()
    for path in tracked:
        parent = posixpath.dirname(path)
        while parent and parent not in directories:
            directories.add(parent)
            parent = posixpath.dirname(parent)
    return frozenset(directories)


def names_tracked_path(
    target: str, tracked: Collection[str], directories: Collection[str], root: Path
) -> bool:
    """True when ``target`` names a file or directory of the Git index that exists under ``root``.

    No scheme, anchor or absolute path counts; a path that is missing on disk, or a symlink
    that resolves outside ``root``, does not count either.
    """
    if SCHEME.match(target) or target.startswith("#"):
        return False
    path = target.split("#", 1)[0].split("?", 1)[0]
    if not path or path.startswith("/"):
        return False
    path = posixpath.normpath(path)
    if path == ".." or path.startswith("../"):
        return False
    if path not in tracked and path not in directories:
        return False
    try:
        resolved = (root / path).resolve(strict=True)
    except (OSError, RuntimeError):  # missing, or a symlink loop
        return False
    return resolved.is_relative_to(root.resolve())


def is_linked(
    text: str, tracked: Collection[str], directories: Collection[str], root: Path
) -> bool:
    """True when ``text`` links at least one file or directory of the Git index under ``root``."""
    return any(
        names_tracked_path(target, tracked, directories, root) for target in link_targets(text)
    )


def git_paths(root: Path, args: Sequence[str]) -> frozenset[str] | None:
    """The NUL-separated paths ``git <args> -z`` prints, or ``None`` when Git fails."""
    result = run_command(
        ["git", *args, "-z"],
        allowed_executables=("git",),
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout_seconds=30,
    )
    if result.returncode != 0:
        return None
    return frozenset(name for name in result.stdout.split("\0") if name)


def staged_paths(root: Path) -> frozenset[str] | None:
    """Repository-relative paths staged for the next commit, or ``None`` when Git fails."""
    return git_paths(root, ("diff", "--cached", "--name-only"))


def index_paths(root: Path) -> frozenset[str] | None:
    """Every path in the Git index (tracked or staged), or ``None`` when Git fails."""
    return git_paths(root, ("ls-files",))


def pull_request_changes() -> frozenset[str] | None:
    """Files a pull-request workflow run changed since ``BASE_SHA``; empty outside one.

    ``None`` when the run is a pull request but its file list cannot be read.
    """
    event = os.environ.get("EVENT", "")
    if not event:
        # Local runs set no EVENT. precommit_scope imports PyYAML, which the hook itself does
        # not need, so only a workflow run imports it.
        return frozenset()
    import precommit_scope  # noqa: PLC0415  # workflow runs only, see above

    if event not in precommit_scope.PULL_REQUEST_EVENTS:
        return frozenset()
    changed = precommit_scope.changed_files(os.environ.get("BASE_SHA", ""))
    return None if changed is None else frozenset(changed)


def push_range_changes() -> frozenset[str] | None:
    """Files a ref-range run changed on its own branch; empty outside one.

    ``None`` when the range cannot be read. Paths that only a merged default branch brought
    into the range do not count (``agents_cochange_check.changed_files``).
    """
    try:
        ref_range = agents_cochange_check.ref_range_from_env()
        if ref_range is None:
            return frozenset()
        return frozenset(agents_cochange_check.changed_files(ROOT, ref_range))
    except agents_cochange_check.CochangeError:
        return None


def fragment_finding(path: str, root: Path, tracked: Collection[str]) -> str:
    """The finding for an unlisted fragment, or an empty string when it is linked."""
    try:
        text = (root / path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return f"{path}: unreadable: {exc}"
    if len(text) > MAX_CHARS:
        return f"{path}: {len(text)} characters, more than {MAX_CHARS}; split the fragment"
    if is_linked(text, tracked, index_directories(tracked), root):
        return ""
    return (
        f"{path}: no link to tracked evidence; link the file or test that shows the claim, "
        "for example [`name`](scripts/ci/name.py)"
    )


def findings(
    paths: Sequence[str],
    root: Path,
    changed: Collection[str],
    every_changed: bool,
    tracked: Collection[str],
) -> list[str]:
    """Findings for ``paths``: unlinked fragments and changed fragments still on the list.

    ``changed`` names the fragments this run changed; ``every_changed`` counts every one
    of ``paths`` as changed, for a ref-range run that has no range to compare.
    """
    relative = [lint_exceptions.relative(path, root) for path in paths]
    unlisted = set(lint_exceptions.still_read(RULE, relative, root))
    found: list[str] = []
    for path in relative:
        if path not in unlisted:
            if every_changed or path in changed:
                found.append(
                    f"{path}: changed while listed in {LIST_FILE}; add its evidence link and "
                    "remove its entry in the same commit"
                )
            continue
        finding = fragment_finding(path, root, tracked)
        if finding:
            found.append(finding)
    return found


def main(argv: Sequence[str] | None = None) -> int:
    """Check the fragment paths pre-commit passes."""
    paths = list(sys.argv[1:] if argv is None else argv)
    if not paths:
        return 0
    staged = staged_paths(ROOT)
    if staged is None:
        print("check-fragment-evidence-links: git diff --cached failed", file=sys.stderr)
        return 2
    pull_request = pull_request_changes()
    if pull_request is None:
        print("check-fragment-evidence-links: pull request file list unreadable", file=sys.stderr)
        return 2
    tracked = index_paths(ROOT)
    if tracked is None:
        print("check-fragment-evidence-links: git ls-files failed", file=sys.stderr)
        return 2
    in_range = push_range_changes()
    if in_range is None:
        print("check-fragment-evidence-links: push range unreadable", file=sys.stderr)
        return 2
    # A from-ref without a to-ref names no range to compare: every passed fragment counts.
    whole = bool(os.environ.get("PRE_COMMIT_FROM_REF")) and not os.environ.get("PRE_COMMIT_TO_REF")
    found = findings(paths, ROOT, staged | pull_request | in_range, whole, tracked)
    for line in found:
        print(line)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
