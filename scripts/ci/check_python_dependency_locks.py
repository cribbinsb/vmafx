#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Generate and verify hash-locked Python dependency inputs.

The committed lock files are the install authority.  The manifest binds each
lock to its source bytes and to one reviewed uv release; ``check`` is entirely
offline. ``bootstrap-uv`` prepares a temporary generator lock for a version bump
and ``write`` refreshes the committed locks.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Any, cast

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.lib.safe_subprocess import (
    CommandOutputLimitExceeded,
    CommandTimedOut,
    CommandValidationError,
    TextCommandResult,
    resolve_executable,
)
from scripts.lib.safe_subprocess import run as run_command

try:
    yaml: Any = importlib.import_module("yaml")
except ImportError:
    yaml = None

MANIFEST_PATH = Path("requirements/locks/manifest.json")
PATH_LOOKUP_ERRORS = (ValueError, OSError)
GIT_TIMEOUT_S = 60
# 10x the slowest cold-cache uv pip compile of the manifest: 10.6 s.
SUBPROCESS_TIMEOUT_S = 120
MAX_LOCK_BYTES = 4 * 1024 * 1024
MAX_INSTALL_SURFACE_BYTES = 256 * 1024
MAX_INSTALL_SURFACE_LINES = 4096
MAX_REQUIREMENTS_LINES = 65_536
MAX_HASHES_PER_REQUIREMENT = 1024
# pip removes a comment only at the start of the line or after whitespace.
REQUIREMENT_COMMENT_RE = re.compile(r"(?<!\S)#.*$")
HASH_RE = re.compile(r"--hash=sha256:[0-9a-f]{64}(?:\s|$)")
EXACT_REQUIREMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+(?:\[[A-Za-z0-9_,.-]+\])?==[^;\s]+")
EXACT_INPUT_PIN_RE = re.compile(
    r"([A-Za-z0-9_.-]+)\s*(?:\[\s*(?:[A-Za-z0-9_.-]+(?:\s*,\s*[A-Za-z0-9_.-]+)*\s*)?\])?"
    r"\s*===?\s*([^=;\s]+)(?:\s*;.*)?",
    re.DOTALL,
)
PIP_NAME_RE = re.compile(
    r"(?:^|[/\\]|\$[\(\{][A-Za-z0-9_]*)pip(?:3|[0-9.]*)?(?:\.exe|[\)\}])?$",
    re.IGNORECASE,
)
PYTHON_NAME_RE = re.compile(r"(?:^|[/\\])(?:python(?:3|[0-9.]*)?|py)(?:\.exe)?$", re.IGNORECASE)
LOCK_HEADER = "# VMAFx hash lock; regenerate with: make python-locks-write"
OPTIONS_WITH_VALUES = {
    "-b",
    "--build",
    "-c",
    "--cache-dir",
    "--cert",
    "--client-cert",
    "--config-settings",
    "--constraint",
    "-e",
    "--editable",
    "--extra-index-url",
    "-f",
    "--find-links",
    "-i",
    "--index-url",
    "--prefix",
    "--proxy",
    "-r",
    "--requirement",
    "--retries",
    "--root",
    "--src",
    "-t",
    "--target",
    "--timeout",
    "--trusted-host",
}
SHORT_OPTIONS_WITH_VALUES = {"b", "c", "e", "f", "i", "r", "t", "d", "C"}
SUPPORTED_ABSOLUTE_PREFIXES = ("/build/", "/vmaf/", "/tmp/")  # noqa: S108
REPO_LOCAL_WORKFLOW_PREFIXES = (
    "ai/",
    "compat/",
    "requirements/",
    "scripts/",
    "tools/",
    "mcp-server/",
    "core/",
    "python/",
    "dev/",
    "docker/",
    "model/",
    "testdata/",
    "LICENSES/",
)
WORKFLOW_REQ_FLAGS = {"-r", "--requirement", "-c", "--constraint"}
WORKFLOW_REQ_PREFIXES = ("-r=", "--requirement=", "-c=", "--constraint=")
WORKFLOW_EDIT_FLAGS = {"-e", "--editable"}
WORKFLOW_EDIT_PREFIXES = ("-e=", "--editable=")
PIP_TOOL_NAMES = {"uv", "uvx", "pip-sync", "pip-compile", "pipx", "poetry", "pdm", "hatch"}
SHELL_CONTROL_OPERATORS = {"&", "&&", ";", "|", "||"}
SHELL_RUNNERS = {
    "sh",
    "bash",
    "zsh",
    "/bin/sh",
    "/bin/bash",
    "/bin/zsh",
    "/usr/bin/sh",
    "/usr/bin/bash",
    "/usr/bin/zsh",
}
WORKFLOW_JOB_INDENT = 2
WORKFLOW_STEPS_INDENT = 4
SIMPLE_YAML_MAPPING_RE = re.compile(
    r'^(?:([a-zA-Z0-9_-]+)|"([a-zA-Z0-9_-]+)"|\'([a-zA-Z0-9_-]+)\')\s*:\s*(.*)$'
)


class ContractError(RuntimeError):
    """A lock or install surface violates the repository contract."""


class BoundedReadError(ContractError):
    """A file cannot be read within the scan's size contract."""


MAX_READ_SIZE_BYTES = 4 * 1024 * 1024  # 4 MiB
MAX_AGGREGATE_CONSUMER_BYTES = 32 * 1024 * 1024  # 32 MiB


def _format_repo_path(path: PurePath) -> str:
    """Format a repository-relative path with POSIX separators on every platform."""
    return path.as_posix()


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ContractError(f"{_format_repo_path(MANIFEST_PATH)}: duplicate JSON key {key!r}")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise ContractError(f"{_format_repo_path(MANIFEST_PATH)}: invalid JSON constant {value}")


INSECURE_COMPILE_FLAGS = {
    "-i",
    "--index-url",
    "--extra-index-url",
    "-f",
    "--find-links",
    "--trusted-host",
    "--no-index",
    "--default-index",
    "--pre",
}
INSECURE_COMPILE_PREFIXES = (
    "-i=",
    "--index-url=",
    "--extra-index-url=",
    "-f=",
    "--find-links=",
    "--trusted-host=",
    "--default-index=",
)


def _is_repository_relative_path(path: str) -> bool:
    """Return whether ``path`` stays repo-relative on POSIX and Windows."""

    if not path or path != path.strip():
        return False
    if "://" in path or path.startswith(("git+", "hg+", "svn+", "bzr+")):
        return False
    normalized = path.replace("\\", "/")
    posix_path = PurePosixPath(normalized)
    windows_path = PureWindowsPath(path)
    return not (
        posix_path.is_absolute()
        or windows_path.is_absolute()
        or bool(windows_path.drive)
        or ".." in posix_path.parts
    )


def _validate_manifest_output(output: Any) -> list[str]:
    if not isinstance(output, str) or not output:
        return ["manifest lock entry output must be a non-empty string"]
    if "://" in output or not _is_repository_relative_path(output):
        return [
            f"manifest lock output {output!r} cannot be remote, absolute, or traverse outside the repository"
        ]
    return []


def _validate_manifest_inputs(output: str, inputs: Any) -> list[str]:
    if not isinstance(inputs, list) or not inputs or not all(isinstance(p, str) for p in inputs):
        return [f"{output}: manifest inputs must be a non-empty array of paths"]
    problems = []
    if len(inputs) != len(set(inputs)):
        problems.append(f"{output}: manifest inputs contains duplicate paths: {inputs}")
    for inp in inputs:
        if (
            "://" in inp
            or inp.startswith(("git+", "hg+", "svn+", "bzr+"))
            or not _is_repository_relative_path(inp)
        ):
            problems.append(
                f"{output}: manifest input {inp!r} cannot be remote, absolute, or traverse outside the repository"
            )
    return problems


def _validate_manifest_compile_args(output: str, compile_args: Any) -> list[str]:
    if not isinstance(compile_args, list) or not all(isinstance(a, str) for a in compile_args):
        return [f"{output}: manifest compile_args must be an array of strings"]
    problems = []
    for arg in compile_args:
        lowered = arg.lower()
        if arg in {"-o", "--output-file"} or arg.startswith(("-o=", "--output-file=")):
            problems.append(
                f"{output}: manifest compile_args cannot specify -o or --output-file override"
            )
        if lowered in INSECURE_COMPILE_FLAGS or lowered.startswith(INSECURE_COMPILE_PREFIXES):
            problems.append(
                f"{output}: manifest compile_args contains insecure index/find-links/host argument {arg!r}"
            )
        if "://" in arg or arg.startswith(("git+", "hg+", "svn+", "bzr+")):
            problems.append(
                f"{output}: manifest compile_args cannot reference remote URLs: {arg!r}"
            )
        if ".." in Path(arg).parts or (Path(arg).is_absolute() and not arg.startswith("-")):
            problems.append(
                f"{output}: manifest compile_args cannot traverse outside the repository or use absolute paths: {arg!r}"
            )
    return problems


def _normalize_install_target(target: str) -> str:
    """Normalize separators before comparing manifest-owned install paths."""

    return target.replace("\\", "/")


def _check_alias_security(output: str, alias: str, norm: str, context: Any) -> list[str]:
    problems: list[str] = []
    if re.match(r"^[A-Za-z]:", alias):
        problems.append(
            f"{output}: manifest install alias {alias!r} must not be a Windows drive path"
        )
    if norm.startswith("/"):
        if not any(norm.startswith(prefix) for prefix in SUPPORTED_ABSOLUTE_PREFIXES):
            problems.append(
                f"{output}: manifest install alias {alias!r} is an unsupported absolute path"
            )
        if ".." in norm.split("/"):
            problems.append(
                f"{output}: manifest install alias {alias!r} cannot contain path traversal"
            )
    else:
        clean = norm.replace("${PSScriptRoot}", "scripts/setup").replace("$REPO_ROOT", "")
        if clean.startswith("/"):
            clean = clean[1:]
        base_dir = (
            context
            if (isinstance(context, str) and context not in {"container-build", "container"})
            else ""
        )
        candidate = f"{base_dir}/{clean}" if base_dir else clean
        resolved = os.path.normpath(candidate)
        if resolved.startswith("..") or resolved == "..":
            problems.append(
                f"{output}: manifest install alias {alias!r} traverses outside the repository"
            )
    return problems


def _extract_bound_consumers(alias_spec: dict[str, Any]) -> list[str]:
    c_val = alias_spec.get("consumer")
    c_list = alias_spec.get("consumers")
    bound: list[str] = []
    if isinstance(c_val, str):
        bound.append(c_val)
    elif isinstance(c_val, list):
        bound.extend(c for c in c_val if isinstance(c, str))
    if isinstance(c_list, list):
        bound.extend(c for c in c_list if isinstance(c, str))
    elif isinstance(c_list, str):
        bound.append(c_list)
    return bound


def _validate_alias_consumer_paths(output: str, alias: str, item: dict[str, Any]) -> list[str]:
    return [
        f"{output}: manifest install alias {alias!r} consumer path "
        f"{consumer_path!r} must be repository-relative without traversal"
        for consumer_path in _extract_bound_consumers(item)
        if not _is_repository_relative_path(consumer_path)
    ]


def _validate_alias_consumer_shape(output: str, alias: str, item: dict[str, Any]) -> list[str]:
    """Check that ``consumer`` / ``consumers`` of an alias are present and well-formed."""
    problems = []
    consumer = item.get("consumer")
    consumers = item.get("consumers")
    if consumer is None and consumers is None:
        problems.append(f"{output}: manifest install alias {alias!r} must specify a consumer")
    elif consumer is not None and not (
        (isinstance(consumer, str) and consumer)
        or (
            isinstance(consumer, list)
            and consumer
            and all(isinstance(c, str) and c for c in consumer)
        )
    ):
        problems.append(
            f"{output}: manifest install alias {alias!r} consumer must be a non-empty string or array"
        )
    elif consumers is not None and not (
        (
            isinstance(consumers, list)
            and consumers
            and all(isinstance(c, str) and c for c in consumers)
        )
        or (isinstance(consumers, str) and consumers)
    ):
        problems.append(
            f"{output}: manifest install alias {alias!r} consumers must be a non-empty array"
        )
    return problems


def _validate_alias_text(output: str, alias: str) -> list[str]:
    """Check the spelling of an alias: trimmed, ``.txt``, a path, a local one."""
    problems = []
    if alias != alias.strip():
        problems.append(
            f"{output}: manifest install alias {alias!r} must not contain surrounding whitespace"
        )
    if not alias.endswith(".txt"):
        problems.append(f"{output}: manifest install alias {alias!r} must end with .txt")
    if "/" not in alias and "\\" not in alias:
        problems.append(f"{output}: manifest install alias {alias!r} must not be a bare filename")
    if "://" in alias or alias.startswith(("git+", "hg+", "svn+", "bzr+")):
        problems.append(f"{output}: manifest install alias {alias!r} must be a local path")
    return problems


def _validate_alias_item(
    output: str,
    item: Any,
    normalized_output: str,
    seen_aliases: set[str],
) -> list[str]:
    if not isinstance(item, dict):
        return [
            f"{output}: manifest install_aliases must contain objects with alias, consumer, and context"
        ]
    alias = item.get("alias")
    if not isinstance(alias, str) or not alias:
        return [f"{output}: manifest install alias must have a non-empty 'alias' string"]
    problems = _validate_alias_consumer_shape(output, alias, item)

    problems.extend(_validate_alias_consumer_paths(output, alias, item))

    context = item.get("context") or item.get("provenance")
    if not isinstance(context, str) or not context:
        problems.append(
            f"{output}: manifest install alias {alias!r} must specify a context or provenance"
        )

    problems.extend(_validate_alias_text(output, alias))

    norm = _normalize_install_target(alias)
    if norm in seen_aliases:
        problems.append(f"{output}: manifest install_aliases contains duplicate alias: {alias!r}")
    seen_aliases.add(norm)

    if norm == normalized_output:
        problems.append(f"{output}: manifest install alias {alias!r} duplicates output")

    problems.extend(_check_alias_security(output, alias, norm, context))
    return problems


def _validate_manifest_install_aliases(output: str, aliases: Any) -> list[str]:
    if aliases is None:
        return []
    if not isinstance(aliases, list):
        return [f"{output}: manifest install_aliases must be an array of objects"]
    problems = []
    normalized_output = _normalize_install_target(output)
    seen_aliases: set[str] = set()

    for item in aliases:
        problems.extend(_validate_alias_item(output, item, normalized_output, seen_aliases))
    return problems


def validate_manifest_entry(entry: dict[str, Any]) -> list[str]:
    output = entry.get("output")
    output_problems = _validate_manifest_output(output)
    if output_problems or not isinstance(output, str):
        return output_problems
    return [
        *_validate_manifest_inputs(output, entry.get("inputs")),
        *_validate_manifest_compile_args(output, entry.get("compile_args")),
        *_validate_manifest_install_aliases(output, entry.get("install_aliases")),
    ]


def parse_manifest(text: str, *, parse_float: Callable[[str], object] = float) -> dict[str, Any]:
    """Parse and validate a lock manifest from the worktree or a Git object."""
    manifest_path = _format_repo_path(MANIFEST_PATH)
    try:
        data = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_json_constant,
            parse_float=parse_float,
        )
    except (ValueError, RecursionError, ArithmeticError) as error:
        raise ContractError(f"{manifest_path}: {error}") from error
    if not isinstance(data, dict) or not isinstance(data.get("locks"), list):
        raise ContractError(f"{manifest_path}: expected an object with a locks array")
    version = data.get("uv_version")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){2}", version):
        raise ContractError(f"{manifest_path}: uv_version must be an exact release")
    install_targets: set[str] = set()
    for raw_entry in data["locks"]:
        if not isinstance(raw_entry, dict):
            raise ContractError(f"{manifest_path}: lock entry is not an object")
        entry_problems = validate_manifest_entry(raw_entry)
        if entry_problems:
            raise ContractError(f"{manifest_path}: {'; '.join(entry_problems)}")
        aliases = [item["alias"] for item in (raw_entry.get("install_aliases") or [])]
        for target in [raw_entry["output"], *aliases]:
            normalized = _normalize_install_target(target)
            if normalized in install_targets:
                raise ContractError(f"{manifest_path}: install target {target!r} is repeated")
            install_targets.add(normalized)
    return data


def read_bounded(path: Path, relative: str, *, max_bytes: int | None = None) -> bytes:
    """Read at most the cap from a regular file; refuse anything larger."""
    limit = MAX_READ_SIZE_BYTES if max_bytes is None else max_bytes
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            raise BoundedReadError(f"{relative}: not a regular file")
        with path.open("rb") as handle:
            # One open, and at most one byte past the cap: a file that grows
            # between a stat and a read, or a path swapped for another file,
            # is still never loaded past the cap (issue 3681).
            data = handle.read(limit + 1)
    except OSError as error:
        raise BoundedReadError(f"{relative}: {error}") from error
    if len(data) > limit:
        raise BoundedReadError(f"{relative}: exceeds maximum read limit of {limit} bytes")
    return data


def read_bounded_text(path: Path, relative: str, *, max_bytes: int | None = None) -> str:
    """Return UTF-8 text through the same size-checked reader."""
    try:
        return read_bounded(path, relative, max_bytes=max_bytes).decode("utf-8")
    except UnicodeDecodeError as error:
        raise BoundedReadError(f"{relative}: {error}") from error


def load_manifest(root: Path) -> dict[str, Any]:
    return parse_manifest(read_bounded_text(root / MANIFEST_PATH, _format_repo_path(MANIFEST_PATH)))


def manifest_outputs(root: Path) -> list[str]:
    """Return every lock output path the manifest names, in manifest order."""
    return [entry["output"] for entry in load_manifest(root)["locks"]]


def manifest_inputs(root: Path) -> list[str]:
    """Return every input path the manifest names, once each, in first-seen order."""
    return _manifest_input_paths(load_manifest(root))


def _manifest_input_paths(manifest: dict[str, Any]) -> list[str]:
    seen: dict[str, None] = {}
    for entry in manifest["locks"]:
        for path in entry["inputs"]:
            seen.setdefault(path, None)
    return list(seen)


def _canonical_name(name: str) -> str:
    """Normalize a distribution name as PEP 503 does."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _requirements_file_lines(text: str, source: str) -> Iterator[tuple[int, str]]:
    """Join physical lines before stripping pip comments, preserving the first line number."""
    lines = text.splitlines()
    if len(lines) > MAX_REQUIREMENTS_LINES:
        raise ContractError(f"{source}: exceeds {MAX_REQUIREMENTS_LINES} physical lines")
    pending: list[str] = []
    start = 1
    for number, line in enumerate(lines, 1):
        if not line.lstrip().startswith("#"):
            if line.endswith("\\"):
                pending.append(line.strip("\\"))
                continue
            pending.append(line)
        if content := REQUIREMENT_COMMENT_RE.sub("", "".join(pending)).strip():
            yield start, content
        pending.clear()
        start = number + 1
    if pending and (content := REQUIREMENT_COMMENT_RE.sub("", "".join(pending)).strip()):
        yield start, content


def _toml_requirement_arrays(data: dict[str, Any]) -> Iterator[tuple[str, object]]:
    project = data.get("project")
    if isinstance(project, dict):
        yield "project.dependencies", project.get("dependencies")
        optional = project.get("optional-dependencies")
        if isinstance(optional, dict):
            for key, entries in optional.items():
                yield f"project.optional-dependencies.{key}", entries
    groups = data.get("dependency-groups")
    if isinstance(groups, dict):
        for key, entries in groups.items():
            yield f"dependency-groups.{key}", entries
    build = data.get("build-system")
    if isinstance(build, dict):
        yield "build-system.requires", build.get("requires")


def _input_requirements(relative: str, text: str) -> Iterator[tuple[int | str, str]]:
    if Path(relative).suffix.lower() != ".toml":
        yield from _requirements_file_lines(text, relative)
        return
    try:
        data = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, RecursionError) as error:
        raise ContractError(f"{relative}: invalid TOML: {error}") from error
    for key, entries in _toml_requirement_arrays(data):
        if isinstance(entries, list):
            for requirement in entries:
                if isinstance(requirement, str):
                    yield key, requirement


def find_uv_input_pins(root: Path, inputs: Iterable[str]) -> list[tuple[str, int | str, str]]:
    """Return each exact uv pin with its relative path and line number or TOML key."""
    pins: list[tuple[str, int | str, str]] = []
    for relative in inputs:
        text = read_bounded_text(root / relative, relative)
        for location, requirement in _input_requirements(relative, text):
            match = EXACT_INPUT_PIN_RE.fullmatch(requirement.strip())
            if match and _canonical_name(match[1]) == "uv":
                pins.append((relative, location, match[2]))
    return pins


def check_uv_input_pins(root: Path, manifest: dict[str, Any]) -> list[str]:
    """Report each exact uv input pin that differs from the manifest generator."""
    expected = manifest["uv_version"]
    return [
        f"{relative}:{location}: uv=={pinned} differs from uv_version {expected}. "
        "Set uv_version in the same change as the uv bump and regenerate the locks "
        "with that uv (make python-locks-write)."
        for relative, location, pinned in find_uv_input_pins(root, _manifest_input_paths(manifest))
        if pinned != expected
    ]


_TABLE_HEADER = re.compile(r"^\[\[?\s*([^\[\]]+?)\s*\]\]?\s*(?:#.*)?$")
_VERSION_KEY = re.compile(r"^version\s*=")


def fingerprint_content(relative: str, content: bytes) -> bytes:
    """Return a lock input's bytes as the fingerprint sees them (ADR-1344).

    release-please rewrites ``[project].version`` in every released
    ``pyproject.toml``. The project's own version never affects dependency
    resolution, so that single line is left out; every other byte counts.
    """
    if not relative.endswith("pyproject.toml"):
        return content
    kept: list[str] = []
    table = ""
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as error:
        raise BoundedReadError(f"{relative}: {error}") from error
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        header = _TABLE_HEADER.match(stripped)
        if header:
            table = header.group(1)
        elif table == "project" and _VERSION_KEY.match(stripped):
            continue
        kept.append(line)
    return "".join(kept).encode("utf-8")


def entry_digest(root: Path, entry: dict[str, Any]) -> str:
    problems = validate_manifest_entry(entry)
    if problems:
        raise ContractError(f"invalid manifest entry: {'; '.join(problems)}")
    digest = hashlib.sha256()
    compile_args = entry["compile_args"]
    inputs = entry["inputs"]
    digest.update(json.dumps(compile_args, separators=(",", ":")).encode())
    digest.update(b"\0")
    for relative in inputs:
        path = root / relative
        content = fingerprint_content(relative, read_bounded(path, relative))
        digest.update(relative.encode())
        digest.update(b"\0")
        digest.update(content)
        digest.update(b"\0")
    return digest.hexdigest()


def logical_lines(text: str) -> Iterable[tuple[int, str]]:
    """Yield backslash/backtick-continued commands with their first line."""

    pending: list[str] = []
    start = 0
    for number, raw in enumerate(text.splitlines(), 1):
        stripped = raw.strip()
        if not pending:
            start = number
        continuation = stripped.endswith(("\\", "`"))
        pending.append(stripped[:-1].rstrip() if continuation else stripped)
        if continuation:
            continue
        yield start, " ".join(piece for piece in pending if piece)
        pending = []
    if pending:
        yield start, " ".join(piece for piece in pending if piece)


def _shell_tokens(command: str) -> list[str]:
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        lexer.commenters = "#"
        return list(lexer)
    except ValueError:
        return command.split()


def _normalize_pip_tokens(tokens: list[str]) -> list[str]:
    """Normalize short option clusters and joined arguments in pip commands."""
    normalized: list[str] = []
    for token in tokens:
        if token.startswith("-") and not token.startswith("--") and len(token) > 1:
            s = token[1:]
            idx = 0
            while idx < len(s):
                ch = s[idx]
                if ch in SHORT_OPTIONS_WITH_VALUES:
                    val = s[idx + 1 :]
                    normalized.append(f"-{ch}")
                    if val:
                        if val.startswith("="):
                            val = val[1:]
                        if val:
                            normalized.append(val)
                    break
                normalized.append(f"-{ch}")
                idx += 1
        else:
            normalized.append(token)
    return normalized


def _pip_options_start(tokens: list[str], index: int) -> int | None:
    """Find the start of pip options for a direct or ``python -m`` invocation."""
    token = tokens[index]
    if PIP_NAME_RE.search(token):
        if (
            index > 1
            and tokens[index - 1].lower() == "-m"
            and PYTHON_NAME_RE.search(tokens[index - 2])
        ):
            return None  # The Python executable already represents this invocation.
        return index + 1
    if (
        PYTHON_NAME_RE.search(token)
        and index + 2 < len(tokens)
        and tokens[index + 1].lower() == "-m"
        and PIP_NAME_RE.search(tokens[index + 2])
    ):
        return index + 3
    return None


def _pip_install_tokens(command: str) -> Iterable[list[str]]:
    """Yield normalized ``pip install`` token slices from executable shell text."""
    tokens = _shell_tokens(command)
    for index in range(len(tokens)):
        start = _pip_options_start(tokens, index)
        if start is None:
            continue
        for subcommand in range(start, len(tokens)):
            if tokens[subcommand] in SHELL_CONTROL_OPERATORS:
                break
            if tokens[subcommand].lower() != "install":
                continue
            end = subcommand + 1
            while end < len(tokens) and tokens[end] not in SHELL_CONTROL_OPERATORS:
                end += 1
            raw_tail = [*tokens[start:subcommand], *tokens[subcommand + 1 : end]]
            yield ["pip", "install", *_normalize_pip_tokens(raw_tail)]
            break


def _is_container_recipe(relative: Path | str) -> bool:
    rel = Path(relative)
    name = rel.name.lower()
    suffix = rel.suffix.lower()
    if suffix in {".md", ".rst", ".txt", ".json", ".yaml", ".yml", ".toml", ".html", ".xml"}:
        return False
    if name in {"dockerfile", "containerfile"}:
        return True
    if name.startswith(("dockerfile.", "containerfile.")):
        return True
    if suffix in {".dockerfile", ".containerfile"}:
        return True
    return False


def _resolve_search_root(root: Path | None = None) -> Path:
    if root is not None:
        return root
    default_root = Path(__file__).resolve().parents[2]
    if (default_root / MANIFEST_PATH).exists():
        return default_root
    if (Path.cwd() / MANIFEST_PATH).exists():
        return Path.cwd()
    return default_root


def _clean_local_candidate(value: str) -> str | None:
    """Strip quotes and extras from ``value``; ``None`` when it is empty or a remote spelling."""
    if not value or not isinstance(value, str):
        return None

    clean_val = re.sub(r"\[[^\]]*\]$", "", value.strip("\"'"))
    if not clean_val:
        return None

    if "://" in clean_val or clean_val.startswith(
        ("git+", "hg+", "svn+", "bzr+", "git@", "ssh@", "http:", "https:", "ftp:")
    ):
        return None

    if re.search(r"^[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+:", clean_val):
        return None

    if clean_val.startswith(("\\\\", "//")):
        return None
    return clean_val


def _escapes_search_root(
    clean_val: str, norm_val: str, search_root: Path, consumer_path: Path | None
) -> bool:
    """True when a ``..`` path resolves outside ``search_root`` (or cannot be resolved)."""
    if ".." not in norm_val.split("/"):
        return False
    try:
        base_dir = (search_root / consumer_path).parent if consumer_path else search_root
        resolved = (base_dir / clean_val).resolve()
        search_root_resolved = search_root.resolve()
        return not str(resolved).startswith(str(search_root_resolved))
    except PATH_LOOKUP_ERRORS:
        return True


def _absolute_path_is_local(norm_val: str, search_root: Path, consumer_path: Path | None) -> bool:
    """True when an absolute container path names a file of this repository or a build dir."""
    if not (
        norm_val.startswith(SUPPORTED_ABSOLUTE_PREFIXES)
        or norm_val.startswith(("/opt/", "/wheels/"))
    ):
        return False
    for pfx in ("/build/vmaf/", "/vmaf/"):
        if norm_val.startswith(pfx):
            sub = norm_val[len(pfx) :]
            if (search_root / sub).exists():
                return True
    if consumer_path and _is_container_recipe(consumer_path):
        return True
    return norm_val.startswith(("/build/", "/tmp/"))  # noqa: S108


def _exists_beside(base: Path, clean_val: str) -> bool:
    """True when ``base / clean_val`` exists (an unusable path counts as absent)."""
    try:
        return (base / clean_val).exists()
    except PATH_LOOKUP_ERRORS:
        return False


def _is_local_source(
    value: str,
    root: Path | None = None,
    consumer_path: Path | None = None,
) -> bool:
    clean_val = _clean_local_candidate(value)
    if clean_val is None:
        return False

    search_root = _resolve_search_root(root)
    norm_val = clean_val.replace("\\", "/")

    if _escapes_search_root(clean_val, norm_val, search_root, consumer_path):
        return False

    if any(
        norm_val.lower().endswith(ext) for ext in (".whl", ".tar.gz", ".tgz", ".tar.bz2", ".zip")
    ):
        return True

    if _absolute_path_is_local(norm_val, search_root, consumer_path):
        return True

    if _exists_beside(search_root, clean_val):
        return True
    return bool(consumer_path) and _exists_beside(
        (search_root / (consumer_path or Path())).parent, clean_val
    )


def _package_arguments(tokens: list[str]) -> list[str]:
    packages: list[str] = []
    skip_value = False
    for token in tokens[2:]:
        lowered = token.lower()
        if skip_value:
            skip_value = False
            continue
        if lowered in OPTIONS_WITH_VALUES:
            skip_value = True
            continue
        if token.startswith("-"):
            continue
        packages.append(token)
    return packages


def _has_insecure_pip_flags(lowered: list[str]) -> bool:
    for token in lowered:
        if token in INSECURE_COMPILE_FLAGS:
            return True
        if token.startswith(INSECURE_COMPILE_PREFIXES):
            return True
    return False


def _has_requirement_or_constraint_flags(lowered: list[str]) -> bool:
    for token in lowered:
        if token in {"-r", "--requirement", "-c", "--constraint"}:
            return True
        if token.startswith(("-r=", "--requirement=", "-c=", "--constraint=")):
            return True
    return False


def _has_constraint_flags(lowered: list[str]) -> bool:
    for token in lowered:
        if token in {"-c", "--constraint"}:
            return True
        if token.startswith(("-c=", "--constraint=")):
            return True
    return False


def _has_editable_flags(lowered: list[str]) -> bool:
    for token in lowered:
        if token in {"-e", "--editable"}:
            return True
        if token.startswith(("-e=", "--editable=")):
            return True
    return False


def get_manifest_lock_targets(root: Path | None = None) -> set[str]:
    search_root = root
    if search_root is None:
        default_root = Path(__file__).resolve().parents[2]
        if (default_root / MANIFEST_PATH).exists():
            search_root = default_root
        elif (Path.cwd() / MANIFEST_PATH).exists():
            search_root = Path.cwd()
        else:
            search_root = default_root
    try:
        manifest = load_manifest(search_root)
    except ContractError:
        return set()
    targets: set[str] = set()
    for entry in manifest["locks"]:
        targets.add(entry["output"])
        for alias_item in entry.get("install_aliases", []):
            if isinstance(alias_item, dict):
                a_str = alias_item.get("alias")
                if isinstance(a_str, str):
                    targets.add(a_str)
            elif isinstance(alias_item, str):
                targets.add(alias_item)
    return targets


def _matches_consumer(bound_consumers: list[str], consumer_str: str) -> bool:
    normalized_consumer = _normalize_install_target(consumer_str)
    return any(
        _normalize_install_target(bound_consumer) == normalized_consumer
        for bound_consumer in bound_consumers
    )


def get_manifest_lock_targets_for_consumer(
    consumer: Path | str,
    manifest: dict[str, Any] | None = None,
    root: Path | None = None,
) -> set[str]:
    """Return all valid lock file targets (outputs and bound aliases) for a consumer."""
    if manifest is None:
        try:
            manifest = load_manifest(_resolve_search_root(root))
        except ContractError:
            return set()
    targets: set[str] = set()
    consumer_str = _normalize_install_target(str(consumer))
    for entry in manifest["locks"]:
        targets.add(entry["output"])
        for alias_spec in entry.get("install_aliases", []):
            if isinstance(alias_spec, dict):
                alias_name = alias_spec.get("alias")
                if isinstance(alias_name, str) and _matches_consumer(
                    _extract_bound_consumers(alias_spec), consumer_str
                ):
                    targets.add(alias_name)
            elif isinstance(alias_spec, str):
                targets.add(alias_spec)
    return targets


def _is_valid_lock_target(target: str, valid_lock_outputs: set[str] | None = None) -> bool:
    if "://" in target or target.startswith(("git+", "hg+", "svn+", "bzr+")):
        return False
    t = target.strip("\"'")
    targets = valid_lock_outputs if valid_lock_outputs is not None else get_manifest_lock_targets()
    return _normalize_install_target(t) in {_normalize_install_target(item) for item in targets}


def _requirement_targets(tokens: list[str]) -> list[str]:
    """Return the -r and --requirement file arguments of one pip command, in order."""
    targets: list[str] = []
    for index, token in enumerate(tokens):
        t_low = token.lower()
        if t_low in {"-r", "--requirement"} and index + 1 < len(tokens):
            targets.append(tokens[index + 1])
        elif t_low.startswith(("-r=", "--requirement=")):
            targets.append(token.split("=", 1)[1])
    return targets


def _is_secure_hash_install(
    tokens: list[str], lowered: list[str], valid_lock_outputs: set[str] | None = None
) -> bool:
    if "--require-hashes" not in lowered:
        return False
    if _package_arguments(tokens):
        return False
    if (
        _has_editable_flags(lowered)
        or _has_insecure_pip_flags(lowered)
        or _has_constraint_flags(lowered)
    ):
        return False
    req_targets = _requirement_targets(tokens)
    if not req_targets:
        return False
    return all(_is_valid_lock_target(t, valid_lock_outputs) for t in req_targets)


def _extract_editable_targets(tokens: list[str]) -> list[str]:
    targets: list[str] = []
    skip_next = False
    for idx, token in enumerate(tokens[2:], 2):
        if skip_next:
            skip_next = False
            continue
        lowered = token.lower()
        if lowered in {"-e", "--editable"}:
            if idx + 1 < len(tokens) and not tokens[idx + 1].startswith("-"):
                targets.append(tokens[idx + 1])
                skip_next = True
            else:
                targets.append("")
        elif lowered.startswith(("-e=", "--editable=")):
            targets.append(token.split("=", 1)[1])
    return targets


def _extract_editable_target(tokens: list[str], lowered: list[str] | None = None) -> str | None:
    targets = _extract_editable_targets(tokens)
    return targets[0] if targets else None


def _is_secure_install(  # noqa: PLR0911
    tokens: list[str],
    valid_lock_outputs: set[str] | None = None,
    root: Path | None = None,
    consumer_path: Path | None = None,
) -> bool:
    lowered = [token.lower() for token in tokens]
    if _is_secure_hash_install(tokens, lowered, valid_lock_outputs):
        return True

    if _has_insecure_pip_flags(lowered) or _has_requirement_or_constraint_flags(lowered):
        return False

    no_deps = "--no-deps" in lowered
    no_build_isolation = "--no-build-isolation" in lowered

    editable_targets = _extract_editable_targets(tokens)
    if editable_targets:
        if (
            not no_deps
            or not no_build_isolation
            or _package_arguments(tokens)
            or any(t == "" for t in editable_targets)
        ):
            return False
        return all(
            _is_local_source(t, root=root, consumer_path=consumer_path) for t in editable_targets
        )

    if _has_editable_flags(lowered):
        return False

    package_tokens = _package_arguments(tokens)
    if not package_tokens or not no_deps:
        return False

    return all(
        t.lower().endswith(".whl") and _is_local_source(t, root=root, consumer_path=consumer_path)
        for t in package_tokens
    )


def _extract_constant_strings(args: list[ast.expr]) -> list[str] | None:
    values: list[str] = []
    for arg in args:
        if not isinstance(arg, ast.Constant) or not isinstance(arg.value, str):
            return None
        values.append(arg.value)
    return values


def _parse_shell_runner_call(node: ast.Call) -> tuple[bool, list[str] | None]:
    c_index: int | None = None
    for idx, arg in enumerate(node.args[1:], 1):
        if isinstance(arg, ast.Constant) and arg.value == "-c":
            c_index = idx
            break
    if c_index is None:
        return False, None
    if c_index + 1 >= len(node.args):
        return True, None
    cmd_node = node.args[c_index + 1]
    if isinstance(cmd_node, ast.Constant) and isinstance(cmd_node.value, str):
        pip_tokens = list(_pip_install_tokens(cmd_node.value))
        if pip_tokens:
            return True, pip_tokens[0]
        return "pip" in cmd_node.value, None
    return True, None


def _parse_direct_pip_run_call(node: ast.Call, first: str) -> tuple[bool, list[str] | None]:
    cmd_args: list[ast.expr] | None = None
    if PIP_NAME_RE.search(first):
        cmd_args = node.args[1:]
    elif (
        PYTHON_NAME_RE.search(first)
        and len(node.args) >= 3  # noqa: PLR2004
        and isinstance(node.args[1], ast.Constant)
        and node.args[1].value == "-m"
        and isinstance(node.args[2], ast.Constant)
        and isinstance(node.args[2].value, str)
        and PIP_NAME_RE.search(node.args[2].value)
    ):
        cmd_args = node.args[3:]
    if cmd_args is None:
        return False, None
    if node.keywords:
        return True, None
    if (
        cmd_args
        and isinstance(cmd_args[0], ast.Constant)
        and isinstance(cmd_args[0].value, str)
        and cmd_args[0].value.lower() == "install"
    ):
        tail = _extract_constant_strings(cmd_args[1:])
        return True, None if tail is None else ["pip", "install", *_normalize_pip_tokens(tail)]
    return True, None


def _parse_nox_run_call(node: ast.Call) -> tuple[bool, list[str] | None]:
    if not node.args:
        return False, None
    first_arg = node.args[0]
    if not isinstance(first_arg, ast.Constant) or not isinstance(first_arg.value, str):
        return False, None
    first = first_arg.value
    first_lower = first.lower()
    first_base = first_lower.split("/")[-1].split("\\")[-1]

    if first_lower in SHELL_RUNNERS or first_base in {"sh", "bash", "zsh"}:
        return _parse_shell_runner_call(node)
    return _parse_direct_pip_run_call(node, first)


def _nox_assignment_parts(
    sub: ast.Assign | ast.AnnAssign,
) -> tuple[list[ast.expr], ast.expr | None]:
    if isinstance(sub, ast.Assign):
        return sub.targets, sub.value
    return [sub.target], sub.value


def _nox_method_reference(value: ast.expr, session_aliases: set[str]) -> str | None:
    if (
        isinstance(value, ast.Attribute)
        and isinstance(value.value, ast.Name)
        and value.value.id in session_aliases
        and value.attr in {"install", "run", "run_always"}
    ):
        return value.attr
    if not (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Name)
        and value.func.id == "getattr"
        and len(value.args) >= 2  # noqa: PLR2004
    ):
        return None
    receiver, attr_node = value.args[:2]
    if not (
        isinstance(receiver, ast.Name)
        and receiver.id in session_aliases
        and isinstance(attr_node, ast.Constant)
        and isinstance(attr_node.value, str)
        and attr_node.value in {"install", "run", "run_always"}
    ):
        return None
    return attr_node.value


def _scan_nox_assign(
    sub: ast.Assign | ast.AnnAssign,
    session_aliases: set[str],
    method_aliases: dict[str, str],
) -> Iterable[tuple[int, list[str] | None]]:
    targets, value = _nox_assignment_parts(sub)
    if value is None:
        return
    if isinstance(value, ast.Name) and value.id in session_aliases:
        for target in targets:
            if isinstance(target, ast.Name):
                session_aliases.add(target.id)
                yield sub.lineno, None
        return
    method = _nox_method_reference(value, session_aliases)
    if method is not None:
        for target in targets:
            if isinstance(target, ast.Name):
                method_aliases[target.id] = method
                yield sub.lineno, None


def _scan_nox_getattr_call(
    sub: ast.Call, session_aliases: set[str]
) -> Iterable[tuple[int, list[str] | None]]:
    if not (
        isinstance(sub.func, ast.Call)
        and isinstance(sub.func.func, ast.Name)
        and sub.func.func.id == "getattr"
        and len(sub.func.args) >= 2  # noqa: PLR2004
    ):
        return
    rec = sub.func.args[0]
    attr_node = sub.func.args[1]
    if (
        isinstance(rec, ast.Name)
        and rec.id in session_aliases
        and isinstance(attr_node, ast.Constant)
        and isinstance(attr_node.value, str)
    ):
        if attr_node.value == "install":
            if sub.keywords:
                yield sub.lineno, None
            else:
                args = _extract_constant_strings(sub.args)
                yield (
                    sub.lineno,
                    None if args is None else ["pip", "install", *_normalize_pip_tokens(args)],
                )
        elif attr_node.value in {"run", "run_always"}:
            is_pip, tokens = _parse_nox_run_call(sub)
            if is_pip:
                yield sub.lineno, tokens


def _scan_nox_call(
    sub: ast.Call, session_aliases: set[str], method_aliases: dict[str, str]
) -> Iterable[tuple[int, list[str] | None]]:
    if isinstance(sub.func, ast.Name) and sub.func.id in method_aliases:
        attr = method_aliases[sub.func.id]
        if attr == "install":
            args = _extract_constant_strings(sub.args)
            yield (
                sub.lineno,
                (
                    None
                    if (sub.keywords or args is None)
                    else ["pip", "install", *_normalize_pip_tokens(args)]
                ),
            )
        else:
            yield sub.lineno, None
        return

    yield from _scan_nox_getattr_call(sub, session_aliases)

    if not isinstance(sub.func, ast.Attribute):
        return
    rec = sub.func.value
    if not (isinstance(rec, ast.Name) and rec.id in session_aliases):
        return

    attr = sub.func.attr
    if attr == "install":
        args = _extract_constant_strings(sub.args)
        yield (
            sub.lineno,
            (
                None
                if (sub.keywords or args is None)
                else ["pip", "install", *_normalize_pip_tokens(args)]
            ),
        )
    elif attr in {"run", "run_always"}:
        is_pip, tokens = _parse_nox_run_call(sub)
        if is_pip:
            yield sub.lineno, tokens


def _nox_install_tokens(text: str) -> Iterable[tuple[int, list[str] | None]]:
    try:
        tree = ast.parse(text)
    except SyntaxError as error:
        yield error.lineno or 1, None
        return

    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        session_param: str | None = None
        if node.args.args:
            session_param = node.args.args[0].arg
        elif node.args.posonlyargs:
            session_param = node.args.posonlyargs[0].arg

        if not session_param:
            continue

        session_aliases: set[str] = {session_param}
        method_aliases: dict[str, str] = {}

        for sub in ast.walk(node):
            if isinstance(sub, (ast.Assign, ast.AnnAssign)):
                yield from _scan_nox_assign(sub, session_aliases, method_aliases)
            elif isinstance(sub, ast.Call):
                yield from _scan_nox_call(sub, session_aliases, method_aliases)


def _bootstrap_install_line(path: Path, text: str) -> int | None:
    """Bind the temporary lock only to the install immediately after its producer."""
    if path != Path(".github/workflows/python-lock-refresh.yml"):
        return None
    match = re.search(
        r"^ +run: \|(?: +#[^\r\n]*)?\n(?P<indent> +)set -euo pipefail\n"
        r'(?P=indent)bootstrap="\$RUNNER_TEMP/uv-bootstrap\.txt"\n'
        r"(?P=indent)python3 scripts/ci/check_python_dependency_locks\.py "
        r'bootstrap-uv --output "\$bootstrap"\n'
        r'(?P=indent)if \[ -s "\$bootstrap" \]; then\n'
        r"(?P<install>(?P=indent) +python -m pip install --no-build-isolation "
        r'--require-hashes -r "\$bootstrap")\n(?P=indent)fi$',
        text,
        re.MULTILINE,
    )
    return text.count("\n", 0, match.start("install")) + 1 if match else None


def _check_install_surface_size(path: Path, text: str) -> None:
    if (
        len(text) > MAX_INSTALL_SURFACE_BYTES
        or len(text.encode("utf-8")) > MAX_INSTALL_SURFACE_BYTES
    ):
        raise ContractError(
            f"{_format_repo_path(path)}: install surface exceeds {MAX_INSTALL_SURFACE_BYTES} bytes"
        )
    if len(text.splitlines()) > MAX_INSTALL_SURFACE_LINES:
        raise ContractError(
            f"{_format_repo_path(path)}: install surface exceeds {MAX_INSTALL_SURFACE_LINES} physical lines"
        )


def scan_install_commands(
    path: Path,
    text: str,
    valid_lock_outputs: set[str] | None = None,
    root: Path | None = None,
) -> list[str]:
    """Return unsafe executable pip-install commands in one supported surface."""
    _check_install_surface_size(path, text)
    search_root = _resolve_search_root(root)
    display_path = _format_repo_path(path)

    if valid_lock_outputs is None:
        valid_lock_outputs = get_manifest_lock_targets_for_consumer(path, root=search_root)

    findings: list[str] = []
    if path.name.lower() == "noxfile.py":
        for line, tokens in _nox_install_tokens(text):
            if tokens is not None and _is_secure_install(
                tokens, valid_lock_outputs, root=search_root, consumer_path=path
            ):
                findings.extend(_co_install_findings(display_path, line, tokens, search_root))
                continue
            findings.append(
                f"{display_path}:{line}: nox session.install must use literal arguments and the "
                "hash-locked or local-source install policy"
            )
        return findings
    bootstrap_line = _bootstrap_install_line(path, text)
    for line, command in logical_lines(text):
        stripped = command.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        targets = (
            valid_lock_outputs | {"$bootstrap"} if line == bootstrap_line else valid_lock_outputs
        )
        for tokens in _pip_install_tokens(command):
            findings.extend(_system_install_findings(path, line, tokens))
            if _is_secure_install(tokens, targets, root=search_root, consumer_path=path):
                findings.extend(_co_install_findings(display_path, line, tokens, search_root))
                continue
            findings.append(
                f"{display_path}:{line}: pip install must use --require-hashes with a lock file, "
                "or install a local wheel with --no-deps, "
                "or install a local editable tree with both --no-deps and --no-build-isolation"
            )
    return findings


def _system_install_findings(path: Path, line: int, tokens: list[str]) -> list[str]:
    """Require --ignore-installed on an install into the system interpreter.

    pip cannot uninstall a distribution-installed package (no RECORD file), so
    a lock that pins a newer version of one, as build.txt pins PyYAML over
    Ubuntu's python3-yaml, fails the whole install unless pip installs over it.
    A --user install never uninstalls outside the user site and is exempt.
    """
    lowered = [token.lower() for token in tokens]
    if "--break-system-packages" not in lowered:
        return []
    if "--ignore-installed" in lowered or "--user" in lowered:
        return []
    return [
        f"{_format_repo_path(path)}:{line}: pip install with --break-system-packages must also pass "
        "--ignore-installed: pip cannot uninstall a package the distribution installed"
    ]


def _lock_outputs_by_target(manifest: dict[str, Any]) -> dict[str, str]:
    """Map each lock output and install alias, normalized, to the lock output it installs."""
    outputs: dict[str, str] = {}
    for entry in manifest["locks"]:
        outputs[_normalize_install_target(entry["output"])] = entry["output"]
        for alias_spec in entry.get("install_aliases") or []:
            outputs[_normalize_install_target(alias_spec["alias"])] = entry["output"]
    return outputs


def _lock_pins(path: Path, output: str) -> dict[str, set[tuple[str, str]]]:
    """Map each package one lock pins, by canonical name, to its (version, marker) pins."""
    pins: dict[str, set[tuple[str, str]]] = {}
    for line, content in _requirements_file_lines(_read_lock(path), output):
        requirement, _ = _split_hash_options(content, output, line)
        match = EXACT_INPUT_PIN_RE.fullmatch(requirement)
        if match:
            marker = " ".join(requirement.partition(";")[2].split())
            pins.setdefault(_canonical_name(match[1]), set()).add((match[2], marker))
    return pins


def _pin_conflict(first: set[tuple[str, str]], second: set[tuple[str, str]]) -> str:
    """Describe why two locks' pins of one package cannot install together, else ''.

    Different version sets conflict. Equal sets of one version agree whatever
    their markers say. Equal sets of several versions agree only when every
    version carries the same marker in both locks: reversed markers pick
    different versions on one platform, and comparing markers by text fails
    closed.
    """
    first_versions = sorted({version for version, _ in first})
    second_versions = sorted({version for version, _ in second})
    if first_versions != second_versions:
        return f"to {', '.join(first_versions)} and {', '.join(second_versions)}"
    if len(first_versions) > 1 and first != second:
        return f"to {', '.join(first_versions)} under different environment markers"
    return ""


def _co_install_findings(
    display_path: str, line: int, tokens: list[str], search_root: Path
) -> list[str]:
    """Report a package that two locks installed by one pip command pin differently.

    pip resolves every requirement file of one command together, so two hash
    locks that pin one package to different versions make the install fail
    with ResolutionImpossible. A package pinned per environment marker counts
    as all of its pinned versions, and _pin_conflict fails closed on markers.
    """
    targets = [_normalize_install_target(t.strip("\"'")) for t in _requirement_targets(tokens)]
    if len(targets) <= 1:
        return []
    try:
        by_target = _lock_outputs_by_target(load_manifest(search_root))
        locks = list(dict.fromkeys(by_target[t] for t in targets if t in by_target))
        pins = {output: _lock_pins(search_root / output, output) for output in locks}
    except (ContractError, OSError, UnicodeError):
        # check() reports an unreadable manifest or lock through load_manifest and validate_lock.
        return []
    findings: list[str] = []
    for index, first in enumerate(locks):
        for second in locks[index + 1 :]:
            for name in sorted(pins[first].keys() & pins[second].keys()):
                conflict = _pin_conflict(pins[first][name], pins[second][name])
                if conflict:
                    findings.append(
                        f"{display_path}:{line}: pip install installs {first} and {second} "
                        f"together, but they pin {name} {conflict}; align the lock inputs"
                    )
    return findings


def _is_repo_local_target(target: str, root: Path | None = None) -> bool:
    clean = target.strip("\"'`$(){} \t\r\n")
    if not clean or clean.startswith(("-", "http:", "https:", "git@", "ssh:")):
        return False
    if clean == "." or clean.startswith(("./", "../")):
        return True
    if any(clean == p.rstrip("/") or clean.startswith(p) for p in REPO_LOCAL_WORKFLOW_PREFIXES):
        return True
    search_root = _resolve_search_root(root)
    try:
        return (search_root / clean).exists()
    except PATH_LOOKUP_ERRORS:
        return False


def _extract_flag_value(
    token: str, next_token: str | None, flags: set[str], prefixes: tuple[str, ...]
) -> str | None:
    if token in flags and next_token is not None:
        return next_token
    if token.startswith(prefixes):
        return token.split("=", 1)[1]
    for flag in flags:
        if (
            flag.startswith("-")
            and not flag.startswith("--")
            and token.startswith(flag)
            and len(token) > len(flag)
        ):
            val = token[len(flag) :]
            return val.split("=", 1)[1] if val.startswith("=") else val
    return None


def _check_precheckout_token(
    token: str, next_token: str | None, root: Path | None = None, *, pip_segment: bool = False
) -> list[str]:
    if pip_segment:
        req = _extract_flag_value(token, next_token, WORKFLOW_REQ_FLAGS, WORKFLOW_REQ_PREFIXES)
        if req and _is_repo_local_target(req, root):
            return [f"consumes repo-local requirements file {req!r}"]
        edit = _extract_flag_value(token, next_token, WORKFLOW_EDIT_FLAGS, WORKFLOW_EDIT_PREFIXES)
        if edit and _is_repo_local_target(edit, root):
            return [f"consumes repo-local editable target {edit!r}"]
    clean = token.strip("\"'`();, \t")
    if clean.startswith(("scripts/", "./scripts/", "testdata/")):
        return [f"consumes repo-local helper file {clean!r}"]
    if clean.endswith((".sh", ".py", ".bash")) and _is_repo_local_target(clean, root):
        return [f"consumes repo-local helper file {clean!r}"]
    return []


def _is_pip_tool_token(token: str) -> bool:
    name = re.split(r"[/\\]", token)[-1].lower()
    return PIP_NAME_RE.search(token) is not None or name in PIP_TOOL_NAMES


def _shell_segments(tokens: list[str]) -> Iterable[list[str]]:
    """Split shell tokens into the commands between control operators."""

    segment: list[str] = []
    for token in tokens:
        if token in SHELL_CONTROL_OPERATORS:
            yield segment
            segment = []
        else:
            segment.append(token)
    yield segment


def _check_precheckout_command_tokens(tokens: list[str], root: Path | None = None) -> list[str]:
    # -r / -c / -e name a requirements file or an editable target only for a pip-like tool;
    # for jq, bash, grep and the rest they are that tool's own flags.
    findings: list[str] = []
    for segment in _shell_segments(tokens):
        norm = _normalize_pip_tokens(segment)
        pip_segment = any(_is_pip_tool_token(token) for token in norm)
        for idx, token in enumerate(norm):
            next_tok = norm[idx + 1] if idx + 1 < len(norm) else None
            findings.extend(
                _check_precheckout_token(token, next_tok, root, pip_segment=pip_segment)
            )
    return findings


CHECKOUT_USES_RE = re.compile(r"^actions/checkout@[0-9a-fA-F]{40}$")
ACCEPTED_LOCAL_REPOSITORIES = {
    "${{ github.repository }}",
    "${{github.repository}}",
    "vidiko/vmafx",
    "vmafx/vmafx",
}


def _is_valid_checkout_uses(uses_val: Any) -> bool:
    if not isinstance(uses_val, str):
        return False
    clean = uses_val.split("#", 1)[0].strip().strip("\"'")
    return bool(CHECKOUT_USES_RE.fullmatch(clean))


def _is_valid_checkout_repo(repo_val: Any) -> bool:
    if repo_val is None:
        return True
    clean = str(repo_val).strip().strip("\"'")
    if not clean:
        return True
    return clean.lower() in ACCEPTED_LOCAL_REPOSITORIES


def _is_root_checkout_path(path_val: Any) -> bool:
    if path_val is None:
        return True
    clean = str(path_val).strip().strip("\"'").rstrip("/")
    return clean in {"", "."}


def _is_truthy(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    if isinstance(val, str):
        return val.strip().lower() not in {"false", "0", "no", ""}
    return bool(val)


def _is_checkout_step(step: dict[str, Any]) -> bool:
    if not _is_valid_checkout_uses(step.get("uses")):
        return False
    if "_vmafx_fallback_inline_with" in step:
        raise ContractError("fallback parser: unsupported flow-style checkout with mapping")
    if step.get("if") is not None and bool(str(step.get("if")).strip()):
        return False
    if _is_truthy(step.get("continue-on-error")):
        return False
    with_dict = step.get("with")
    if isinstance(with_dict, dict):
        if not _is_valid_checkout_repo(with_dict.get("repository")):
            return False
        if not _is_root_checkout_path(with_dict.get("path")):
            return False
    return True


def _check_precheckout_pip_tokens(pip_tokens: list[str], root: Path | None = None) -> list[str]:
    findings: list[str] = []
    for edit in _extract_editable_targets(pip_tokens):
        if edit and _is_repo_local_target(edit, root):
            findings.append(f"consumes repo-local editable target {edit!r}")
    for pkg in _package_arguments(pip_tokens):
        if _is_repo_local_target(pkg, root):
            findings.append(f"consumes repo-local source target {pkg!r}")
    return findings


def _check_precheckout_pip_invocations(command: str, root: Path | None = None) -> list[str]:
    findings: list[str] = []
    for pip_tokens in _pip_install_tokens(command):
        findings.extend(_check_precheckout_pip_tokens(pip_tokens, root))
    return findings


def _step_consumes_repo_resources(step: dict[str, Any], root: Path | None = None) -> list[str]:
    findings: list[str] = []
    uses = str(step.get("uses", "")).strip()
    if uses.startswith(("./", ".\\")):
        findings.append(f"consumes local action {uses!r}")
    run = step.get("run")
    if isinstance(run, str):
        for _line_num, command in logical_lines(run):
            tokens = _shell_tokens(command)
            findings.extend(_check_precheckout_command_tokens(tokens, root))
            findings.extend(_check_precheckout_pip_invocations(command, root))
    return list(dict.fromkeys(findings))


def _parse_step_scalar(prop: str, val: str, step: dict[str, Any]) -> None:
    raw = val.split("#", 1)[0].strip()
    if raw.startswith(("[", "{", "*", "&", "!")):
        raise ContractError(f"fallback parser: unsupported flow-style {prop} value")
    clean = raw.strip("\"'")
    if prop in {"uses", "if", "continue-on-error"}:
        step[prop] = clean


def _start_step_block(prop: str, val: str, indent: int, step: dict[str, Any]) -> tuple[str, int]:
    clean = val.split("#", 1)[0].strip()
    if prop == "with":
        if clean:
            step["_vmafx_fallback_inline_with"] = clean
            return "", 0
        step.setdefault("with", {})
        return "with", indent
    if prop == "run":
        if clean.startswith(("[", "{", "*", "&", "!")):
            raise ContractError("fallback parser: unsupported flow-style run value")
        if clean.startswith(">"):
            step["run"] = ""
            return "run_folded", indent
        if clean.startswith("|"):
            step["run"] = ""
            return "run_literal", indent
        step["run"] = clean.strip("\"'")
        return "run_folded", indent
    return "", 0


def _parse_step_entry(
    raw_line: str,
    indent: int,
    step: dict[str, Any],
) -> tuple[str, int]:
    entry = _simple_yaml_mapping_entry(raw_line)
    if entry is None:
        return "", 0
    prop, val = entry
    if prop in {"uses", "if", "continue-on-error"}:
        _parse_step_scalar(prop, val, step)
        return "", 0
    if prop in {"with", "run"}:
        return _start_step_block(prop, val, indent, step)
    return "", 0


def _append_run_content(content: str, folded: bool, step: dict[str, Any]) -> None:
    if not content:
        step["run"] = step.get("run", "") + "\n"
        return
    cur = step.get("run", "")
    sep = " " if folded and cur and not cur.endswith("\n") else "\n"
    step["run"] = f"{cur}{sep}{content}" if cur else content


def _append_step_block_line(line: str, mode: str, step: dict[str, Any]) -> None:
    content = line.strip()
    if mode == "with":
        entry = _simple_yaml_mapping_entry(content)
        if entry is not None:
            key, raw_value = entry
            val = raw_value.split("#", 1)[0].strip().strip("\"'")
            step.setdefault("with", {})[key] = val
    elif mode in {"run_folded", "run_literal"}:
        _append_run_content(content, mode == "run_folded", step)


def _start_fallback_step(
    raw_step: str, spaces: int, job_steps: list[dict[str, Any]]
) -> tuple[dict[str, Any], str, int]:
    step: dict[str, Any] = {}
    job_steps.append(step)
    rest = raw_step.strip()
    if rest.startswith(("[", "{", "*", "&", "!", "<<:")):
        raise ContractError("fallback parser: unsupported flow-style step mapping")
    if rest and _simple_yaml_mapping_entry(rest) is None:
        raise ContractError("fallback parser: unsupported workflow step structure")
    mode, indent = _parse_step_entry(rest, spaces, step) if rest else ("", 0)
    return step, mode, indent


def _handle_fallback_step_line(
    line: str,
    cur_job: str | None,
    jobs: dict[str, list[dict[str, Any]]],
    cur_step: dict[str, Any] | None,
    mode: str,
    indent: int,
) -> tuple[dict[str, Any] | None, str, int]:
    spaces = len(line) - len(line.lstrip(" "))
    if mode and cur_step is not None:
        if not line.strip() or spaces > indent:
            _append_step_block_line(line, mode, cur_step)
            return cur_step, mode, indent
        mode, indent = "", 0
    m_step = re.match(r"^\s*-\s*(.*)$", line)
    if m_step and cur_job is not None:
        return _start_fallback_step(m_step.group(1), spaces, jobs[cur_job])
    if cur_step is not None:
        new_mode, new_indent = _parse_step_entry(line, spaces, cur_step)
        return cur_step, new_mode, new_indent
    return None, "", 0


def _simple_yaml_mapping_entry(line: str) -> tuple[str, str] | None:
    match = SIMPLE_YAML_MAPPING_RE.match(line.strip())
    if match is None:
        return None
    key = next(group for group in match.groups()[:3] if group is not None)
    return key, match.group(4)


def _fallback_jobs_lines(text: str) -> Iterator[tuple[str, int, tuple[str, str] | None]]:
    """Yield the lines inside the fallback parser's top-level jobs mapping."""
    in_jobs = False
    for line in text.splitlines():
        spaces = len(line) - len(line.lstrip(" "))
        mapping = _simple_yaml_mapping_entry(line)
        if spaces == 0 and mapping is not None and mapping[0] == "jobs":
            jobs_value = mapping[1].split("#", 1)[0].strip()
            if jobs_value:
                raise ContractError("fallback parser: unsupported flow-style jobs mapping")
            in_jobs = True
            continue
        if in_jobs and line and not line.startswith((" ", "#")):
            in_jobs = False
        if in_jobs:
            yield line, spaces, mapping


def _parse_workflow_jobs_fallback(text: str) -> dict[str, list[dict[str, Any]]]:
    jobs: dict[str, list[dict[str, Any]]] = {}
    cur_job: str | None = None
    in_steps = False
    cur_step: dict[str, Any] | None = None
    mode, indent = "", 0
    for line, spaces, mapping in _fallback_jobs_lines(text):
        job_mapping = mapping if spaces == WORKFLOW_JOB_INDENT else None
        if job_mapping and not job_mapping[1].split("#", 1)[0].strip():
            cur_job = job_mapping[0]
            jobs[cur_job] = []
            in_steps, cur_step, mode, indent = False, None, "", 0
        elif job_mapping:
            raise ContractError("fallback parser: unsupported inline job mapping")
        elif (
            cur_job is not None
            and spaces == WORKFLOW_STEPS_INDENT
            and mapping is not None
            and mapping[0] == "steps"
        ):
            if mapping[1].split("#", 1)[0].strip():
                raise ContractError("fallback parser: unsupported flow-style steps sequence")
            in_steps = True
        elif in_steps and re.match(r"^    \S", line):
            in_steps, cur_step, mode, indent = False, None, "", 0
        elif in_steps:
            cur_step, mode, indent = _handle_fallback_step_line(
                line, cur_job, jobs, cur_step, mode, indent
            )
    if not jobs:
        raise ContractError("fallback parser: workflow jobs mapping missing or unsupported")
    return jobs


def _load_workflow_jobs(text: str) -> dict[str, Any]:
    if yaml is not None:
        try:
            data = yaml.safe_load(text)
        except Exception as error:
            raise ContractError(f"malformed workflow YAML: {error}") from error
        if data is None:
            return {}
        if not isinstance(data, dict) or not isinstance(data.get("jobs"), dict):
            raise ContractError("malformed workflow YAML: root or jobs mapping missing")
        return cast(dict[str, Any], data["jobs"])
    return _parse_workflow_jobs_fallback(text)


def _scan_job_checkout_ordering(path: Path, job_id: str, raw_steps: Any, root: Path) -> list[str]:
    if not isinstance(raw_steps, list):
        return []
    findings: list[str] = []
    checked_out = False
    for step in raw_steps:
        if not isinstance(step, dict):
            continue
        if _is_checkout_step(step):
            checked_out = True
        elif not checked_out:
            for reason in _step_consumes_repo_resources(step, root):
                findings.append(
                    f"{_format_repo_path(path)}: job {job_id!r} {reason} before actions/checkout"
                )
    return findings


def scan_workflow_checkout_ordering(path: Path, text: str, root: Path | None = None) -> list[str]:
    search_root = _resolve_search_root(root)
    jobs = _load_workflow_jobs(text)
    findings: list[str] = []
    for job_id, job_data in jobs.items():
        raw_steps = job_data.get("steps") if isinstance(job_data, dict) else job_data
        findings.extend(_scan_job_checkout_ordering(path, job_id, raw_steps, search_root))
    return findings


def tracked_paths(root: Path) -> list[Path]:
    """Return the files git tracks, or without a .git directory the files in the tree."""
    git_dir = root / ".git"
    raw_paths: list[Path] = []
    if git_dir.exists():
        git_bin = shutil.which("git") or "git"
        try:
            result = subprocess.run(  # noqa: S603
                [git_bin, "-C", str(root), "ls-files", "-z"],
                check=True,
                capture_output=True,
                timeout=GIT_TIMEOUT_S,
            )
            for raw in result.stdout.split(b"\0"):
                if raw:
                    raw_paths.append(Path(os.fsdecode(raw)))
        except (subprocess.CalledProcessError, OSError, subprocess.TimeoutExpired) as error:
            raise ContractError(f"git ls-files failed in {root}: {error}") from error
    else:
        for path in root.rglob("*"):
            try:
                rel = path.relative_to(root)
            except ValueError:
                continue
            if any(
                part.startswith(".") and part not in {".github", ".devcontainer"}
                for part in rel.parts
            ):
                continue
            if path.is_file():
                raw_paths.append(rel)
    return raw_paths


MAX_GUIDE_SIZE_BYTES = 4 * 1024 * 1024  # 4 MiB
MAX_AGGREGATE_GUIDE_BYTES = 32 * 1024 * 1024  # 32 MiB
MAX_GUIDE_LINE_LENGTH = 100_000

# Text that restates the uv version goes stale on the next uv update (the requirements
# guide still said 0.13.1 after the manifest moved to 0.13.6). Decision records and the
# changelog describe their own moment and keep their numbers.
_UV_VERSION_NUMBER = r"\b(?:v\d+|\d+)\.\d+\.\d+\b"
UV_VERSION_ECHO = re.compile(
    rf"\b(?:uv_version|vmafx-uv-version)\b.{{0,40}}?{_UV_VERSION_NUMBER}"
    r"|"
    rf"{_UV_VERSION_NUMBER}.{{0,40}}?\b(?:uv_version|vmafx-uv-version)\b"
    r"|"
    rf"\buv\b[\s`'\"*()\[\]/:,=@~><-]{{0,25}}(?:\bversion\b[\s:]*)?[\s`'\"*()\[\]/:,=@~><-]{{0,25}}{_UV_VERSION_NUMBER}"
)
UV_VERSION_HISTORY_PREFIXES = (
    "changelog.d/",
    "docs/adr/",
    "docs/changelog-archive/",
    "docs/rebase-notes.d/",
    "docs/research/",
    "docs/state.d/",
)
# docs/state.md rows and rebase notes are dated records of what happened then;
# docs/rebase-notes.md is also rendered, so a pull request may not edit it (ADR-2197).
UV_VERSION_HISTORY_EXACT = ("CHANGELOG.md", "docs/rebase-notes.md", "docs/state.md")
# The guide beside the state fragments is a live page, not a dated row.
STATE_FRAGMENT_GUIDE = "docs/state.d/_README.md"


def is_uv_version_history_path(relative: Path) -> bool:
    """True when the path is a dated record (changelog, decision, research, rebase note, state row)."""
    posix = relative.as_posix()
    if posix == STATE_FRAGMENT_GUIDE:
        return False
    return posix in UV_VERSION_HISTORY_EXACT or posix.startswith(UV_VERSION_HISTORY_PREFIXES)


def scan_uv_version_echo(relative: Path, content: Iterable[str] | str) -> list[str]:
    """Report each line of a guide that restates the reviewed uv version."""
    if relative.suffix.lower() != ".md" or is_uv_version_history_path(relative):
        return []
    line_iter: Iterable[str] = content.splitlines() if isinstance(content, str) else content
    display_path = _format_repo_path(relative)
    manifest_path = _format_repo_path(MANIFEST_PATH)
    problems: list[str] = []
    for number, raw_line in enumerate(line_iter, start=1):
        line = raw_line.rstrip("\r\n")
        if len(line) > MAX_GUIDE_LINE_LENGTH:
            problems.append(
                f"{display_path}:{number}: line of {len(line)} characters exceeds the scan limit "
                f"of {MAX_GUIDE_LINE_LENGTH}; split it so the uv version scan can read it"
            )
        elif UV_VERSION_ECHO.search(line):
            problems.append(
                f"{display_path}:{number}: names a uv version; point at uv_version in {manifest_path}"
            )
    return problems


def _read_consumer_bytes(root: Path, relative: Path) -> bytes:
    """Return one consumer as stored, read under the install-surface cap."""
    name = _format_repo_path(relative)
    over = f"{name}: install surface exceeds {MAX_INSTALL_SURFACE_BYTES} bytes"
    return _read_capped(root / relative, name, MAX_INSTALL_SURFACE_BYTES, over)


def _consumer_text(relative: Path, raw: bytes) -> str:
    """Return a consumer's bytes as text with LF line ends only."""
    name = _format_repo_path(relative)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ContractError(f"{name}: {error}") from error
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _scan_consumers(root: Path, manifest: dict[str, Any], all_tracked: list[Path]) -> list[str]:
    """Scan every tracked consumer under the per-file and aggregate caps.

    Each consumer is read first, and the aggregate counts the bytes as they
    were read: before line ends are normalised, and also when they do not
    decode. A file the per-file cap refuses does not count. When the aggregate cap is crossed, the finding names the file that crossed
    it and how many consumers were left unscanned (issue 3681).
    """
    problems: list[str] = []
    consumer_bytes = 0
    consumers = list(tracked_consumer_paths(root, all_paths=all_tracked))
    for index, relative in enumerate(consumers):
        try:
            raw = _read_consumer_bytes(root, relative)
        except ContractError as error:
            problems.append(str(error))
            continue
        except OSError as error:
            problems.append(f"{_format_repo_path(relative)}: {error}")
            continue
        consumer_bytes += len(raw)
        if consumer_bytes > MAX_AGGREGATE_CONSUMER_BYTES:
            problems.append(
                f"aggregate consumer size {consumer_bytes} exceeds limit of "
                f"{MAX_AGGREGATE_CONSUMER_BYTES} bytes; the consumer that crossed "
                f"it is {_format_repo_path(relative)}; {len(consumers) - index} consumers, "
                f"including this one, left unscanned"
            )
            break
        try:
            text = _consumer_text(relative, raw)
        except ContractError as error:
            problems.append(str(error))
            continue
        problems.extend(_scan_consumer(relative, text, manifest, root))
    return problems


def _scan_guides(root: Path, all_tracked: list[Path]) -> list[str]:
    """Scan tracked non-history Markdown guides for restated uv versions."""
    problems: list[str] = []
    total_bytes = 0
    for relative in all_tracked:
        if relative.suffix.lower() != ".md" or is_uv_version_history_path(relative):
            continue
        guide = root / relative
        try:
            st = guide.stat()
            if not stat.S_ISREG(st.st_mode):
                continue
            size = st.st_size
            total_bytes += size
            if size > MAX_GUIDE_SIZE_BYTES:
                problems.append(
                    f"{_format_repo_path(relative)}: file size {size} exceeds maximum guide limit of {MAX_GUIDE_SIZE_BYTES} bytes"
                )
                continue
            if total_bytes > MAX_AGGREGATE_GUIDE_BYTES:
                problems.append(
                    f"aggregate guide size {total_bytes} exceeds limit of {MAX_AGGREGATE_GUIDE_BYTES} bytes"
                )
                break
            with guide.open("r", encoding="utf-8", errors="replace") as stream:
                problems.extend(scan_uv_version_echo(relative, stream))
        except FileNotFoundError:
            continue
        except OSError as error:
            problems.append(f"{_format_repo_path(relative)}: cannot read guide: {error}")
    return problems


def tracked_consumer_paths(root: Path, all_paths: list[Path] | None = None) -> list[Path]:
    raw_paths = tracked_paths(root) if all_paths is None else all_paths
    paths = []
    for relative in raw_paths:
        parts = relative.parts
        name = relative.name.lower()
        supported = (
            relative.suffix.lower() in {".sh", ".ps1"}
            or (
                parts[:2] == (".github", "workflows")
                and relative.suffix.lower() in {".yml", ".yaml"}
            )
            or _is_container_recipe(relative)
            or name in {"makefile", "gnumakefile", "noxfile.py"}
        )
        fixture = "tests" in parts or name.startswith(("test-", "test_"))
        if supported and not fixture:
            paths.append(relative)
    return sorted(paths)


def read_lock_metadata(text: str) -> dict[str, str]:
    metadata: dict[str, str] = {}
    for line in text.splitlines()[:8]:
        match = re.fullmatch(r"# vmafx-([a-z0-9-]+): (.+)", line)
        if match:
            metadata[match.group(1)] = match.group(2)
    return metadata


def _read_capped(path: Path, relative: str, cap: int, over: str) -> bytes:
    """Refuse an over-cap file by its size, then read through the bounded reader."""
    if path.stat().st_size > cap:
        raise ContractError(over)
    return read_bounded(path, relative, max_bytes=cap)


def _read_lock(path: Path, relative: str | None = None) -> str:
    """Read one lock under the lock cap, also when it grows after the size check."""
    name = relative or str(path)
    over = f"{name}: lock exceeds {MAX_LOCK_BYTES} bytes"
    return _read_capped(path, name, MAX_LOCK_BYTES, over).decode("utf-8")


def validate_lock(root: Path, manifest: dict[str, Any], entry: dict[str, Any]) -> list[str]:
    entry_problems = validate_manifest_entry(entry)
    if entry_problems:
        return entry_problems
    problems: list[str] = []
    output = entry["output"]
    path = root / output
    try:
        text = _read_lock(path, output)
    except ContractError as error:
        return [str(error)]
    except (OSError, UnicodeError) as error:
        return [f"{output}: {error}"]
    metadata = read_lock_metadata(text)
    try:
        expected = entry_digest(root, entry)
    except BoundedReadError as error:
        return [str(error)]
    if metadata.get("input-sha256") != expected:
        problems.append(f"{output}: source fingerprint is stale; run make python-locks-write")
    if metadata.get("uv-version") != manifest.get("uv_version"):
        problems.append(
            f"{output}: generator version {metadata.get('uv-version', '<missing>')} "
            f"does not match manifest uv_version {manifest.get('uv_version', '<missing>')}"
        )
    problems.extend(_validate_lock_requirements(text, output))
    return problems


def _split_hash_options(content: str, output: str, line: int) -> tuple[str, list[str]]:
    """Keep environment markers with the requirement and bound the option list."""
    requirement, *hashes = re.split(
        r"(?<!\s)\s+(?=--)", content, maxsplit=MAX_HASHES_PER_REQUIREMENT + 1
    )
    if len(hashes) > MAX_HASHES_PER_REQUIREMENT:
        raise ContractError(f"{output}:{line}: exceeds {MAX_HASHES_PER_REQUIREMENT} hash options")
    return requirement, hashes


def _validate_lock_requirements(text: str, output: str) -> list[str]:
    problems: list[str] = []
    requirements = 0
    for line, stripped in _requirements_file_lines(text, output):
        if stripped.startswith(("-", "--")):
            problems.append(
                f"{output}:{line}: lock file cannot contain unpinned directive {stripped.split()[0]!r}"
            )
            continue
        requirements += 1
        requirement, _ = _split_hash_options(stripped, output, line)
        if not EXACT_REQUIREMENT_RE.match(requirement):
            problems.append(f"{output}:{line}: dependency is not exactly version-pinned")
        if not HASH_RE.search(stripped):
            problems.append(f"{output}:{line}: dependency has no sha256 artifact hash")
    if requirements == 0:
        problems.append(f"{output}: lock contains no requirements")
    return problems


def _is_lock_path(rel: Path) -> bool:
    """Whether the tracked-lock scan reads ``rel`` (repository-relative) as a lock file."""
    return rel.name.endswith("-lock.txt") or (
        rel.parent == Path("requirements/locks") and rel.suffix == ".txt"
    )


def find_lock_files(root: Path) -> list[Path]:
    """Return sorted repository-relative paths to all python lockfiles."""
    locks: list[Path] = []
    git_dir = root / ".git"
    if git_dir.exists():
        git_bin = shutil.which("git") or "git"
        try:
            result = subprocess.run(  # noqa: S603
                [
                    git_bin,
                    "-C",
                    str(root),
                    "ls-files",
                    "--cached",
                    "--others",
                    "--exclude-standard",
                    "-z",
                ],
                check=True,
                capture_output=True,
                timeout=GIT_TIMEOUT_S,
            )
            for raw in result.stdout.split(b"\0"):
                if not raw:
                    continue
                rel = Path(os.fsdecode(raw))
                if _is_lock_path(rel):
                    locks.append(rel)
            return sorted(locks)
        except (subprocess.CalledProcessError, OSError, subprocess.TimeoutExpired) as error:
            raise ContractError(f"git ls-files failed in {root}: {error}") from error

    for path in root.rglob("*"):
        try:
            rel = path.relative_to(root)
        except ValueError:
            continue
        if any(part.startswith(".") for part in rel.parts):
            continue
        if path.is_file() and _is_lock_path(rel):
            locks.append(rel)
    return sorted(locks)


def _check_alias_liveness(root: Path, entries: list[dict[str, Any]]) -> list[str]:
    problems: list[str] = []
    for entry in entries:
        for alias_item in entry.get("install_aliases", []):
            if not isinstance(alias_item, dict):
                continue
            alias_str = alias_item.get("alias")
            if not isinstance(alias_str, str):
                continue
            consumers = _extract_bound_consumers(alias_item)
            for consumer in consumers:
                consumer_path = root / consumer
                if not consumer_path.is_file():
                    problems.append(
                        f"{entry['output']}: install alias {alias_str!r} declared consumer {consumer!r} does not exist"
                    )
                else:
                    try:
                        content = read_bounded_text(consumer_path, consumer)
                        if alias_str not in content:
                            problems.append(
                                f"{entry['output']}: install alias {alias_str!r} is not used in declared consumer {consumer!r}"
                            )
                    except BoundedReadError as error:
                        problems.append(str(error))
    return problems


def _scan_consumer(relative: Path, text: str, manifest: dict[str, Any], root: Path) -> list[str]:
    """Scan one consumer; its own contract error becomes one finding beside the others."""
    consumer_targets = get_manifest_lock_targets_for_consumer(relative, manifest, root)
    problems: list[str] = []
    try:
        problems.extend(scan_install_commands(relative, text, consumer_targets, root=root))
        if relative.parts[:2] == (".github", "workflows") and relative.suffix.lower() in {
            ".yml",
            ".yaml",
        }:
            problems.extend(scan_workflow_checkout_ordering(relative, text, root=root))
    except ContractError as error:
        # One over-limit or malformed consumer must not hide earlier findings.
        problems.append(str(error))
    return problems


def check(root: Path) -> int:
    try:
        manifest = load_manifest(root)
        entries = manifest["locks"]
        problems = check_uv_input_pins(root, manifest)
        problems.extend(
            problem for entry in entries for problem in validate_lock(root, manifest, entry)
        )
        problems.extend(_check_alias_liveness(root, entries))
        outputs_paths = {str(Path(entry["output"])) for entry in entries}

        for lock_file in find_lock_files(root):
            if str(lock_file) not in outputs_paths:
                problems.append(
                    f"unregistered lock file {_format_repo_path(lock_file)} not present in manifest"
                )

        all_tracked = tracked_paths(root)
        problems.extend(_scan_guides(root, all_tracked))
        problems.extend(_scan_consumers(root, manifest, all_tracked))
    except (ContractError, subprocess.CalledProcessError) as error:
        problems = [str(error)]

    for problem in problems:
        print(f"ERROR: {problem}", file=sys.stderr)
    if problems:
        return 1
    print(f"python dependency locks: OK ({len(manifest['locks'])} locks, hash-only installs)")
    return 0


def _run_uv(
    binary: str,
    args: Sequence[str],
    cwd: Path | None = None,
    *,
    timeout_seconds: float = SUBPROCESS_TIMEOUT_S,
    max_output_bytes: int = 16 * 1_048_576,
) -> TextCommandResult:
    """Execute uv via safe_subprocess with allowed_executables validation."""
    try:
        return run_command(
            [binary, *args],
            allowed_executables=(binary,),
            cwd=cwd,
            text=True,
            capture_output=True,
            check=False,
            timeout_seconds=timeout_seconds,
            max_output_bytes=max_output_bytes,
        )
    except CommandTimedOut as error:
        raise ContractError(f"uv timed out after {timeout_seconds:g}s: {error}") from error
    except CommandOutputLimitExceeded as error:
        raise ContractError(f"uv output exceeded {max_output_bytes} bytes: {error}") from error
    except (CommandValidationError, OSError) as error:
        raise ContractError(f"cannot execute uv ({binary}): {error}") from error


def uv_version(binary: str) -> str:
    """Execute the uv binary and return its parsed version string."""
    result = _run_uv(binary, ["--version"], cwd=None)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise ContractError(
            f"cannot execute {binary} --version: uv exited {result.returncode} ({detail})"
        )
    match = re.fullmatch(r"uv ([0-9]+(?:\.[0-9]+){2})(?: .*)?\n?", result.stdout)
    if not match:
        raise ContractError(f"cannot parse {binary} --version output: {result.stdout!r}")
    return match.group(1)


def render_stamped_lock(
    root: Path, manifest: dict[str, Any], entry: dict[str, Any], generated: Path
) -> bytes:
    """Build and validate the header-stamped UTF-8 bytes for one compiled lock."""
    output = entry["output"]
    try:
        raw_text = _read_lock(generated)
    except UnicodeError as error:
        raise ContractError(f"{output}: generated lock is not UTF-8: {error}") from error
    lines = raw_text.splitlines()
    while lines and lines[0].startswith("#"):
        lines.pop(0)
    body = "\n".join(lines).lstrip("\n")
    header = "\n".join(
        [
            LOCK_HEADER,
            f"# vmafx-uv-version: {manifest['uv_version']}",
            f"# vmafx-input-sha256: {entry_digest(root, entry)}",
            f"# vmafx-inputs: {', '.join(entry['inputs'])}",
            "",
        ]
    )
    stamped = (header + body + "\n").encode("utf-8")
    if len(stamped) > MAX_LOCK_BYTES:
        raise ContractError(f"{output}: lock exceeds {MAX_LOCK_BYTES} bytes")
    stamped_text = stamped.decode("utf-8")
    if problems := _validate_lock_requirements(stamped_text, output):
        raise ContractError("; ".join(problems[:3]))
    return stamped


def _stage_stamped_lock(destination: Path, stamped: bytes) -> Path:
    """Write stamped bytes to a unique sibling .tmp file and return its path."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(destination.stat().st_mode) if destination.is_file() else 0o644
    descriptor, raw_path = tempfile.mkstemp(
        dir=destination.parent,
        prefix=destination.name + ".",
        suffix=".tmp",
    )
    staged = Path(raw_path)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(stamped)
        staged.chmod(mode)
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    return staged


def install_stamped_lock(destination: Path, stamped: bytes) -> None:
    """Atomically install validated stamped lock bytes at destination."""
    staged = _stage_stamped_lock(destination, stamped)
    try:
        staged.replace(destination)
    finally:
        staged.unlink(missing_ok=True)


def stamp_lock(
    root: Path, manifest: dict[str, Any], entry: dict[str, Any], generated: Path
) -> None:
    """Build, validate and atomically install one manifest lock file."""
    stamped = render_stamped_lock(root, manifest, entry, generated)
    install_stamped_lock(root / entry["output"], stamped)


def pins_any(lock: Path, packages: Sequence[str]) -> bool:
    """Return whether the lock has an exact pin of one of the packages (PEP 503 names)."""
    if not lock.is_file():
        return False
    wanted = {re.sub(r"[-_.]+", "-", name).lower() for name in packages}
    for line in lock.read_text(encoding="utf-8").splitlines():
        match = EXACT_REQUIREMENT_RE.match(line.lstrip())
        name = match[0].split("==", 1)[0].split("[", 1)[0] if match else ""
        if name and re.sub(r"[-_.]+", "-", name).lower() in wanted:
            return True
    return False


def seed_with_current_lock(root: Path, entry: dict[str, Any], generated: Path) -> None:
    """Start a compile output as the current lock, so uv keeps every compatible pin.

    uv reads an existing ``-o`` file as its preferred versions. A lock that is
    absent or has no pin compiles from scratch and says so. A symlink is refused:
    a broken one would look like a lock that does not exist.
    """
    current = root / entry["output"]
    if current.is_symlink():
        raise ContractError(f"{entry['output']} is a symbolic link; a lock must be a regular file")
    if not current.exists():
        print(f"{entry['output']} has no current lock; every pin resolves to its newest release")
        return
    shutil.copyfile(current, generated)
    lines = current.read_text(encoding="utf-8", errors="replace").splitlines()
    if not any(EXACT_REQUIREMENT_RE.match(line.lstrip()) for line in lines):
        print(f"{entry['output']} has no pin to keep; every pin resolves to its newest release")


def compile_command(entry: dict[str, Any], generated: Path, upgrade: Sequence[str]) -> list[str]:
    """Return the uv argv of one lock, naming each package that may move."""
    command = ["pip", "compile", *entry["compile_args"], "-o", str(generated)]
    for name in upgrade:
        command += ["--upgrade-package", name]
    return command


def require_pinned_upgrades(root: Path, manifest: dict[str, Any], upgrade: Sequence[str]) -> None:
    """Raise ContractError when no manifest lock pins a requested upgrade package."""
    if not upgrade:
        return
    locks = [
        root / entry["output"]
        for entry in manifest["locks"]
        if isinstance(entry, dict) and isinstance(entry.get("output"), str)
    ]
    unpinned = [name for name in upgrade if not any(pins_any(lock, [name]) for lock in locks)]
    if unpinned:
        raise ContractError(f"no manifest lock pins {', '.join(unpinned)}")


def compile_entry(
    root: Path,
    resolved_uv: str,
    entry: dict[str, Any],
    generated: Path,
    upgrade: Sequence[str] = (),
) -> None:
    """Compile one manifest entry, preserving uv's diagnostic on failure."""
    compile_args = entry.get("compile_args")
    if not isinstance(compile_args, list) or not all(isinstance(arg, str) for arg in compile_args):
        raise ContractError(
            f"manifest lock entry {entry['output']!r} compile_args must be a list of str"
        )
    command = compile_command(entry, generated, upgrade)
    result = _run_uv(resolved_uv, command, cwd=root)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise ContractError(f"uv failed for {entry['output']}: {detail}")


def _generator_context(root: Path, uv_binary: str) -> tuple[str, dict[str, Any], str]:
    """Resolve uv and check the reviewed input pins before executing it."""
    try:
        resolved_uv = resolve_executable(uv_binary, root=root)
    except CommandValidationError as error:
        raise ContractError(f"cannot execute uv ({uv_binary}): {error}") from error
    manifest = load_manifest(root)
    problems = check_uv_input_pins(root, manifest)
    if problems:
        raise ContractError("\n".join(problems))
    return resolved_uv, manifest, uv_version(resolved_uv)


def _generator_entry(root: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    entries = [e for e in manifest["locks"] if find_uv_input_pins(root, e["inputs"])]
    if len(entries) != 1:
        outputs = [e["output"] for e in entries]
        raise ContractError(
            f"expected exactly one lock entry with an exact uv input pin, found {outputs}"
        )
    return cast("dict[str, Any]", entries[0])


def _check_bootstrap_pin(output: Path, version: str) -> None:
    pin = f"uv=={version}"
    try:
        text = _read_lock(output)
    except (OSError, UnicodeError) as error:
        raise ContractError(f"cannot read bootstrap lock {output}: {error}") from error
    problems = _validate_lock_requirements(text, str(output))
    uv_pins = []
    for number, content in _requirements_file_lines(text, str(output)):
        requirement, hashes = _split_hash_options(content, str(output), number)
        if not problems and (not hashes or not all(HASH_RE.fullmatch(token) for token in hashes)):
            problems.append(
                f"{output}:{number}: {requirement} requires valid sha256 artifact hashes"
            )
        match = EXACT_INPUT_PIN_RE.fullmatch(requirement)
        if not match:
            problems.append(
                f"{output}:{number}: found {requirement}, expected {pin} and exact pins"
            )
        elif _canonical_name(match[1]) == "uv":
            uv_pins.append("uv" + requirement.removeprefix(match[1]))
    if uv_pins != [pin]:
        found = ", ".join(uv_pins) or "no uv pin"
        problems.append(f"{output}: found {found}, expected {pin}")
    if problems:
        raise ContractError("\n".join(problems))


def _git_metadata_dirs(root: Path) -> tuple[Path, Path]:
    """Find the Git directory and common Git directory, including for linked worktrees."""
    git_bin = resolve_executable("git", root=root)
    result = run_command(
        [
            git_bin,
            "-C",
            str(root),
            "rev-parse",
            "--path-format=absolute",
            "--git-dir",
            "--git-common-dir",
        ],
        allowed_executables=(git_bin,),
        capture_output=True,
        text=False,
        check=False,
        timeout_seconds=GIT_TIMEOUT_S,
    )
    if result.returncode == 0:
        paths = [Path(os.fsdecode(line)) for line in result.stdout.splitlines()]
        match paths:
            case [git_dir, common_dir] if git_dir.is_absolute() and common_dir.is_absolute():
                return git_dir, common_dir
    raise ContractError(f"{root}: cannot determine Git metadata directories")


def _check_bootstrap_destination(root: Path, manifest: dict[str, Any], output: Path) -> None:
    """Protect repository files, including a linked worktree's Git and common Git directories."""
    destination = output.parent.resolve() / output.name
    root = root.resolve()
    resolved_output = output.resolve()
    dot_git = root / ".git"
    metadata = [dot_git.resolve()]
    if dot_git.exists():
        try:
            metadata.extend(path.resolve() for path in _git_metadata_dirs(root))
        except (CommandValidationError, CommandOutputLimitExceeded, OSError) as error:
            # CommandTimedOut inherits from OSError via TimeoutError.
            raise ContractError(f"{root}: cannot determine Git metadata directories") from error
    if any(
        destination.is_relative_to(path) or resolved_output.is_relative_to(path)
        for path in metadata
    ):
        raise ContractError(f"{output}: bootstrap output must not be inside the Git metadata")
    protected = [
        MANIFEST_PATH,
        *_manifest_input_paths(manifest),
        *(e["output"] for e in manifest["locks"]),
    ]
    if resolved_output in {(root / path).resolve() for path in protected}:
        raise ContractError(
            f"{output}: bootstrap output must be separate from the lock manifest, inputs and outputs"
        )
    if destination.is_relative_to(root) and _is_lock_path(destination.relative_to(root)):
        raise ContractError(
            f"{output}: bootstrap output must not be a path the lock scan reads as a lock file"
        )
    if destination.is_relative_to(root) and dot_git.exists():
        if destination.relative_to(root) in tracked_paths(root):
            raise ContractError(f"{output}: bootstrap output must not replace a tracked file")


def bootstrap_uv(root: Path, uv_binary: str, output: Path) -> int:
    """Use the installed generator to prepare a temporary lock for the reviewed uv."""
    resolved_uv, manifest, actual = _generator_context(root, uv_binary)
    version = manifest["uv_version"]
    _check_bootstrap_destination(root, manifest, output)
    entry = _generator_entry(root, manifest)
    if actual == version:
        output.unlink(missing_ok=True)
        print(f"uv {actual} matches uv_version; no bootstrap")
        return 0
    # Never reuse a leftover output. Start from the committed lock instead, so the
    # refresh job installs reviewed versions plus the reviewed uv, not new releases.
    output.unlink(missing_ok=True)
    try:
        seed_with_current_lock(root, entry, output)
        compile_entry(root, resolved_uv, entry, output.absolute())
        _check_bootstrap_pin(output, version)
    except BaseException:
        output.unlink(missing_ok=True)
        raise
    print(f"bootstrap: uv {actual} compiled {entry['output']} for uv {version} into {output}")
    return 0


def _lock_digest(path: Path) -> str | None:
    """Return the SHA-256 hex digest of an existing lock file, or None when absent."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise ContractError(f"{path}: {error}") from error
    return hashlib.sha256(data).hexdigest()


def _select_write_entries(
    root: Path, manifest: dict[str, Any], upgrade: Sequence[str]
) -> list[tuple[dict[str, Any], Path, str | None]]:
    """Return (entry, destination, initial_sha256) for every lock write() should build."""
    selected: list[tuple[dict[str, Any], Path, str | None]] = []
    for raw_entry in manifest["locks"]:
        if not isinstance(raw_entry, dict):
            raise ContractError("manifest lock entry is not an object")
        destination = root / raw_entry["output"]
        if upgrade and not pins_any(destination, upgrade):
            continue
        selected.append((raw_entry, destination, _lock_digest(destination)))
    return selected


def _install_stamped_locks(planned: Sequence[tuple[str, Path, str | None, bytes]]) -> None:
    """Stage every lock, verify no destination changed mid-run, then replace all."""
    staged: list[tuple[str, Path, str | None, Path]] = []
    try:
        for output, destination, before_digest, stamped in planned:
            staged_path = _stage_stamped_lock(destination, stamped)
            staged.append((output, destination, before_digest, staged_path))
        for output, destination, before_digest, _ in staged:
            if _lock_digest(destination) != before_digest:
                raise ContractError(f"{output}: changed while regenerating; rerun write")
        for output, destination, _, staged_path in staged:
            staged_path.replace(destination)
            print(f"wrote {output}")
    finally:
        for _, _, _, staged_path in staged:
            staged_path.unlink(missing_ok=True)


def write(
    root: Path, uv_binary: str, upgrade: Sequence[str] = (), *, keep_pins: bool = False
) -> int:
    """Regenerate the manifest lockfiles using uv and verify the updated locks.

    By default every lock resolves from scratch, so every unpinned package moves
    to its newest release. With ``keep_pins``, every lock starts from its current
    content and only what a changed input requires moves.

    With ``upgrade``, only the locks that pin one of those packages are
    regenerated: the named packages move, plus any pins their new releases
    require; other compatible pins stay. This is the path for a transitive pin
    with an advisory, since Renovate does not edit these locks.
    """
    resolved_uv, manifest, actual = _generator_context(root, uv_binary)
    if actual != manifest["uv_version"]:
        raise ContractError(
            f"uv {actual} does not match reviewed generator {manifest['uv_version']}"
        )
    require_pinned_upgrades(root, manifest, upgrade)
    selected = _select_write_entries(root, manifest, upgrade)
    planned: list[tuple[str, Path, str | None, bytes]] = []
    with tempfile.TemporaryDirectory(prefix="vmafx-python-lock-") as temporary:
        temp_root = Path(temporary)
        for index, (raw_entry, destination, before_digest) in enumerate(selected):
            generated = temp_root / f"{index}.txt"
            if upgrade or keep_pins:
                seed_with_current_lock(root, raw_entry, generated)
            compile_entry(root, resolved_uv, raw_entry, generated, upgrade)
            stamped = render_stamped_lock(root, manifest, raw_entry, generated)
            stamped_file = temp_root / f"{index}.stamped.txt"
            stamped_file.write_bytes(stamped)
            stamped_bytes = stamped_file.read_bytes()
            planned.append((raw_entry["output"], destination, before_digest, stamped_bytes))
    _install_stamped_locks(planned)
    return check(root)


def find_default_uv(root: Path) -> str:
    env_bin = os.environ.get("VMAFX_UV") or os.environ.get("UV_BINARY")
    if env_bin:
        return env_bin
    on_path = shutil.which("uv")
    if on_path:
        return on_path
    local_cached = root / ".workingdir/cache/scorecard-pins/uv-venv/bin/uv"
    if local_cached.is_file() and os.access(local_cached, os.X_OK):
        return str(local_cached)
    return "uv"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("check")
    subparsers.add_parser("outputs", help="print the manifest lock outputs, one per line")
    subparsers.add_parser("inputs", help="print the manifest lock inputs, one per line")
    writer = subparsers.add_parser("write")
    bootstrap = subparsers.add_parser("bootstrap-uv", help="prepare a temporary lock for a uv bump")
    bootstrap.add_argument("--output", type=Path, required=True)
    for command in (writer, bootstrap):
        command.add_argument("--uv", default=None)
    moves = writer.add_mutually_exclusive_group()
    moves.add_argument(
        "--keep-pins",
        action="store_true",
        help="regenerate every lock from its current content; only changed inputs move pins",
    )
    moves.add_argument(
        "--upgrade-package",
        action="append",
        default=[],
        metavar="NAME",
        help=(
            "regenerate only the locks that pin NAME; move NAME and pins its "
            "new release requires, keeping other compatible pins (repeatable)"
        ),
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    root = args.root.resolve()
    try:
        if args.command in ("write", "bootstrap-uv"):
            uv_bin = args.uv or find_default_uv(root)
            if args.command == "bootstrap-uv":
                return bootstrap_uv(root, uv_bin, args.output)
            return write(root, uv_bin, args.upgrade_package, keep_pins=args.keep_pins)
        if args.command in ("outputs", "inputs"):
            listing = manifest_outputs(root) if args.command == "outputs" else manifest_inputs(root)
            print("\n".join(listing))
            return 0
        return check(root)
    except (ContractError, OSError, subprocess.CalledProcessError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
