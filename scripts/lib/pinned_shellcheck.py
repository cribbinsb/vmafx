# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Resolve the ShellCheck executable pinned by the repository's pre-commit config."""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from scripts.lib.safe_subprocess import (
    CommandFailed,
    CommandOutputLimitExceeded,
    CommandTimedOut,
    CommandValidationError,
    resolve_executable,
    run,
)

CONFIG = Path(__file__).resolve().parents[2] / ".pre-commit-config.yaml"
SHELLCHECK_REPO = "https://github.com/shellcheck-py/shellcheck-py"
MAX_CONFIG_LINES = 16_384
COMMENT_OR_BLANK = re.compile(r"^[ \t]*(?:#.*)?$", re.ASCII)
REPOS_HEADER = re.compile(r"^repos:[ \t]*(?:#.*)?$", re.ASCII)
HOOKS_HEADER = re.compile(r"^hooks:[ \t]*(?:#.*)?$", re.ASCII)
SHELLCHECK_REPO_LINE = re.compile(
    rf"^- repo:[ \t]+{re.escape(SHELLCHECK_REPO)}(?:[ \t]+#.*)?$", re.ASCII
)
REV_KEY = re.compile(r"^rev[ \t]*:.*$", re.ASCII)
REV_VALUE = re.compile(
    r"^rev:[ \t]+(?:(v\d+\.\d+\.\d+\.\d+)|'(v\d+\.\d+\.\d+\.\d+)'|\"(v\d+\.\d+\.\d+\.\d+)\")"
    r"(?:[ \t]+#.*)?[ \t]*$",
    re.ASCII,
)
VERSION_LINE = re.compile(r"^version:[ \t]*(\d+\.\d+\.\d+)[ \t]*\r?$", re.MULTILINE | re.ASCII)
VERSION_TIMEOUT_S = 10


class ShellCheckError(RuntimeError):
    """The configured ShellCheck pin or the selected executable is invalid."""

    def __init__(self, message: str, *, not_found: bool = False) -> None:
        """Record whether the selected executable was unavailable."""
        super().__init__(message)
        self.not_found = not_found


@dataclass
class _ScanState:
    """State of the allow-list scan over .pre-commit-config.yaml."""

    saw_repos: bool = False
    in_repos: bool = False
    repo_indent: int | None = None
    saw_shellcheck: bool = False
    in_shellcheck: bool = False
    in_hooks: bool = False
    rev: str | None = None


def _close_shellcheck_block(state: _ScanState, source: str) -> None:
    """Ensure a closing ShellCheck repo block carried its rev: line."""
    if state.in_shellcheck and state.rev is None:
        raise ShellCheckError(f"{source}: missing rev for {SHELLCHECK_REPO}")
    state.in_shellcheck = False
    state.in_hooks = False


def _parse_rev_entry(stripped: str, current_rev: str | None, source: str) -> str:
    """Validate one allow-listed rev: line inside the ShellCheck repo block."""
    if current_rev is not None:
        raise ShellCheckError(f"{source}: duplicate rev for {SHELLCHECK_REPO}")
    match = REV_VALUE.fullmatch(stripped)
    if match is None:
        raise ShellCheckError(f"{source}: invalid rev for {SHELLCHECK_REPO}: {stripped!r}")
    return match[1] or match[2] or match[3]


def _step_shellcheck_member(
    state: _ScanState, stripped: str, indent: int, repo_indent: int, source: str
) -> None:
    """Process one indented line inside the ShellCheck repo block."""
    key_indent = repo_indent + 2
    if indent == key_indent:
        state.in_hooks = False
        if REV_KEY.fullmatch(stripped):
            state.rev = _parse_rev_entry(stripped, state.rev, source)
            return
        if HOOKS_HEADER.fullmatch(stripped):
            state.in_hooks = True
            return
        raise ShellCheckError(
            f"{source}: unsupported entry in {SHELLCHECK_REPO} block: {stripped!r}"
        )
    if indent < key_indent or not state.in_hooks or REV_KEY.fullmatch(stripped):
        raise ShellCheckError(f"{source}: unexpected line in {SHELLCHECK_REPO} block: {stripped!r}")


def _step_repo_item(state: _ScanState, stripped: str, source: str) -> None:
    """Process one sequence item at repo_indent under repos:."""
    if not stripped.startswith("- "):
        raise ShellCheckError(f"{source}: invalid repos: entry: {stripped!r}")
    _close_shellcheck_block(state, source)
    if SHELLCHECK_REPO_LINE.fullmatch(stripped):
        if state.saw_shellcheck:
            raise ShellCheckError(f"{source}: duplicate repo {SHELLCHECK_REPO}")
        state.saw_shellcheck = True
        state.in_shellcheck = True
        return
    if SHELLCHECK_REPO in stripped:
        raise ShellCheckError(
            f"{source}: unsupported repo entry for {SHELLCHECK_REPO}: {stripped!r}"
        )


def _step_top_line(state: _ScanState, stripped: str, indent: int, source: str) -> None:
    """Process one non-blank, non-comment line outside repos:."""
    if indent == 0 and REPOS_HEADER.fullmatch(stripped):
        if state.saw_repos:
            raise ShellCheckError(f"{source}: duplicate repos: section")
        state.saw_repos = True
        state.in_repos = True
        state.repo_indent = None
        return
    if SHELLCHECK_REPO in stripped:
        raise ShellCheckError(f"{source}: {SHELLCHECK_REPO} outside repos:")


def _step_repos_line(state: _ScanState, stripped: str, indent: int, source: str) -> None:
    """Process one non-blank, non-comment line while inside repos:."""
    if indent == 0 and not stripped.startswith("- "):
        _close_shellcheck_block(state, source)
        state.in_repos = False
        _step_top_line(state, stripped, indent, source)
        return
    if state.repo_indent is None:
        state.repo_indent = indent
    if indent < state.repo_indent:
        raise ShellCheckError(f"{source}: inconsistent indentation under repos:")
    if indent == state.repo_indent:
        _step_repo_item(state, stripped, source)
        return
    if state.in_shellcheck:
        _step_shellcheck_member(state, stripped, indent, state.repo_indent, source)
    elif SHELLCHECK_REPO in stripped:
        raise ShellCheckError(f"{source}: unexpected {SHELLCHECK_REPO} entry: {stripped!r}")


def _split_config_lines(text: str, source: str) -> list[str]:
    """Split and bound the LF/CRLF lines of a pre-commit config."""
    raw_lines = text.split("\n")
    if len(raw_lines) > MAX_CONFIG_LINES:
        raise ShellCheckError(f"{source}: exceeds {MAX_CONFIG_LINES} lines")
    return [line.removesuffix("\r") for line in raw_lines[:MAX_CONFIG_LINES]]


def parse_pin(text: str, source: str) -> tuple[str, str]:
    """Parse the binary version and Python package version from pre-commit config text."""
    lines = _split_config_lines(text, source)
    state = _ScanState()
    for line in lines[:MAX_CONFIG_LINES]:
        if COMMENT_OR_BLANK.fullmatch(line):
            continue
        stripped = line.lstrip(" ")
        if "\r" in stripped or stripped.startswith("\t"):
            raise ShellCheckError(f"{source}: invalid whitespace in {line!r}")
        indent = len(line) - len(stripped)
        if state.in_repos:
            _step_repos_line(state, stripped, indent, source)
        else:
            _step_top_line(state, stripped, indent, source)
    _close_shellcheck_block(state, source)
    if not state.saw_shellcheck or state.rev is None:
        raise ShellCheckError(f"{source}: missing repo {SHELLCHECK_REPO}")
    package = state.rev.removeprefix("v")
    return package.rsplit(".", 1)[0], package


def read_pin(config: Path) -> tuple[str, str]:
    """Read the binary version and Python package version from the ShellCheck revision."""
    try:
        raw = config.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ShellCheckError(f"{config}: cannot read the ShellCheck pin: {exc}") from exc
    return parse_pin(raw, str(config))


def _binary_error(
    binary: str, found: str, pinned: str, package: str, *, not_found: bool = False
) -> ShellCheckError:
    """Explain which binary was checked and how to get the required version."""
    return ShellCheckError(
        f"{binary}: {found} (pinned ShellCheck version: {pinned}). "
        f"Run pip install shellcheck-py=={package} in the active environment "
        f"or set SHELLCHECK_BIN to a shellcheck {pinned}.",
        not_found=not_found,
    )


def resolve_shellcheck() -> str:
    """Return the absolute executable path after checking its pinned version."""
    pinned, package = read_pin(CONFIG)
    configured = os.environ.get("SHELLCHECK_BIN")
    binary = configured if configured is not None else shutil.which("shellcheck")
    if not binary:
        location = (
            "shellcheck on PATH" if configured is None else "shellcheck (empty SHELLCHECK_BIN)"
        )
        raise _binary_error(location, "not found", pinned, package, not_found=True)
    path = str(Path(binary).expanduser().absolute())
    try:
        executable = resolve_executable(path)
        result = run(
            [executable, "--version"],
            allowed_executables=(executable,),
            capture_output=True,
            text=True,
            check=True,
            timeout_seconds=VERSION_TIMEOUT_S,
        )
    except (CommandValidationError, FileNotFoundError, PermissionError) as exc:
        raise _binary_error(path, "not found", pinned, package, not_found=True) from exc
    except (
        CommandFailed,
        CommandOutputLimitExceeded,
        CommandTimedOut,
        OSError,
        UnicodeError,
    ) as exc:
        raise _binary_error(path, f"version check failed: {exc}", pinned, package) from exc
    match = VERSION_LINE.search(result.stdout)
    if match is None:
        raise _binary_error(path, "unparseable version output", pinned, package)
    if match[1] != pinned:
        raise _binary_error(path, f"found version {match[1]}", pinned, package)
    return executable
