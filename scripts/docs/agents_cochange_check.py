#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Require co-changed tests naming an explicit ``AGENTS.d`` governed path to join ``paths:``.

For every topic page ``G`` under any ``AGENTS.d/`` directory (skipping basenames
starting with ``_``), take its explicit ``paths:`` entries (entries without
``*``, ``?`` or ``[``). For every changed test file ``T`` (basename
``test_*.py``, ``test-*.sh`` or ``*_test.go``) that ``G``'s ``paths:`` does not
cover (exact entry or ``fnmatch`` glob), report ``T`` when ``T``'s text names an
explicit entry ``P`` of ``G`` and ``P`` is also in the change.

Change selection:
- When ``PRE_COMMIT_FROM_REF`` and ``PRE_COMMIT_TO_REF`` are both non-empty,
  read ``git diff --name-only --diff-filter=ACMR FROM...TO`` and inspect blobs
  from ``PRE_COMMIT_TO_REF``.
- Otherwise read ``git diff --cached --name-only --diff-filter=ACMR`` and
  inspect the working tree.
- During a merge (``MERGE_HEAD`` present), keep only the staged paths that also
  differ from every merged head: the resolution set ``pre-commit`` itself
  selects. The other side's changes were checked where they were committed.
- With a ref range, keep only the paths that also differ from the default
  branch (``refs/remotes/origin/HEAD``, else ``refs/remotes/origin/master``),
  so a push whose new commits merge ``master`` is not charged with what
  ``master`` brought. Without either ref the whole range counts.
- When the change set is empty (such as ``pre-commit run --all-files`` on a
  ``master`` push or merge group), print a one-line note and exit 0.

Exit status: 0 clean or empty diff, 1 findings reported, 2 Git/file/bound error.
"""

from __future__ import annotations

import argparse
import fnmatch
import itertools
import os
import posixpath
import re
import shutil
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.docs.agents_index import (  # noqa: E402
    PAGES_DIR,
    AgentsIndexError,
    parse_front_matter,
    split_front_matter,
)
from scripts.lib.new_scanner_findings import ToolError, revision_entries  # noqa: E402
from scripts.lib.safe_subprocess import (  # noqa: E402
    CommandOutputLimitExceeded,
    CommandTimedOut,
    CommandValidationError,
)
from scripts.lib.safe_subprocess import run as run_command  # noqa: E402

MAX_PAGES = 4_096
MAX_PAGE_ENTRIES = 64
MAX_CHANGED_FILES = 4_096
MAX_REPO_FILES = 262_144
MAX_FILE_BYTES = 4 * 1_048_576
MAX_GIT_OUTPUT_BYTES = 64 * 1_048_576
GIT_TIMEOUT_SECONDS = 60.0
MIN_PAGE_PARTS = 2
BATCH_HEADER_FIELDS = 3

GLOB_CHARS = frozenset("*?[")
COMMIT_SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
MAX_MERGE_HEAD_BYTES = 65 * 64
STAGED_DIFF_ARGS = (
    "diff",
    "-z",
    "--no-color",
    "--no-ext-diff",
    "--cached",
    "--name-only",
    "--diff-filter=ACMR",
)
DEFAULT_BRANCH_REFS = ("refs/remotes/origin/HEAD", "refs/remotes/origin/master")
REGULAR_MODES = frozenset({"100644", "100755"})
TEST_BASENAME_PATTERNS = ("test_*.py", "test-*.sh", "*_test.go")
EMPTY_DIFF_MESSAGE = (
    "agents_cochange_check: no diff to compare; pull-request runs cover co-changed tests."
)


class CochangeError(RuntimeError):
    """A Git command, file read, front-matter parse or input cap failed."""


@dataclass(frozen=True)
class TopicPage:
    """Parsed ``paths:`` contract of one ``AGENTS.d/<slug>.md`` topic page."""

    path: str
    paths: tuple[str, ...]
    explicit_paths: tuple[str, ...]


def git_environment(root: Path) -> dict[str, str]:
    """Return the Git environment for ``root``, keeping index variables only on ``ROOT``."""
    if root.resolve() == ROOT.resolve():
        return dict(os.environ)
    return {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}


def _git_executable() -> str:
    """Resolve the ``git`` binary on ``PATH`` or raise :class:`CochangeError`."""
    git = shutil.which("git")
    if git is None:
        raise CochangeError("git executable not found on PATH")
    return git


def _run_git_text(root: Path, args: Sequence[str]) -> str:
    """Run a bounded read-only Git command in ``root`` and return decoded stdout."""
    git = _git_executable()
    try:
        result = run_command(
            [git, "-C", str(root), *args],
            allowed_executables=(git,),
            env=git_environment(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout_seconds=GIT_TIMEOUT_SECONDS,
            max_output_bytes=MAX_GIT_OUTPUT_BYTES,
        )
    except (
        OSError,
        UnicodeDecodeError,
        CommandTimedOut,
        CommandOutputLimitExceeded,
        CommandValidationError,
    ) as exc:
        raise CochangeError(f"git {' '.join(args[:2])}: {exc}") from exc
    if result.returncode != 0:
        raise CochangeError(
            f"git {' '.join(args[:2])} exited {result.returncode}: {result.stderr.strip()}"
        )
    return result.stdout


def _run_git_bytes(root: Path, args: Sequence[str], *, input_data: bytes) -> bytes:
    """Run a bounded binary Git command in ``root`` with ``input_data`` on stdin."""
    git = _git_executable()
    try:
        result = run_command(
            [git, "-C", str(root), *args],
            allowed_executables=(git,),
            env=git_environment(root),
            input_data=input_data,
            capture_output=True,
            text=False,
            check=False,
            timeout_seconds=GIT_TIMEOUT_SECONDS,
            max_output_bytes=MAX_GIT_OUTPUT_BYTES,
        )
    except (
        OSError,
        CommandTimedOut,
        CommandOutputLimitExceeded,
        CommandValidationError,
    ) as exc:
        raise CochangeError(f"git {' '.join(args[:2])}: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise CochangeError(f"git {' '.join(args[:2])} exited {result.returncode}: {detail}")
    return result.stdout


def ref_range_from_env(environ: Mapping[str, str] | None = None) -> tuple[str, str] | None:
    """Return ``(from_ref, to_ref)`` when both pre-commit ref variables are non-empty."""
    env = os.environ if environ is None else environ
    from_ref = (env.get("PRE_COMMIT_FROM_REF") or "").strip()
    to_ref = (env.get("PRE_COMMIT_TO_REF") or "").strip()
    if not (from_ref and to_ref):
        return None
    if from_ref.startswith("-") or to_ref.startswith("-"):
        raise CochangeError("invalid git revision in PRE_COMMIT_FROM_REF or PRE_COMMIT_TO_REF")
    return from_ref, to_ref


def _split_nul_records(output: str, limit: int, bound_name: str) -> tuple[str, ...]:
    """Split NUL-terminated Git output while enforcing ``limit``."""
    if not output:
        return ()
    if not output.endswith("\0"):
        raise CochangeError("unterminated NUL-delimited git output")
    items = output[:-1].split("\0", limit + 1)
    if len(items) > limit:
        raise CochangeError(f"input exceeds {bound_name} ({limit})")
    return tuple(item for item in items[:limit] if item)


def merge_heads(root: Path) -> tuple[str, ...]:
    """Return the commits ``MERGE_HEAD`` names in ``root``, or ``()`` outside a merge."""
    git_path = Path(_run_git_text(root, ("rev-parse", "--git-path", "MERGE_HEAD")).strip())
    merge_head = git_path if git_path.is_absolute() else root / git_path
    try:
        with merge_head.open("rb") as handle:
            raw = handle.read(MAX_MERGE_HEAD_BYTES + 1)
    except FileNotFoundError:
        return ()
    except OSError as exc:
        raise CochangeError(f"MERGE_HEAD: {exc}") from exc
    if len(raw) > MAX_MERGE_HEAD_BYTES:
        raise CochangeError(f"MERGE_HEAD exceeds MAX_MERGE_HEAD_BYTES ({MAX_MERGE_HEAD_BYTES})")
    heads = tuple(raw.decode("ascii", "replace").split())
    if not heads or not all(COMMIT_SHA_RE.fullmatch(head) for head in heads):
        raise CochangeError(f"MERGE_HEAD names no commit: {merge_head}")
    return heads


def _staged_files(root: Path, against: str | None = None) -> tuple[str, ...]:
    """Return staged ``ACMR`` paths that differ from ``HEAD``, or from ``against`` when given."""
    args = STAGED_DIFF_ARGS if against is None else (*STAGED_DIFF_ARGS, "--end-of-options", against)
    return _split_nul_records(_run_git_text(root, args), MAX_CHANGED_FILES, "MAX_CHANGED_FILES")


def _range_files(root: Path, span: str) -> tuple[str, ...]:
    """Return ``ACMR`` paths of ``git diff`` over the three-dot revision ``span``."""
    args = (
        "diff",
        "-z",
        "--no-color",
        "--no-ext-diff",
        "--name-only",
        "--diff-filter=ACMR",
        "--end-of-options",
        span,
    )
    return _split_nul_records(_run_git_text(root, args), MAX_CHANGED_FILES, "MAX_CHANGED_FILES")


def default_branch_commit(root: Path) -> str | None:
    """Return the commit of the first ``DEFAULT_BRANCH_REFS`` entry present, or ``None``."""
    listing = _run_git_text(
        root, ("for-each-ref", "--format=%(refname) %(objectname)", *DEFAULT_BRANCH_REFS)
    )
    found: dict[str, str] = {}
    for line in itertools.islice(listing.splitlines(), MAX_PAGES):
        name, _, sha = line.partition(" ")
        found[name] = sha
    for ref in DEFAULT_BRANCH_REFS:
        sha = found.get(ref, "")
        if COMMIT_SHA_RE.fullmatch(sha):
            return sha
    return None


def changed_files(root: Path, ref_range: tuple[str, str] | None) -> tuple[str, ...]:
    """Return repository-relative ``ACMR`` changed paths from refs or the staged index.

    During a merge only the resolution set counts: a staged path stays when it
    also differs from every merged head, as ``pre-commit`` selects files there.
    A ref range keeps only paths that also differ from the default branch, so
    the changes a merged ``master`` brought into the range do not count.
    """
    if ref_range is None:
        changed = _staged_files(root)
        for head in merge_heads(root):
            theirs = frozenset(_staged_files(root, head))
            changed = tuple(path for path in changed if path in theirs)
        return changed
    from_ref, to_ref = ref_range
    changed = _range_files(root, f"{from_ref}...{to_ref}")
    default = default_branch_commit(root)
    if default is None:
        return changed
    own = frozenset(_range_files(root, f"{default}...{to_ref}"))
    return tuple(path for path in changed if path in own)


def is_explicit_path(pattern: str) -> bool:
    """Return True when ``pattern`` contains no ``fnmatch`` wildcard characters."""
    return GLOB_CHARS.isdisjoint(pattern)


def is_test_path(path: str) -> bool:
    """Return True when ``path`` has one of the three checked test basename shapes."""
    name = posixpath.basename(path)
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in TEST_BASENAME_PATTERNS)


def is_topic_page(path: str) -> bool:
    """Return True when ``path`` is a non-underscore ``.md`` topic page under ``AGENTS.d/``."""
    parts = path.split("/")
    name = parts[-1]
    return (
        len(parts) >= MIN_PAGE_PARTS
        and parts[-2] == PAGES_DIR
        and name.endswith(".md")
        and not name.startswith("_")
    )


def owner_directory(page_path: str) -> str:
    """Return the directory owning ``page_path``'s ``AGENTS.d/`` (empty at repo root)."""
    parts = page_path.split("/")
    return "/".join(parts[:-2])


def page_covers_test(patterns: Sequence[str], test_path: str) -> bool:
    """Return True when ``test_path`` matches any exact or ``fnmatch`` entry in ``patterns``."""
    return any(
        test_path == pattern or fnmatch.fnmatchcase(test_path, pattern)
        for pattern in patterns[:MAX_PAGE_ENTRIES]
    )


def mentions_path(text: str, explicit_path: str) -> bool:
    """Return True when ``text`` names ``explicit_path`` literally or via joined segments."""
    sep = r"""(?:/|["']\s*(?:/|,)\s*["'])"""
    parts = explicit_path.split("/")
    if len(parts) > MAX_PAGE_ENTRIES:
        raise CochangeError(f"{explicit_path}: path depth exceeds MAX_PAGE_ENTRIES")
    body = sep.join(re.escape(part) for part in parts[:MAX_PAGE_ENTRIES])
    pattern = rf"(?<![A-Za-z0-9_.-]){body}(?![A-Za-z0-9_-]|\.[A-Za-z0-9_-])"
    return re.search(pattern, text) is not None


def _parse_topic_page(page_path: str, raw: bytes) -> TopicPage:
    """Decode and parse front matter of ``page_path`` using ``agents_index``."""
    if len(raw) > MAX_FILE_BYTES:
        raise CochangeError(f"{page_path}: exceeds MAX_FILE_BYTES ({MAX_FILE_BYTES})")
    try:
        text = raw.decode("utf-8")
        front, _ = split_front_matter(text, page_path)
        paths, _, _ = parse_front_matter(front, page_path)
    except (UnicodeDecodeError, AgentsIndexError) as exc:
        raise CochangeError(str(exc)) from exc
    if len(paths) > MAX_PAGE_ENTRIES:
        raise CochangeError(
            f"{page_path}: paths entries ({len(paths)}) exceed MAX_PAGE_ENTRIES ({MAX_PAGE_ENTRIES})"
        )
    explicit = tuple(entry for entry in paths[:MAX_PAGE_ENTRIES] if is_explicit_path(entry))
    return TopicPage(page_path, paths, explicit)


def _read_worktree_bytes(root: Path, rel_path: str, root_resolved: Path) -> bytes:
    """Read up to ``MAX_FILE_BYTES`` from regular in-tree file ``rel_path``."""
    target = root / rel_path
    try:
        if target.is_symlink() or not target.resolve().is_relative_to(root_resolved):
            raise CochangeError(f"{rel_path}: path is a symlink or escapes repository root")
        if not target.is_file():
            raise CochangeError(f"{rel_path}: not a regular file")
        with target.open("rb") as handle:
            raw = handle.read(MAX_FILE_BYTES + 1)
    except OSError as exc:
        raise CochangeError(f"{rel_path}: {exc}") from exc
    if len(raw) > MAX_FILE_BYTES:
        raise CochangeError(f"{rel_path}: exceeds MAX_FILE_BYTES ({MAX_FILE_BYTES})")
    return raw


def _load_worktree_inputs(
    root: Path, test_paths: Sequence[str]
) -> tuple[list[TopicPage], list[tuple[str, str]]]:
    """Load topic pages and changed test texts from the working tree."""
    root_resolved = root.resolve()
    listing = _run_git_text(root, ("ls-files", "-z", "--cached", "--others", "--exclude-standard"))
    candidates = _split_nul_records(listing, MAX_REPO_FILES, "MAX_REPO_FILES")
    page_paths = sorted(
        path
        for path in candidates[:MAX_REPO_FILES]
        if is_topic_page(path) and not (root / path).is_symlink() and (root / path).is_file()
    )
    if len(page_paths) > MAX_PAGES:
        raise CochangeError(f"topic pages ({len(page_paths)}) exceed MAX_PAGES ({MAX_PAGES})")
    pages = [
        _parse_topic_page(path, _read_worktree_bytes(root, path, root_resolved))
        for path in page_paths[:MAX_PAGES]
    ]
    tests: list[tuple[str, str]] = []
    for test_path in test_paths[:MAX_CHANGED_FILES]:
        if (root / test_path).is_symlink():
            continue
        raw = _read_worktree_bytes(root, test_path, root_resolved)
        tests.append((test_path, raw.decode("utf-8", errors="replace")))
    return pages, tests


def _cat_blobs(root: Path, requests: Sequence[tuple[str, str]]) -> dict[str, bytes]:
    """Read requested ``(path, oid)`` blobs in one ``git cat-file --batch`` call."""
    if not requests:
        return {}
    limit = MAX_PAGES + MAX_CHANGED_FILES
    payload = "".join(f"{oid}\n" for _, oid in requests[:limit]).encode("ascii")
    data = _run_git_bytes(root, ("cat-file", "--batch"), input_data=payload)
    blobs: dict[str, bytes] = {}
    offset = 0
    for path, _ in requests[:limit]:
        newline = data.find(b"\n", offset)
        if newline < 0:
            raise CochangeError(f"{path}: truncated git cat-file --batch header")
        header = data[offset:newline].decode("ascii", errors="replace").split()
        if len(header) != BATCH_HEADER_FIELDS or header[1] != "blob" or not header[2].isdigit():
            raise CochangeError(f"{path}: unexpected git object header {' '.join(header)!r}")
        size = int(header[2])
        if size > MAX_FILE_BYTES:
            raise CochangeError(f"{path}: exceeds MAX_FILE_BYTES ({MAX_FILE_BYTES})")
        body_end = newline + 1 + size
        if body_end + 1 > len(data) or data[body_end : body_end + 1] != b"\n":
            raise CochangeError(f"{path}: truncated git cat-file --batch payload")
        blobs[path] = data[newline + 1 : body_end]
        offset = body_end + 1
    return blobs


def _load_revision_inputs(
    root: Path, to_ref: str, test_paths: Sequence[str]
) -> tuple[list[TopicPage], list[tuple[str, str]]]:
    """Load topic pages and changed test texts from committed tree ``to_ref``."""
    git = _git_executable()
    try:
        entries = revision_entries(git, root, to_ref)
    except (
        ToolError,
        OSError,
        CommandTimedOut,
        CommandOutputLimitExceeded,
        CommandValidationError,
    ) as exc:
        raise CochangeError(str(exc)) from exc
    if len(entries) > MAX_REPO_FILES:
        raise CochangeError(f"tree entries exceed MAX_REPO_FILES ({MAX_REPO_FILES})")
    page_paths = sorted(
        path
        for path, (mode, _) in itertools.islice(entries.items(), MAX_REPO_FILES)
        if mode in REGULAR_MODES and is_topic_page(path)
    )
    if len(page_paths) > MAX_PAGES:
        raise CochangeError(f"topic pages ({len(page_paths)}) exceed MAX_PAGES ({MAX_PAGES})")
    regular_tests = [
        path
        for path in test_paths[:MAX_CHANGED_FILES]
        if path in entries and entries[path][0] in REGULAR_MODES
    ]
    requests = [(path, entries[path][1]) for path in [*page_paths[:MAX_PAGES], *regular_tests]]
    blobs = _cat_blobs(root, requests)
    pages = [_parse_topic_page(path, blobs[path]) for path in page_paths[:MAX_PAGES]]
    tests = [(path, blobs[path].decode("utf-8", errors="replace")) for path in regular_tests]
    return pages, tests


def format_finding(test_path: str, governed_path: str, page_path: str) -> str:
    """Format an actionable co-change finding naming ``T``, ``P``, ``G`` and ``--write``."""
    directory = owner_directory(page_path)
    regen = (
        f"python3 scripts/docs/agents_index.py --write {directory}"
        if directory
        else "python3 scripts/docs/agents_index.py --write"
    )
    return (
        f"agents_cochange_check: {test_path} names {governed_path} (both in change), "
        f"which {page_path} governs without covering {test_path}; "
        f"add `{test_path}` to `paths:` in {page_path} and regenerate the index "
        f"(`{regen}`)"
    )


def find_cochange_violations(
    pages: Sequence[TopicPage],
    tests: Sequence[tuple[str, str]],
    changed: frozenset[str],
) -> list[str]:
    """Return sorted finding messages for every uncovered ``(T, P, G)`` co-change."""
    findings: list[str] = []
    for page in pages[:MAX_PAGES]:
        changed_explicit = [
            entry for entry in page.explicit_paths[:MAX_PAGE_ENTRIES] if entry in changed
        ]
        if not changed_explicit:
            continue
        for test_path, test_text in tests[:MAX_CHANGED_FILES]:
            if page_covers_test(page.paths, test_path):
                continue
            for governed in changed_explicit[:MAX_PAGE_ENTRIES]:
                if mentions_path(test_text, governed):
                    findings.append(format_finding(test_path, governed, page.path))
    return sorted(set(findings))


def check_repository(root: Path, environ: Mapping[str, str] | None = None) -> tuple[int, list[str]]:
    """Run the co-change check on ``root`` and return ``(exit_code, findings)``."""
    resolved_root = root.resolve()
    ref_range = ref_range_from_env(environ)
    changed = changed_files(resolved_root, ref_range)
    if not changed:
        print(EMPTY_DIFF_MESSAGE)
        return 0, []
    test_paths = sorted(path for path in changed[:MAX_CHANGED_FILES] if is_test_path(path))
    if ref_range is not None:
        pages, tests = _load_revision_inputs(resolved_root, ref_range[1], test_paths)
    else:
        pages, tests = _load_worktree_inputs(resolved_root, test_paths)
    findings = find_cochange_violations(pages, tests, frozenset(changed))
    return (1 if findings else 0), findings


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point: exit 0 on clean/empty diff, 1 on findings, 2 on error."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root")
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        status, findings = check_repository(args.root)
    except CochangeError as exc:
        print(f"agents_cochange_check: error: {exc}", file=sys.stderr)
        return 2
    for finding in findings:
        print(finding, file=sys.stderr)
    return status


if __name__ == "__main__":
    sys.exit(main())
