#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Guard ONNX Runtime workflow sources and ClangBuildAnalyzer tarball pins.

The ONNX Runtime NuGet pin table is the single source for CPU and GPU installs.
ClangBuildAnalyzer downloads retain their existing digest and order checks.
Exit codes: 0 success, 1 findings, 2 I/O or configuration error.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.parse
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]  # PyYAML ships no stubs in the hook env, as in scripts/ci/check-helm-selector-isolation.py

EXIT_SUCCESS = 0
EXIT_FINDINGS = 1
EXIT_ERROR = 2

DEFAULT_ROOT = Path(__file__).resolve().parents[2]
HEX_RE = re.compile(r"^[a-f0-9]{64}$")
TAR_EXTRACT_RE = re.compile(r"\btar\b.*?(?:-[a-zA-Z0-9]*x|--extract)")
SHA_CHECK_RE = re.compile(r"\bsha256sum\b.*?(?:--check|-c\b)")
GPU_MARKER_RE = re.compile(r"onnxruntime-[^\s\"'/]*-gpu")
MAX_COMMAND_LINES = 256
MAX_STEP_LINES = 10000
MAX_YAML_NODES = 16_384
MAX_YAML_DEPTH = 64
MAX_YAML_EVENT_STEPS = MAX_YAML_NODES * 2 + 8
MAX_PERCENT_DECODE_ROUNDS = 3
MAX_RUN_LINES = MAX_STEP_LINES * 2
MAX_RUN_TOKENS = MAX_STEP_LINES * 4
MAX_EXPANSION_DEPTH = 32
# Skip quoted strings and expansions when finding shell command boundaries or comments.
WORKFLOW_BOUNDARY_RE = re.compile(
    r"""\\.\#?|'[^']*'|"(?:\\.|`(?:\\.|[^`\\]++)*`|\$\([^()]*\)|\$\{[^}]*\}|\$(?![({])|[^"\\$`]++)*"|"""
    r"""`(?:\\.|[^`\\]++)*`|\$\([^()]*\)|\$\{[^}]*\}|"""
    r"""(?P<stop>\|\||[;|]|&&|(?<![<>])&(?!>)|(?<!\S)\#.*|\Z)"""
)
EXPANSION_SPAN_RE = re.compile(r"`(?:\\.|[^`\\])*`|\$\([^()]*\)|\$\{\{[^}]*\}\}|\$\{[^}]*\}")
UNCLOSED_SHELL_GAP_RE = re.compile(r"""['"`\\]|\$\(|\$\{|(?<!<)<<(?!<)""")
CONTAINER_BINDING_RE = re.compile(r"^\s*(?:ARG|ENV)\s+([A-Za-z_][A-Za-z0-9_]*)=(.+?)\s*$")
LITERAL_BINDING_RE = re.compile(r"""(["']?)([A-Za-z0-9_.+-]+)\1(?:\s+#.*)?""")
LITERAL_VALUE_RE = re.compile(r"[A-Za-z0-9_.+-]+")
GUARDED_COMMENT_MARKERS: tuple[str, ...] = (
    "ort_nuget_install.py",
    "api.nuget.org",
    "nuget.org/api/v2/package",
    "onnxruntime/releases/download",
    "microsoft.ml.onnxruntime",
)
UNPROVABLE_COMMENT_PREFIX_CHARS: frozenset[str] = frozenset({"'", '"', "`", "$", "\\"})
COMMENT_BOUNDARY_FINDING = "comment boundary before ONNX Runtime marker not provable"
YAML_PARSE_FINDING = "workflow YAML not parseable"
YAML_DEPTH_FINDING = f"workflow YAML nests deeper than {MAX_YAML_DEPTH} levels"
RUN_STYLE_FINDING = (
    "run scalar style not allowed for ONNX Runtime step (use run: | or a one-line run:)"
)
SHELL_FINDING = "shell other than bash not allowed for ONNX Runtime step"
SHELL_LINE_FINDING = "shell line in ONNX Runtime step not lexically closed"
MARKER_SPLIT_FINDING = "ONNX Runtime marker split across shell quoting"
PERCENT_ENCODING_FINDING = "percent-encoding not resolvable"
YAML_ANCHOR_FINDING = "YAML anchor, alias, or merge key not allowed in ONNX Runtime workflow"
FLOW_STEP_FINDING = "flow-style YAML step or steps sequence not allowed for ONNX Runtime step"
HELPER_FLAGS: frozenset[str] = frozenset(
    {
        "--package",
        "--version",
        "--prefix",
        "--pkgconfig-dir",
        "--cache-dir",
        "--print-pin",
    }
)
MAX_HELPER_FLAGS = len(HELPER_FLAGS)
CONTAINER_SHAPE_FINDING = "container ort_nuget_install.py instruction violates canonical RUN shape (allowed beside the helper: an ORT_VERSION assignment and ldconfig; put other commands in their own RUN)"
CONTAINER_RUN_RE = re.compile(r"^RUN\s+(?!-|\s*\[)(.+)$", re.I)
CONTAINER_FORBIDDEN_RE = re.compile(
    r"[\"'`;|(){}]|<<|\$\(|(?<!&)&(?!&)|\beval\b|\b(?:sh|bash)\s+-[A-Za-z]*c\b|\benv\s"
)
CONTAINER_ORT_ASSIGN_RE = re.compile(r"^(?:export\s+)?ORT_VERSION=([0-9]+(?:\.[0-9]+)+)$")
HELPER_TOKEN_RE = re.compile(r"\bort_nuget_install\b(?!\.py)")
CONTAINER_HELPER_CMD_RE = re.compile(
    r"^python3\s+(?:/build/vmaf/)?scripts/ci/ort_nuget_install\.py"
    r"((?:\s+--[a-z-]+(?:=|\s+)(?!-)\S+)+)$"
)
CONTAINER_HELPER_VERSION_REF_RE = re.compile(
    r'(--version(?:=|\s+))(?:\$ORT_VERSION|\$\{ORT_VERSION\}|"\$ORT_VERSION"|"\$\{ORT_VERSION\}")'
)
CONTAINER_QUOTED_VERSION_RE = re.compile(
    r"""(--version(?:=|\s+))(["'])([0-9]+(?:\.[0-9]+)+)\2(?=\s|&&|$)"""
)
CONTAINER_FLAG_PAIR_RE = re.compile(
    r"""(?:\s+|^)(--[a-z-]+)(?:=|\s+)(?!-)((?:'[^']*'|"(?:\\.|[^"\\])*"|[^\s"'])+)"""
)
CONTAINER_VERSION_ARG_RE = re.compile(
    r"""^(?:(["']?)[0-9]+(?:\.[0-9]+)+\1|\$ORT_VERSION|\$\{ORT_VERSION\}|"\$ORT_VERSION"|"\$\{ORT_VERSION\}")$"""
)
PACKAGE_VALUE_RE = re.compile(r"""^(["']?)([A-Za-z0-9_-]+)\1$""")
CONTAINER_FLAG_VALUE_RE = re.compile(
    r"""^(?:[A-Za-z0-9_./][A-Za-z0-9_./-]*"""
    r"""|'(?![-\s])[A-Za-z0-9_./:;-]+'"""
    r"""|"(?![-\s])(?:[A-Za-z0-9_./:;-]|\$\{[A-Za-z_][A-Za-z0-9_]*\}|\$[A-Za-z_][A-Za-z0-9_]*)+")$"""
)
URL_AUTHORITY_RE = re.compile(
    r"(?:(?<=://)|(?<![^\s=(`]))(?:[^\s/@?#]*@)?([A-Za-z0-9.-]+)(?::[0-9]+)?(/[^\s]*)"
)
NUGET_PACKAGE_PREFIXES = ("/v3-flatcontainer/", "/api/v2/package/")
STATIC_NUGET_ID_RE = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_.-]*[A-Za-z0-9_])?")
ORT_PACKAGE_RE = re.compile(r"microsoft\.ml\.onnxruntime(?:[.a-z0-9_-]*)", re.I)


class TrackedDownload:
    """Specification of a tracked release tarball download."""

    def __init__(
        self,
        name: str,
        marker: str,
        sha_var: str,
        version_var: str,
        has_gpu_flavour: bool = False,
    ) -> None:
        self.name = name
        self.marker = marker
        self.sha_var = sha_var
        self.version_var = version_var
        self.has_gpu_flavour = has_gpu_flavour
        self.sha_re = re.compile(rf"\b{re.escape(sha_var)}\b\s*[:=]\s*[\"']?([^\"'\s#\\]+)[\"']?")
        self.version_re = re.compile(
            rf"\b{re.escape(version_var)}\b\s*[:=]\s*[\"']?([0-9.]+)[\"']?"
        )


TRACKED_DOWNLOADS: tuple[TrackedDownload, ...] = (
    TrackedDownload(
        name="ONNX Runtime",
        marker="onnxruntime/releases/download",
        sha_var="ORT_SHA256",
        version_var="ORT_VERSION",
        has_gpu_flavour=True,
    ),
    TrackedDownload(
        name="ClangBuildAnalyzer",
        marker="aras-p/ClangBuildAnalyzer/archive",
        sha_var="CLANGBUILDANALYZER_SHA256",
        version_var="CLANGBUILDANALYZER_VERSION",
        has_gpu_flavour=False,
    ),
)


@dataclass(frozen=True)
class WorkflowStep:
    """Parsed YAML step boundaries, key nodes, shell inheritance, and duplicate keys."""

    first_line: int
    last_line: int
    start_index: int
    run_key_line: int | None
    run_node: Any
    run_nodes: tuple[tuple[int, Any], ...]
    env_node: Any
    shell_node: Any
    duplicate_keys: frozenset[str]
    default_shell: str = ""
    has_flow_style: bool = False


@dataclass(frozen=True)
class WorkflowModel:
    """Parsed workflow YAML step list and parse finding."""

    steps: tuple[WorkflowStep, ...]
    root: Any = None
    error_line: int | None = None
    error_message: str = ""


def _yaml_error_line(error: Any) -> int:
    """Return the 1-based line number from a PyYAML error mark, or 1 when unmarked."""
    mark = getattr(error, "problem_mark", None) or getattr(error, "context_mark", None)
    return int(mark.line) + 1 if mark is not None else 1


def _percent_decode(text: str) -> tuple[str, bool]:
    """Percent-decode text up to MAX_PERCENT_DECODE_ROUNDS rounds and report stability."""
    current = text
    for _ in range(MAX_PERCENT_DECODE_ROUNDS):
        if "%" not in current:
            return current, True
        updated = urllib.parse.unquote(current)
        if updated == current:
            return current, True
        current = updated
    return current, urllib.parse.unquote(current) == current


def _push_child_collections(
    node: Any,
    default_shell: str,
    stack: list[tuple[Any, str]],
    seen: set[tuple[int, str]],
) -> None:
    """Push unvisited `(child, default_shell)` collection nodes onto stack in reverse source order."""
    children: list[Any] = []
    if isinstance(node, yaml.SequenceNode):
        children = list(node.value[:MAX_YAML_NODES])
    elif isinstance(node, yaml.MappingNode):
        for key_node, val_node in node.value[:MAX_YAML_NODES]:
            children.extend((key_node, val_node))
    for child in reversed(children[:MAX_YAML_NODES]):
        state = (id(child), default_shell)
        if isinstance(child, yaml.CollectionNode) and state not in seen:
            seen.add(state)
            stack.append((child, default_shell))


def _sequence_item_first_line(seq: Any, item: Any, lines: list[str], floor_line: int) -> int:
    """Return 0-based first physical line of a sequence item, including a bare `-` line."""
    item_line = int(item.start_mark.line)
    if bool(seq.flow_style) or not lines:
        return item_line
    seq_col = int(seq.start_mark.column)
    lower = max(floor_line, int(seq.start_mark.line), item_line - MAX_STEP_LINES)
    for line_idx in range(min(item_line, len(lines) - 1), lower - 1, -1):
        raw = lines[line_idx]
        if len(raw) > seq_col and not raw[:seq_col].strip() and raw[seq_col] == "-":
            return line_idx
    return item_line


def _mapping_last_line(mapping: Any, lines: list[str], first_line: int) -> int:
    """Return 0-based last physical content line of a YAML mapping node."""
    if not lines:
        return first_line
    end_line = int(mapping.end_mark.line)
    end_col = int(mapping.end_mark.column)
    if bool(mapping.flow_style):
        return max(first_line, min(end_line, len(lines) - 1))
    if end_line < len(lines):
        prefix = lines[end_line][:end_col].strip()
        if prefix and not prefix.startswith("#"):
            return max(first_line, end_line)
    last = min(end_line - 1, len(lines) - 1)
    key_col = int(mapping.start_mark.column)
    floor = max(first_line, last - MAX_STEP_LINES)
    for line_idx in range(last, floor - 1, -1):
        stripped = lines[line_idx].lstrip(" ")
        if not stripped:
            continue
        if stripped.startswith("#") and len(lines[line_idx]) - len(stripped) <= key_col:
            continue
        return line_idx
    return first_line


def _build_workflow_step(
    mapping: Any,
    lines: list[str],
    first_line: int,
    default_shell: str = "",
    enclosing_flow: bool = False,
) -> WorkflowStep | None:
    """Build a WorkflowStep when mapping has a scalar `run` or `uses` key."""
    seen: set[str] = set()
    dupes: set[str] = set()
    first_values: dict[str, Any] = {}
    run_nodes: list[tuple[int, Any]] = []
    for key_node, val_node in mapping.value[:MAX_YAML_NODES]:
        if not isinstance(key_node, yaml.ScalarNode):
            continue
        key = str(key_node.value)
        if key in seen:
            dupes.add(key)
        seen.add(key)
        first_values.setdefault(key, val_node)
        if key == "run":
            run_nodes.append((int(key_node.start_mark.line), val_node))
    if "run" not in seen and "uses" not in seen:
        return None
    return WorkflowStep(
        first_line=first_line,
        last_line=_mapping_last_line(mapping, lines, first_line),
        start_index=int(mapping.start_mark.index),
        run_key_line=run_nodes[0][0] if run_nodes else None,
        run_node=first_values.get("run"),
        run_nodes=tuple(run_nodes),
        env_node=first_values.get("env"),
        shell_node=first_values.get("shell"),
        duplicate_keys=frozenset(dupes),
        default_shell=default_shell,
        has_flow_style=enclosing_flow or bool(mapping.flow_style),
    )


def _is_bash_scalar(node: Any) -> bool:
    """Return True when node is the plain string scalar `bash`."""
    return (
        isinstance(node, yaml.ScalarNode)
        and str(node.tag) == "tag:yaml.org,2002:str"
        and str(node.value) == "bash"
    )


def _key_values(mapping: Any, key: str) -> list[Any]:
    """Return the value node of every `key` entry in mapping; [] when mapping is not a mapping."""
    if not isinstance(mapping, yaml.MappingNode):
        return []
    return [
        val
        for key_node, val in mapping.value[:MAX_YAML_NODES]
        if isinstance(key_node, yaml.ScalarNode) and str(key_node.value) == key
    ]


def _single_shell_state(states: list[str]) -> str:
    """Return the shell state of one key: `dup` when the key repeats, empty when it is absent."""
    if len(states) > 1:
        return "dup"
    return states[0] if states else ""


def _defaults_shell_state(defaults_node: Any) -> str:
    """Return `bash`, `other`, `dup` or empty for the `run.shell` setting of a `defaults` value."""
    return _single_shell_state(
        [
            _single_shell_state(
                ["bash" if _is_bash_scalar(node) else "other" for node in _key_values(run, "shell")]
            )
            for run in _key_values(defaults_node, "run")
        ]
    )


def _mapping_default_shell(mapping: Any, inherited: str) -> str:
    """Return the default shell for mapping's children: its own `defaults.run.shell`, else inherited."""
    if inherited == "dup":
        return "dup"
    own = _single_shell_state(
        [_defaults_shell_state(node) for node in _key_values(mapping, "defaults")]
    )
    return own or inherited


def _sequence_steps(seq: Any, lines: list[str], default_shell: str) -> list[WorkflowStep]:
    """Extract WorkflowStep entries from a YAML SequenceNode."""
    steps: list[WorkflowStep] = []
    floor_line = int(seq.start_mark.line)
    seq_flow = bool(seq.flow_style)
    for item in seq.value[:MAX_YAML_NODES]:
        if not isinstance(item, yaml.MappingNode):
            continue
        first_line = _sequence_item_first_line(seq, item, lines, floor_line)
        step = _build_workflow_step(item, lines, first_line, default_shell, seq_flow)
        if step is not None:
            steps.append(step)
        floor_line = max(floor_line, _mapping_last_line(item, lines, first_line) + 1)
    return steps


def _unquoted_view(text: str) -> str:
    """Return text without quotes and backslashes, as Bash quote removal joins a word."""
    return text.replace("'", "").replace('"', "").replace("\\", "")


def _scalar_event_has_ort_marker(event: Any) -> bool:
    """Return True when a YAML ScalarEvent holds an ORT marker after decoding."""
    bash_text = _bash_view(str(event.value))
    if _has_ort_marker(bash_text):
        return True
    norm_raw, _ = _strip_expansions(bash_text, "")
    norm_view = _unquoted_view(norm_raw)
    if _has_ort_marker(norm_view):
        return True
    if getattr(event, "style", None) in (">", '"', "'"):
        return _has_ort_marker(norm_view.replace(" ", "").replace("\n", ""))
    return False


def _is_forbidden_yaml_event(event: Any, is_map_key: bool) -> bool:
    """Return True for a YAML alias, anchor, or merge-key event."""
    if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None) is not None:
        return True
    if not is_map_key or not isinstance(event, yaml.ScalarEvent):
        return False
    return str(event.value) == "<<" or str(getattr(event, "tag", "")) == "tag:yaml.org,2002:merge"


def _inspect_yaml_event(event: Any, containers: list[int | None]) -> tuple[bool, bool, bool]:
    """Update container stack and return `(is_node, is_forbidden, is_ort_scalar)`."""
    if isinstance(event, (yaml.SequenceEndEvent, yaml.MappingEndEvent)):
        if containers:
            containers.pop()
        return False, False, False
    if not isinstance(event, yaml.NodeEvent):
        return False, False, False
    is_map_key = bool(containers) and containers[-1] == 0
    if containers and containers[-1] is not None:
        containers[-1] ^= 1
    forbidden = _is_forbidden_yaml_event(event, is_map_key)
    ort_scalar = isinstance(event, yaml.ScalarEvent) and _scalar_event_has_ort_marker(event)
    if isinstance(event, yaml.SequenceStartEvent):
        containers.append(None)
    elif isinstance(event, yaml.MappingStartEvent):
        containers.append(0)
    return True, forbidden, ort_scalar


def _scan_yaml_event_stream(stream: Any) -> tuple[int | None, str]:
    """Walk bounded YAML events and report node-cap or ORT anchor/alias/merge findings."""
    containers: list[int | None] = []
    node_count = 0
    first_bad_line: int | None = None
    has_ort = False
    for _ in range(MAX_YAML_EVENT_STEPS):
        event = next(stream, None)
        if event is None:
            if first_bad_line is not None and has_ort:
                return first_bad_line, YAML_ANCHOR_FINDING
            return None, ""
        is_node, forbidden, ort_scalar = _inspect_yaml_event(event, containers)
        if len(containers) > MAX_YAML_DEPTH:
            return int(event.start_mark.line) + 1, YAML_DEPTH_FINDING
        node_count += int(is_node)
        if node_count >= MAX_YAML_NODES:
            return 1, f"workflow YAML exceeds {MAX_YAML_NODES} nodes"
        if forbidden and first_bad_line is None:
            first_bad_line = int(event.start_mark.line) + 1
        has_ort = has_ort or ort_scalar
    return 1, f"workflow YAML exceeds {MAX_YAML_NODES} nodes"


def _check_workflow_yaml_events(text: str) -> tuple[int | None, str]:
    """Parse workflow YAML events and refuse syntax, cap, or ORT anchor/alias/merge errors."""
    try:
        return _scan_yaml_event_stream(iter(yaml.parse(text, Loader=yaml.SafeLoader)))
    except yaml.YAMLError as err:
        return _yaml_error_line(err), YAML_PARSE_FINDING


def _compose_workflow(text: str) -> tuple[Any, int | None, str]:
    """Compose event-checked workflow YAML; a parse error or the recursion limit is a finding."""
    try:
        return yaml.compose(text, Loader=yaml.SafeLoader), None, ""
    except yaml.YAMLError as err:
        return None, _yaml_error_line(err), YAML_PARSE_FINDING
    except RecursionError:
        return None, 1, YAML_DEPTH_FINDING


@lru_cache(maxsize=8)
def _workflow_model(text: str) -> WorkflowModel:
    """Compose workflow YAML iteratively and cache steps and shell defaults."""
    err_line, err_msg = _check_workflow_yaml_events(text)
    if err_line is not None:
        return WorkflowModel((), None, err_line, err_msg)
    root, err_line, err_msg = _compose_workflow(text)
    if err_line is not None:
        return WorkflowModel((), None, err_line, err_msg)
    if root is None or not isinstance(root, yaml.CollectionNode):
        return WorkflowModel((), root)
    lines = text.splitlines()
    steps: list[WorkflowStep] = []
    stack: list[tuple[Any, str]] = [(root, "")]
    seen: set[tuple[int, str]] = {(id(root), "")}
    for _ in range(MAX_YAML_NODES):
        if not stack:
            if isinstance(root, yaml.MappingNode) and bool(root.flow_style):
                root_step = _build_workflow_step(root, lines, 0)
                if root_step is not None:
                    steps.append(root_step)
            return WorkflowModel(tuple(steps), root)
        current, default_shell = stack.pop()
        if isinstance(current, yaml.SequenceNode):
            steps.extend(_sequence_steps(current, lines, default_shell))
        elif isinstance(current, yaml.MappingNode):
            default_shell = _mapping_default_shell(current, default_shell)
        _push_child_collections(current, default_shell, stack, seen)
    return WorkflowModel((), None, 1, f"workflow YAML exceeds {MAX_YAML_NODES} nodes")


def _enclosing_workflow_step(lines: list[str], site_idx: int) -> WorkflowStep | None:
    """Return the innermost YAML WorkflowStep enclosing site_idx, if any."""
    model = _workflow_model("\n".join(lines))
    best: WorkflowStep | None = None
    for step in model.steps[:MAX_YAML_NODES]:
        if not (step.first_line <= site_idx <= step.last_line):
            continue
        rank = (step.last_line - step.first_line, -step.start_index)
        if best is None or rank < (best.last_line - best.first_line, -best.start_index):
            best = step
    return best


def _find_workflow_block(lines: list[str], site_idx: int) -> tuple[int, int]:
    """Find start and end line indices of the innermost YAML step enclosing site_idx."""
    best = _enclosing_workflow_step(lines, site_idx)
    if best is None:
        return site_idx, site_idx
    return best.first_line, best.last_line


def _continues_line(text: str) -> bool:
    """Return True when text ends with an odd number of backslashes."""
    return (len(text) - len(text.rstrip("\\"))) % 2 == 1


def _append_continued_part(parts: list[str], text: str, allow_more: bool) -> bool:
    """Append text without its continuation backslash and return whether it continues."""
    continues = _continues_line(text)
    parts.append(text[:-1] if continues else text)
    return continues and allow_more


def _container_instruction(
    lines: list[str], site_idx: int
) -> tuple[int, int, str | None, str | None]:
    """Return start index, end index, spaced text and fused text for an instruction."""
    start_idx = site_idx
    for j in range(site_idx - 1, max(-1, site_idx - 2 - MAX_COMMAND_LINES), -1):
        stripped = lines[j].strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not _continues_line(stripped):
            break
        start_idx = j

    parts: list[str] = []
    end_idx = start_idx
    for idx in range(start_idx, min(len(lines), start_idx + MAX_COMMAND_LINES)):
        end_idx = idx
        stripped = lines[idx].strip()
        if idx > start_idx and (not stripped or stripped.startswith("#")):
            continue
        if not _append_continued_part(parts, stripped, True):
            return start_idx, end_idx, " ".join(parts), "".join(parts)
    return start_idx, end_idx, None, None


def _find_docker_block(lines: list[str], site_idx: int) -> tuple[int, int]:
    """Find start and end line indices of container instruction and preceding ARGs/ENVs."""
    run_idx, end_idx, _, _ = _container_instruction(lines, site_idx)
    start_idx = run_idx
    for j in range(run_idx - 1, max(-1, run_idx - 1 - MAX_STEP_LINES), -1):
        line = lines[j]
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or re.match(r"^\s*(?:ARG|ENV)\b", line):
            start_idx = j
            continue
        break
    return start_idx, max(site_idx, end_idx)


def find_block_for_site(lines: list[str], site_idx: int, is_workflow: bool) -> tuple[int, int]:
    """Find the (start_idx, end_idx) 0-indexed bounds of the block enclosing site_idx."""
    if is_workflow:
        return _find_workflow_block(lines, site_idx)
    return _find_docker_block(lines, site_idx)


def _check_sha_pin(
    entry: TrackedDownload,
    block_lines: list[str],
    start_idx: int,
    site_line_num: int,
    path: Path,
) -> tuple[str | None, int, list[str]]:
    """Verify sha pin presence and validity in block."""
    sha_val: str | None = None
    sha_line_num: int = site_line_num
    findings: list[str] = []

    for offset, b_line in enumerate(block_lines):
        m = entry.sha_re.search(b_line)
        if m:
            sha_val = m.group(1).strip()
            sha_line_num = start_idx + offset + 1
            break

    if sha_val is None:
        findings.append(
            f"{path}:{site_line_num}: {entry.name}: missing {entry.sha_var} pin in block"
        )
    elif not HEX_RE.match(sha_val):
        findings.append(
            f"{path}:{sha_line_num}: {entry.name}: malformed {entry.sha_var} hex digest: '{sha_val}'"
        )

    return sha_val, sha_line_num, findings


def _check_verification_order(
    entry: TrackedDownload,
    block_lines: list[str],
    start_idx: int,
    site_line_num: int,
    path: Path,
) -> list[str]:
    """Verify sha256sum --check occurs after download and before tar -x."""
    findings: list[str] = []
    check_line_num: int | None = None
    tar_line_num: int | None = None

    for offset, b_line in enumerate(block_lines):
        line_no = start_idx + offset + 1
        if check_line_num is None and SHA_CHECK_RE.search(b_line):
            check_line_num = line_no
        if tar_line_num is None and TAR_EXTRACT_RE.search(b_line):
            tar_line_num = line_no

    if check_line_num is None:
        findings.append(f"{path}:{site_line_num}: {entry.name}: missing sha256sum --check in block")
    elif check_line_num <= site_line_num:
        findings.append(
            f"{path}:{check_line_num}: {entry.name}: sha256sum --check occurs before or at download line {site_line_num}"
        )

    if tar_line_num is not None and check_line_num is not None and tar_line_num <= check_line_num:
        findings.append(
            f"{path}:{tar_line_num}: {entry.name}: tar extraction occurs before sha256sum --check on line {check_line_num}"
        )

    return findings


def _extract_site_metadata(entry: TrackedDownload, block_text: str) -> tuple[str, str]:
    """Extract flavour (cpu/gpu/default) and version from block text."""
    flavour = "default"
    if entry.has_gpu_flavour:
        flavour = "gpu" if GPU_MARKER_RE.search(block_text) else "cpu"

    version_match = entry.version_re.search(block_text)
    if version_match:
        version = version_match.group(1)
    else:
        url_match = re.search(r"/v([0-9.]+)[/.]", block_text)
        version = url_match.group(1) if url_match else "unknown"
    return flavour, version


def _match_tracked_entry(line: str) -> TrackedDownload | None:
    """Return matching TrackedDownload for a line if present."""
    for entry in TRACKED_DOWNLOADS:
        if entry.marker in line:
            return entry
    return None


def _check_pin_entry(pin_file: Path, pkg_name: str, version: str, pin: Any) -> list[str]:
    """Validate a single version entry's sha256 and size."""
    if not isinstance(pin, dict):
        return [f"{pin_file}: malformed pin entry for {pkg_name} {version}"]
    findings: list[str] = []
    sha = pin.get("sha256")
    if not isinstance(sha, str) or not HEX_RE.fullmatch(sha):
        findings.append(f"{pin_file}: malformed sha256 pin for {pkg_name} {version}")
    size = pin.get("size")
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
        findings.append(f"{pin_file}: invalid size pin for {pkg_name} {version}")
    return findings


def _check_package_fields(pin_file: Path, name: str, data: dict[str, Any]) -> list[str]:
    """Check installer metadata for a package."""
    findings = []
    for field in ("source", "header_dir"):
        value = data.get(field)
        if not isinstance(value, str) or not value.strip():
            findings.append(f"{pin_file}: invalid {field} for package {name}")
    libraries = data.get("libraries")
    if (
        not isinstance(libraries, list)
        or not libraries
        or any(not isinstance(item, str) or not item.strip() for item in libraries)
    ):
        findings.append(f"{pin_file}: invalid libraries for package {name}")
    return findings


def _validate_pin_table(pin_file: Path) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Parse and validate ort-nuget-pins.json."""
    raw = json.loads(pin_file.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return {}, [f"{pin_file}: root must be an object"]
    packages = raw.get("packages")
    if "packages" not in raw and "versions" in raw:
        packages = {"cpu": raw}
    if not isinstance(packages, dict) or not packages:
        return {}, [f"{pin_file}: missing packages table"]
    findings: list[str] = []
    legacy = "packages" not in raw
    valid = {}
    for pkg_name, pkg_data in packages.items():
        if not isinstance(pkg_data, dict):
            findings.append(f"{pin_file}: malformed package {pkg_name}")
            continue
        if not legacy:
            findings.extend(_check_package_fields(pin_file, pkg_name, pkg_data))
        versions = pkg_data.get("versions") if isinstance(pkg_data, dict) else None
        if not isinstance(versions, dict) or not versions:
            findings.append(f"{pin_file}: missing versions for package {pkg_name}")
            continue
        valid[pkg_name] = pkg_data
        for version, pin in versions.items():
            findings.extend(_check_pin_entry(pin_file, pkg_name, str(version), pin))
    return valid, findings


def _strip_workflow_comment(line: str) -> str:
    """Return line up to the first unquoted shell or YAML comment."""
    for index, match in enumerate(WORKFLOW_BOUNDARY_RE.finditer(line)):
        if index > MAX_STEP_LINES:
            break
        stop = match["stop"]
        if stop and stop.startswith("#"):
            return line[: match.start()]
    return line


def _has_unprovable_prefix_char(text: str) -> bool:
    """Return True when text contains a quote, backtick, `$`, or backslash."""
    return any(ch in text for ch in UNPROVABLE_COMMENT_PREFIX_CHARS)


def _provable_comment_head(text: str, joined: bool = False) -> str | None:
    """Return comment-stripped head if provable, whole text if no `#`, else None."""
    head = _strip_workflow_comment(text)
    if len(head) == len(text):
        return text
    if joined or _has_unprovable_prefix_char(head):
        return None
    return head


def _check_workflow_comment_boundary(line: str, joined: bool = False) -> tuple[str, str]:
    """Strip a workflow comment and return `(head, finding_or_empty)`."""
    provable_head = _provable_comment_head(line, joined=joined)
    if provable_head is not None:
        return provable_head, ""
    head = _strip_workflow_comment(line)
    decoded_tail, resolved = _percent_decode(line[len(head) :])
    if not resolved:
        return head, PERCENT_ENCODING_FINDING
    tail = decoded_tail.lower()
    if not any(marker in tail for marker in GUARDED_COMMENT_MARKERS):
        return head, ""
    return head, COMMENT_BOUNDARY_FINDING


def _advance_past_continuations(lines: list[str], idx: int, step_end_idx: int) -> int:
    """Return the final physical line index of an over-limit continuation."""
    end_idx = idx
    for pos in range(idx, min(step_end_idx + 1, idx + MAX_STEP_LINES)):
        end_idx = pos
        if not _continues_line(lines[pos]) or pos == step_end_idx:
            break
    return end_idx


def _literal_run_step(lines: list[str], start_idx: int) -> WorkflowStep | None:
    """Return enclosing step or stepless root mapping for a `run: |` lookup."""
    step = _enclosing_workflow_step(lines, start_idx)
    if step is not None:
        return step
    model = _workflow_model("\n".join(lines))
    if not model.steps and isinstance(model.root, yaml.MappingNode):
        return _build_workflow_step(model.root, lines, 0)
    return None


def _literal_base_indent(run_node: Any, lines: list[str], header_line: int) -> int | None:
    """Return the YAML base indentation stripped from a literal `run: |` scalar."""
    val = str(run_node.value)
    if not val:
        return None
    trimmed = val[:-1] if val.endswith("\n") else val
    for off, vl in enumerate(trimmed.split("\n")[:MAX_RUN_LINES]):
        phys_idx = header_line + 1 + off
        if phys_idx < len(lines) and lines[phys_idx].strip():
            return len(lines[phys_idx]) - len(vl)
    return None


def _literal_run_bounds(lines: list[str], start_idx: int) -> tuple[int | None, int | None]:
    """Return `(base_indent, end_line)` when start_idx sits inside a `run: |` scalar."""
    step = _literal_run_step(lines, start_idx)
    span = _run_block_span(step)
    if step is None or span is None or step.run_node.style != "|":
        return None, None
    if not (span[0] < start_idx <= span[1]):
        return None, None
    return _literal_base_indent(step.run_node, lines, span[0]), span[1]


def _strip_line_indent(line: str, base_indent: int | None) -> str:
    """Strip YAML `run: |` base indentation when known, otherwise leading whitespace."""
    return line[base_indent:] if base_indent is not None else line.lstrip()


def _join_workflow_parts(parts: list[str], exact_indent: bool) -> tuple[str, str]:
    """Join continued workflow parts, preserving exact `run: |` spacing when known."""
    fused = "".join(parts)
    return (fused, fused) if exact_indent else (" ".join(parts), fused)


def _workflow_logical_line(
    lines: list[str], start_idx: int, step_end_idx: int
) -> tuple[int, str | None, str | None]:
    """Join backslash-continued workflow lines starting at start_idx."""
    first = lines[start_idx].lstrip()
    if first.startswith("#"):
        return start_idx, first, first
    base_indent, run_end = _literal_run_bounds(lines, start_idx)
    bound_end = run_end if run_end is not None else step_end_idx
    parts: list[str] = []
    simple_prefix = True
    limit = min(bound_end + 1, start_idx + MAX_COMMAND_LINES)
    for idx in range(start_idx, limit):
        raw = _strip_line_indent(lines[idx], base_indent)
        head = _strip_workflow_comment(raw) if simple_prefix else raw
        if len(head) < len(raw) and not _has_unprovable_prefix_char(head):
            parts.append(head)
            spaced, fused = _join_workflow_parts(parts, base_indent is not None)
            return idx, spaced, fused
        simple_prefix = simple_prefix and not _has_unprovable_prefix_char(raw)
        if not _append_continued_part(parts, raw, idx < bound_end):
            spaced, fused = _join_workflow_parts(parts, base_indent is not None)
            return idx, spaced, fused
    return _advance_past_continuations(lines, limit, bound_end), None, None


def _extract_literal_binding(match: re.Match[str] | None, name: str) -> str | None:
    """Return literal binding value when match binds name to an allow-listed literal."""
    if match is None or match.group(1) != name:
        return None
    literal = LITERAL_BINDING_RE.fullmatch(match.group(2))
    return literal.group(2) if literal else None


def _count_run_scalar_sites(
    raw_line: str, stripped: str, run_cont: str, site_re: re.Pattern[str]
) -> tuple[int, str]:
    """Count binding sites in one `run:` block line and track fused continuation prefix."""
    if not stripped:
        return 0, ""
    if stripped.startswith("#") and not run_cont:
        return 0, ""
    head = _provable_comment_head(raw_line, joined=bool(run_cont))
    target = raw_line if head is None else head
    hits = len(site_re.findall(target))
    combined = f"{run_cont}{target.lstrip(' ')}"
    if _continues_line(combined):
        return hits, combined[:-1]
    if run_cont:
        comb_head = _provable_comment_head(combined, joined=True)
        hits += len(site_re.findall(combined if comb_head is None else comb_head))
    return hits, ""


def _step_from_block_lines(block_lines: list[str]) -> WorkflowStep | None:
    """Return the parsed WorkflowStep only when block_lines parses to one step."""
    model = _workflow_model("\n".join(block_lines))
    if model.error_line is not None:
        return None
    if isinstance(model.root, yaml.SequenceNode):
        if bool(model.root.flow_style) or len(model.root.value) != 1 or len(model.steps) != 1:
            return None
        step = model.steps[0]
        return step if step.first_line == 0 and not step.has_flow_style else None
    if isinstance(model.root, yaml.MappingNode):
        if bool(model.root.flow_style) or model.steps:
            return None
        return _build_workflow_step(model.root, block_lines, 0)
    return None


def _scalar_env_literal(key_node: Any, val_node: Any) -> tuple[str | None, int | None]:
    """Validate one single-line scalar `(key_node, val_node)` against LITERAL_VALUE_RE."""
    if not isinstance(val_node, yaml.ScalarNode) or val_node.style not in (None, "'", '"'):
        return None, None
    key_line = int(key_node.start_mark.line)
    val_line = int(val_node.start_mark.line)
    if key_line != int(key_node.end_mark.line) or val_line != int(val_node.end_mark.line):
        return None, None
    raw_val = str(val_node.value)
    if LITERAL_VALUE_RE.fullmatch(raw_val) is None:
        return None, None
    return raw_val, key_line


def _extract_yaml_env_literal(step: WorkflowStep, name: str) -> tuple[str | None, int | None, bool]:
    """Return `(literal, key_line, is_dup_error)` for `name` in `step.env_node`."""
    if "env" in step.duplicate_keys:
        return None, None, True
    if not isinstance(step.env_node, yaml.MappingNode):
        return None, None, False
    matches = [
        (k, v)
        for k, v in step.env_node.value[:MAX_YAML_NODES]
        if isinstance(k, yaml.ScalarNode) and str(k.value) == name
    ]
    if len(matches) > 1:
        return None, None, True
    if not matches:
        return None, None, False
    key_node, val_node = matches[0]
    resolved, key_line = _scalar_env_literal(key_node, val_node)
    return resolved, key_line, False


def _run_block_span(step: WorkflowStep | None) -> tuple[int, int] | None:
    """Return `(header_line, end_line)` for a block `run:` scalar in step, if any."""
    if step is None or not isinstance(step.run_node, yaml.ScalarNode):
        return None
    if step.run_node.style not in ("|", ">"):
        return None
    start_line = int(step.run_node.start_mark.line)
    end_line = int(step.run_node.end_mark.line)
    if int(step.run_node.end_mark.column) == 0 and end_line > start_line:
        end_line -= 1
    return start_line, end_line


def _without_plain_run_comment(step: WorkflowStep, block_lines: list[str]) -> list[str]:
    """Return block_lines with the YAML comment cut from a one-line plain `run` value."""
    idx = step.run_key_line
    if idx is None or not 0 <= idx < len(block_lines):
        return block_lines
    end = _plain_run_comment_column(step, block_lines[idx])
    if end is None:
        return block_lines
    return [*block_lines[:idx], block_lines[idx][:end], *block_lines[idx + 1 :]]


def _count_step_binding_sites(
    block_lines: list[str], site_re: re.Pattern[str], run_span: tuple[int, int] | None
) -> tuple[int, int | None]:
    """Count binding sites across block_lines and return `(count, last_hit_line)`."""
    count = 0
    hit_line: int | None = None
    run_cont = ""
    for line_idx, raw_line in enumerate(block_lines[:MAX_STEP_LINES]):
        stripped = raw_line.lstrip(" ")
        if run_span is not None and run_span[0] < line_idx <= run_span[1]:
            hits, run_cont = _count_run_scalar_sites(raw_line, stripped, run_cont, site_re)
        else:
            run_cont = ""
            if not stripped or stripped.startswith("#"):
                continue
            head = _provable_comment_head(raw_line, joined=False)
            hits = len(site_re.findall(raw_line if head is None else head))
        if hits:
            count += hits
            hit_line = line_idx
    return count, hit_line


def _resolve_workflow_binding(
    block_lines: list[str],
    name: str,
    site_re: re.Pattern[str],
    start_idx: int = 0,
    enclosing_first_line: int = 0,
) -> tuple[str | None, str]:
    """Require name to be bound once as a literal under the step's own env: key."""
    step = _step_from_block_lines(block_lines)
    if step is None or start_idx + step.first_line != enclosing_first_line:
        return None, "ambiguous"
    resolved, env_key_line, is_dup = _extract_yaml_env_literal(step, name)
    if is_dup:
        return None, "ambiguous"
    count_lines = _without_plain_run_comment(step, block_lines)
    count, hit_line = _count_step_binding_sites(count_lines, site_re, _run_block_span(step))
    if count == 0:
        return None, "missing"
    if count != 1 or resolved is None or hit_line != env_key_line:
        return None, "ambiguous"
    return resolved, ""


def _resolve_container_binding(
    block_lines: list[str], name: str, site_re: re.Pattern[str]
) -> tuple[str | None, str]:
    """Count binding sites for name in container ARG/ENV lines and require one literal."""
    count = 0
    resolved: str | None = None
    for raw_line in block_lines[:MAX_STEP_LINES]:
        if raw_line.lstrip().startswith("#"):
            continue
        clean = _strip_workflow_comment(raw_line)
        hits = len(site_re.findall(clean))
        count += hits
        if count == 1 and hits == 1:
            resolved = _extract_literal_binding(CONTAINER_BINDING_RE.fullmatch(clean), name)
    if count == 0:
        return None, "missing"
    if count != 1 or resolved is None:
        return None, "ambiguous"
    return resolved, ""


def _resolve_single_binding(
    block_lines: list[str],
    name: str,
    is_workflow: bool,
    start_idx: int = 0,
    enclosing_first_line: int = 0,
) -> tuple[str | None, str]:
    """Count binding sites for name in block_lines and require one literal binding."""
    if len(block_lines) > MAX_STEP_LINES:
        return None, "step binding limit exceeded"
    escaped = re.escape(name)
    site_re = re.compile(rf"(?:(?<![\w$])(?<!\$\{{){escaped}(?!\w)|(?<=\$\{{){escaped}(?![\w\}}]))")
    if is_workflow:
        return _resolve_workflow_binding(
            block_lines, name, site_re, start_idx, enclosing_first_line
        )
    return _resolve_container_binding(block_lines, name, site_re)


def _parse_helper_flag_pairs(flags_tail: str) -> list[tuple[str, str]] | None:
    """Parse flags_tail end-to-end into (flag, value) pairs, rejecting leftovers."""
    stripped = flags_tail.strip()
    if not stripped or "`" in stripped or "$(" in stripped:
        return None
    pairs: list[tuple[str, str]] = []
    pos = 0
    for _ in range(MAX_HELPER_FLAGS + 1):
        if pos == len(stripped):
            return pairs
        match = CONTAINER_FLAG_PAIR_RE.match(stripped, pos)
        if match is None:
            return None
        pairs.append((match.group(1), match.group(2)))
        pos = match.end()
    return None


def _valid_helper_flag_value(flag: str, value: str) -> bool:
    """Return True when value matches the allow-listed syntax for flag."""
    if flag == "--version":
        return CONTAINER_VERSION_ARG_RE.fullmatch(value) is not None
    if "ORT_VERSION" in value:
        return False
    if flag == "--package":
        return PACKAGE_VALUE_RE.fullmatch(value) is not None
    return CONTAINER_FLAG_VALUE_RE.fullmatch(value) is not None


def _valid_container_helper_flags(flags_tail: str, allow_print_pin: bool = True) -> bool:
    """Return True when every helper flag is known, unique, and has an allowed value."""
    pairs = _parse_helper_flag_pairs(flags_tail)
    if not pairs:
        return False
    seen: set[str] = set()
    for flag, value in pairs[:MAX_HELPER_FLAGS]:
        if flag == "--print-pin" and not allow_print_pin:
            return False
        if flag not in HELPER_FLAGS or flag in seen or not _valid_helper_flag_value(flag, value):
            return False
        seen.add(flag)
    return True


def _has_helper_token(text: str) -> bool:
    """Return True when text names the helper by file path or module name."""
    return "ort_nuget_install.py" in text or HELPER_TOKEN_RE.search(text) is not None


def _parse_container_segment(raw_seg: str, persistent: list[str], calls: list[str]) -> bool:
    """Validate one &&-separated simple command in a container helper instruction."""
    seg = raw_seg.strip()
    if not seg or "&" in seg:
        return False
    if "ort_nuget_install.py" in seg:
        cmd_match = CONTAINER_HELPER_CMD_RE.fullmatch(seg)
        if cmd_match is None or not _valid_container_helper_flags(
            cmd_match.group(1), allow_print_pin=False
        ):
            return False
        override = persistent[-1].split("=", 1)[1] if persistent else None
        tail = cmd_match.group(1)
        if override is not None:
            tail = CONTAINER_HELPER_VERSION_REF_RE.sub(rf"\g<1>{override}", tail)
        calls.append(f"ort_nuget_install.py{tail}")
        return True
    if "ORT_VERSION" in seg:
        if CONTAINER_ORT_ASSIGN_RE.fullmatch(seg) is None:
            return False
        persistent.append(seg)
        return True
    return seg == "ldconfig"


def _parse_container_helper_instruction(command: str, fused: str) -> list[str] | None:
    """Validate canonical container RUN shape and return helper calls with active bindings."""
    token_count = command.count("ort_nuget_install.py")
    if token_count == 0 or fused.count("ort_nuget_install.py") != token_count:
        return None
    run_match = CONTAINER_RUN_RE.fullmatch(command.strip())
    if run_match is None:
        return None
    body = run_match.group(1)
    normalized = CONTAINER_QUOTED_VERSION_RE.sub(
        r"\1\3",
        body.replace('"${ORT_VERSION}"', "$ORT_VERSION")
        .replace('"$ORT_VERSION"', "$ORT_VERSION")
        .replace("${ORT_VERSION}", "$ORT_VERSION"),
    )
    if CONTAINER_FORBIDDEN_RE.search(normalized):
        return None
    raw_segments = body.split("&&", MAX_COMMAND_LINES + 1)
    if len(raw_segments) > MAX_COMMAND_LINES:
        return None
    persistent: list[str] = []
    calls: list[str] = []
    for raw_seg in raw_segments[:MAX_COMMAND_LINES]:
        if not _parse_container_segment(raw_seg, persistent, calls):
            return None
    return calls if len(calls) == token_count else None


def _container_helper_calls(lines: list[str], site_idx: int) -> list[str] | None:
    """Extract allow-listed helper calls in a container instruction whose token is on site_idx.

    Canonical grammar for a container instruction holding ort_nuget_install.py:
    - RUN <cmd> (no RUN flags, no exec form RUN [, no heredoc <<), joined across <= 256 lines
    - <cmd> splits on && only (<= 256 simple commands); refuses ;, ||, |, &, (, ), `, $(,
      { or } outside ${ORT_VERSION}, eval, sh -c, bash -c, env , and quotes outside
      "${ORT_VERSION}", "$ORT_VERSION", or a matched quote pair around a numeric --version literal
    - every simple command is the helper call, an ORT_VERSION assignment, or ldconfig;
      the module invocation scripts.ci.ort_nuget_install is detected as a helper token
      and refused, and --print-pin is not accepted in a container instruction
    - helper simple command matches fullmatch:
      python3 [/build/vmaf/]scripts/ci/ort_nuget_install.py <flags>
      (/build/vmaf/ allowed for dev/Containerfile:745), with flags from ort_nuget_install.py
      (--package, --version, --prefix, --pkgconfig-dir, --cache-dir), each at
      most once, and --version in {<literal>, "<literal>", '<literal>', $ORT_VERSION,
      ${ORT_VERSION}, "${ORT_VERSION}", "$ORT_VERSION"}
    - non-helper simple command naming ORT_VERSION matches fullmatch:
      [export ]ORT_VERSION=<literal>
    - any non-canonical instruction is refused once with CONTAINER_SHAPE_FINDING
    """
    run_idx, _, command, fused = _container_instruction(lines, site_idx)
    if command is None or fused is None:
        return None
    prior = sum(
        lines[j].count("ort_nuget_install.py")
        for j in range(run_idx, min(site_idx, run_idx + MAX_COMMAND_LINES))
        if not lines[j].lstrip().startswith("#")
    )
    calls = _parse_container_helper_instruction(command, fused)
    if calls is None:
        return None if prior == 0 else []
    count = lines[site_idx].count("ort_nuget_install.py")
    selected = calls[prior : prior + count]
    return selected if len(selected) == count else None


def _workflow_helper_calls(command: str) -> list[str] | None:
    """Extract shell commands in a logical workflow line that invoke ort_nuget_install.py."""
    calls: list[str] = []
    start = 0
    for index, match in enumerate(WORKFLOW_BOUNDARY_RE.finditer(command)):
        if index == MAX_STEP_LINES:
            return None
        if match["stop"] is None:
            continue
        if "ort_nuget_install.py" in command[start : match.start()]:
            calls.append(command[start : match.start()])
        if match["stop"].startswith("#"):
            break
        start = match.end()
    return calls


def _helper_command(
    lines: list[str],
    site_idx: int,
    end_idx: int,
    is_workflow: bool = True,
    command: str | None = None,
) -> list[str] | None:
    """Collect shell helper call(s) at site_idx, rejecting excessively long continuations."""
    if not is_workflow:
        return _container_helper_calls(lines, site_idx)
    if command is None:
        _, command, _ = _workflow_logical_line(lines, site_idx, end_idx)
    if command is None:
        return None
    return _workflow_helper_calls(command)


def _unquote_matched_literal(value: str) -> str:
    """Strip one matched outer single or double quote pair from value, if present."""
    if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _workflow_enclosing_first_line(lines: list[str], site_idx: int, start_idx: int) -> int:
    """Return enclosing step `first_line`, or `start_idx` for a stepless root mapping."""
    enclosing = _enclosing_workflow_step(lines, site_idx)
    return enclosing.first_line if enclosing is not None else start_idx


def _resolve_helper_version(
    block_lines: list[str],
    raw_version: str | None,
    is_workflow: bool,
    start_idx: int = 0,
    enclosing_first_line: int = 0,
) -> tuple[str | None, str]:
    """Resolve the literal or single-site bound ORT_VERSION for a helper call."""
    if raw_version is None:
        return None, ""
    if raw_version not in (
        "$ORT_VERSION",
        "${ORT_VERSION}",
        '"$ORT_VERSION"',
        '"${ORT_VERSION}"',
    ):
        return _unquote_matched_literal(raw_version), ""
    version, err = _resolve_single_binding(
        block_lines, "ORT_VERSION", is_workflow, start_idx, enclosing_first_line
    )
    if err == "step binding limit exceeded":
        return None, err
    if err == "ambiguous":
        return None, "ambiguous ORT_VERSION in step"
    return version, ""


def _check_helper_call(
    block_lines: list[str],
    call_text: str,
    packages: dict[str, dict[str, Any]],
    is_workflow: bool,
    start_idx: int = 0,
    enclosing_first_line: int = 0,
) -> str:
    """Verify the package and version of a single helper invocation."""
    _, sep, tail = call_text.partition("ort_nuget_install.py")
    if not sep or not _valid_container_helper_flags(tail, allow_print_pin=is_workflow):
        return "invalid ort_nuget_install.py arguments in step"
    pairs = dict(_parse_helper_flag_pairs(tail) or ())
    pkg_name = pairs.get("--package", "cpu").strip("\"'")
    version, message = _resolve_helper_version(
        block_lines, pairs.get("--version"), is_workflow, start_idx, enclosing_first_line
    )
    if message:
        return message
    if pkg_name not in packages:
        return f"unknown ONNX Runtime package '{pkg_name}' in step"
    if version is None:
        return "missing ORT_VERSION in step calling ort_nuget_install.py"
    if version not in packages[pkg_name].get("versions", {}):
        return f"unpinned ORT_VERSION '{version}' for package '{pkg_name}'"
    return ""


def _check_helper_step(
    lines: list[str],
    site_idx: int,
    path: Path,
    packages: dict[str, dict[str, Any]],
    is_workflow: bool,
    command: str | None = None,
) -> list[str]:
    """Verify helper invocation(s) whose token is on site_idx."""
    start_idx, end_idx = find_block_for_site(lines, site_idx, is_workflow)
    calls = _helper_command(lines, site_idx, end_idx, is_workflow, command)
    line_no = site_idx + 1
    if calls is None:
        msg = (
            "helper command continuation exceeds limit" if is_workflow else CONTAINER_SHAPE_FINDING
        )
        return [f"{path}:{line_no}: {msg}"]
    enclosing_first = 0
    if is_workflow:
        block_lines = lines[start_idx : end_idx + 1]
        enclosing_first = _workflow_enclosing_first_line(lines, site_idx, start_idx)
    else:
        run_idx = _container_instruction(lines, site_idx)[0]
        block_lines = lines[start_idx:run_idx]
    findings: list[str] = []
    for call_text in calls[:MAX_STEP_LINES]:
        message = _check_helper_call(
            block_lines, call_text, packages, is_workflow, start_idx, enclosing_first
        )
        if message:
            findings.append(f"{path}:{line_no}: {message}")
    return findings


def _nuget_binding_problem(
    segments: list[str],
    block_lines: list[str],
    is_workflow: bool,
    start_idx: int = 0,
    enclosing_first_line: int = 0,
) -> str:
    """Require each dynamic NuGet package segment to resolve to one unrelated literal ID."""
    if len(block_lines) > MAX_STEP_LINES:
        return "step binding limit exceeded"
    var_re = re.compile(r"\$(?:([A-Za-z_][A-Za-z0-9_]*)|\{([A-Za-z_][A-Za-z0-9_]*)\})")
    invalid = False
    names: list[str] = []
    for seg in segments[:MAX_COMMAND_LINES]:
        refs = var_re.findall(seg)
        names.extend(g1 or g2 for g1, g2 in refs[:MAX_COMMAND_LINES])
        invalid = invalid or len(refs) != 1 or bool(var_re.sub("", seg))
    for name in names[:MAX_COMMAND_LINES]:
        value, err = _resolve_single_binding(
            block_lines, name, is_workflow, start_idx, enclosing_first_line
        )
        if value is not None and ORT_PACKAGE_RE.fullmatch(value):
            return "ONNX Runtime download must use helper"
        if err or value is None or STATIC_NUGET_ID_RE.fullmatch(value) is None:
            invalid = True
    return "NuGet download with unresolved package" if invalid else ""


def _nuget_path_has_dot_segment(raw_path: str) -> bool:
    """Return True when a NuGet URL path contains a `.` or `..` segment."""
    clean_path = raw_path.split("?", 1)[0].split("#", 1)[0]
    segments = clean_path.split("/", MAX_COMMAND_LINES + 1)
    if len(segments) > MAX_COMMAND_LINES:
        return True
    return any(
        seg.replace('"', "").replace("'", "") in (".", "..") for seg in segments[:MAX_COMMAND_LINES]
    )


def _nuget_url_paths(text: str) -> list[str] | None:
    """Return the paths of URLs whose host is nuget.org or a subdomain; None past the limit."""
    paths: list[str] = []
    for index, match in enumerate(URL_AUTHORITY_RE.finditer(text)):
        if index >= MAX_RUN_TOKENS or len(paths) > MAX_COMMAND_LINES:
            return None
        host = match[1].lower().rstrip(".")
        if host == "nuget.org" or host.endswith(".nuget.org"):
            paths.append(match[2])
    return paths if len(paths) <= MAX_COMMAND_LINES else None


def _nuget_package_id(url_path: str) -> str | None:
    """Return the package segment after a NuGet download prefix in url_path, else None."""
    lower = url_path.lower()
    for prefix in NUGET_PACKAGE_PREFIXES:
        if lower.startswith(prefix):
            return url_path[len(prefix) :].split("?", 1)[0].split("#", 1)[0].split("/", 1)[0]
    return None


def _extract_nuget_packages(text: str) -> tuple[list[str] | None, str]:
    """Validate NuGet-host URL paths on unquoted text and return dynamic package IDs or an error."""
    paths = _nuget_url_paths(text)
    if paths is None:
        return None, "NuGet address limit exceeded"
    if any(_nuget_path_has_dot_segment(url[1:]) for url in paths[:MAX_COMMAND_LINES]):
        return None, "NuGet download with unresolved package"
    found = [_nuget_package_id(url) for url in paths[:MAX_COMMAND_LINES]]
    packages = [pkg for pkg in found[:MAX_COMMAND_LINES] if pkg is not None]
    dynamic = [
        pkg for pkg in packages[:MAX_COMMAND_LINES] if STATIC_NUGET_ID_RE.fullmatch(pkg) is None
    ]
    return dynamic, ""


def _check_nuget_download(
    lines: list[str], idx: int, path: Path, line: str, is_workflow: bool
) -> list[str]:
    """Reject direct runtime downloads and unresolved NuGet package variables."""
    decoded, resolved = _percent_decode(line)
    if not resolved:
        return [f"{path}:{idx + 1}: {PERCENT_ENCODING_FINDING}"]
    unquoted = _unquoted_view(decoded)
    lower = unquoted.lower()
    if "curl " not in lower and "wget " not in lower and "https://" not in lower:
        return []
    if ORT_PACKAGE_RE.search(unquoted):
        return [f"{path}:{idx + 1}: ONNX Runtime download must use helper"]
    dynamic, addr_error = _extract_nuget_packages(unquoted)
    if addr_error:
        return [f"{path}:{idx + 1}: {addr_error}"]
    if not dynamic:
        return []
    start_idx, end_idx = find_block_for_site(lines, idx, is_workflow)
    block_lines = lines[start_idx : end_idx + 1]
    enclosing_first = _workflow_enclosing_first_line(lines, idx, start_idx) if is_workflow else 0
    problem = _nuget_binding_problem(dynamic, block_lines, is_workflow, start_idx, enclosing_first)
    return [f"{path}:{idx + 1}: {problem}"] if problem else []


def _scan_source_markers(
    lines: list[str], idx: int, path: Path, text: str, is_workflow: bool
) -> list[str]:
    """Check release tarball markers and direct NuGet downloads on text."""
    decoded, resolved = _percent_decode(text)
    if not resolved:
        return [f"{path}:{idx + 1}: {PERCENT_ENCODING_FINDING}"]
    findings: list[str] = []
    if "onnxruntime/releases/download" in decoded.lower():
        findings.append(f"{path}:{idx + 1}: old ONNX Runtime release source forbidden")
    findings.extend(_check_nuget_download(lines, idx, path, text, is_workflow))
    return findings


def _scan_workflow_candidate(
    lines: list[str],
    idx: int,
    path: Path,
    packages: dict[str, dict[str, Any]] | None,
    candidate: str,
    joined: bool = False,
) -> list[str]:
    """Check one joined workflow candidate (spaced or fused) for ORT source rules."""
    if candidate.lstrip().startswith("#"):
        return []
    clean, boundary_finding = _check_workflow_comment_boundary(candidate, joined=joined)
    if boundary_finding:
        return [f"{path}:{idx + 1}: {boundary_finding}"]
    findings = _scan_source_markers(lines, idx, path, clean, True)
    if "ort_nuget_install.py" in clean and packages is not None:
        findings.extend(_check_helper_step(lines, idx, path, packages, True, clean))
    return findings


def _plain_run_comment_column(step: WorkflowStep, line: str) -> int | None:
    """Return where a one-line plain `run` value on line ends when a YAML comment follows it."""
    node = step.run_node
    if step.has_flow_style or not _valid_ort_run_style(step, node) or node.style is not None:
        return None
    start, end = int(node.start_mark.column), int(node.end_mark.column)
    if line[start:end] != str(node.value) or not line[end:].lstrip().startswith("#"):
        return None
    return end


def _plain_run_value(lines: list[str], idx: int) -> str | None:
    """Return the parsed one-line plain `run` value when line idx holds it and a YAML comment."""
    step = _enclosing_workflow_step(lines, idx)
    if step is None or step.run_key_line != idx:
        return None
    if _plain_run_comment_column(step, lines[idx]) is None:
        return None
    return str(step.run_node.value)


def _scan_workflow_line(
    lines: list[str],
    idx: int,
    path: Path,
    packages: dict[str, dict[str, Any]] | None,
) -> tuple[int, list[str]]:
    """Join continuations from idx and check workflow ONNX Runtime rules once."""
    line = lines[idx]
    if line.lstrip().startswith("#"):
        return idx, []
    plain_value = _plain_run_value(lines, idx) if "#" in line else None
    if plain_value is not None:
        return idx, _scan_workflow_candidate(lines, idx, path, packages, plain_value)
    if not _continues_line(line):
        return idx, _scan_workflow_candidate(lines, idx, path, packages, line, joined=False)
    _, step_end_idx = _find_workflow_block(lines, idx)
    end_idx, spaced, fused = _workflow_logical_line(lines, idx, step_end_idx)
    if spaced is None or fused is None:
        return end_idx, [f"{path}:{idx + 1}: helper command continuation exceeds limit"]
    findings = _scan_workflow_candidate(lines, idx, path, packages, spaced, joined=True)
    if fused != spaced:
        findings.extend(_scan_workflow_candidate(lines, idx, path, packages, fused, joined=True))
    return end_idx, list(dict.fromkeys(findings))


def _scan_container_markers(
    lines: list[str], idx: int, path: Path, command: str, fused: str
) -> list[str]:
    """Scan container instruction candidates for source markers, deduplicating findings."""
    findings = _scan_source_markers(lines, idx, path, command, False)
    if fused == command:
        return findings
    findings.extend(_scan_source_markers(lines, idx, path, fused, False))
    return list(dict.fromkeys(findings))


def _scan_container_line(
    lines: list[str], idx: int, path: Path, packages: dict[str, dict[str, Any]] | None
) -> list[str]:
    """Check container instructions, including continued RUN and ADD commands."""
    line = lines[idx]
    if not line.strip() or line.lstrip().startswith("#"):
        return []
    start_idx, _, command, fused = _container_instruction(lines, idx)
    if command is None or fused is None:
        if idx == start_idx:
            return [f"{path}:{idx + 1}: container command continuation exceeds limit"]
        return []
    findings: list[str] = []
    if idx == start_idx:
        findings = _scan_container_markers(lines, idx, path, command, fused)
        if _has_helper_token(fused) and not _has_helper_token(command):
            findings.append(f"{path}:{idx + 1}: {CONTAINER_SHAPE_FINDING}")
    if _has_helper_token(line) and packages is not None:
        findings.extend(_check_helper_step(lines, idx, path, packages, False))
    return findings


def _bash_view(run_text: str) -> str:
    """Return run_text with unescaped backslash-newline continuations joined."""
    raw_lines = run_text.split("\n")
    if len(raw_lines) > MAX_RUN_LINES:
        return run_text
    parts: list[str] = []
    buf: list[str] = []
    for idx, line in enumerate(raw_lines[:MAX_RUN_LINES]):
        if idx < len(raw_lines) - 1 and _continues_line(line):
            buf.append(line[:-1])
            continue
        buf.append(line)
        parts.append("".join(buf))
        buf = []
    return "\n".join(parts)


def _strip_expansions(text: str, replacement: str) -> tuple[str, bool]:
    """Repeatedly replace `${...}`, `$(...)`, and backtick spans until stable."""
    current = text
    for _ in range(MAX_EXPANSION_DEPTH):
        updated = EXPANSION_SPAN_RE.sub(replacement, current)
        if updated == current:
            return current, True
        current = updated
    return current, False


def _has_ort_marker(text: str) -> bool:
    """Return True when decoded text contains a guarded marker or ORT_VERSION."""
    decoded, resolved = _percent_decode(text)
    if not resolved:
        return True
    if "ORT_VERSION" in decoded:
        return True
    lower = decoded.lower()
    return any(marker in lower for marker in GUARDED_COMMENT_MARKERS)


def _has_split_marker(normalized_view: str, spaced_view: str, stable: bool) -> bool:
    """Return True when quote/backslash/expansion stripping synthesizes an ORT marker."""
    if not stable:
        return True
    norm_dec, norm_ok = _percent_decode(normalized_view)
    spaced_dec, spaced_ok = _percent_decode(spaced_view)
    if not norm_ok:
        return spaced_ok
    if not spaced_ok:
        return False
    if norm_dec.count("ORT_VERSION") > spaced_dec.count("ORT_VERSION"):
        return True
    norm_lower = norm_dec.lower()
    spaced_lower = spaced_dec.lower()
    return any(
        norm_lower.count(marker) > spaced_lower.count(marker) for marker in GUARDED_COMMENT_MARKERS
    )


def _inner_expansion_work(token: str) -> tuple[str, bool] | None:
    """Return inner `(text, allow_comment)` for a shell substitution token, if any."""
    if token.startswith("$(") and token.endswith(")"):
        return token[2:-1], True
    if token.startswith("${") and token.endswith("}"):
        return token[2:-1], False
    if token.startswith("`") and token.endswith("`") and len(token) > 1:
        return token[1:-1], True
    return None


def _enqueue_token_expansions(token: str, stack: list[tuple[str, bool]]) -> None:
    """Push inner substitution bodies from a matched shell token onto stack."""
    inner = _inner_expansion_work(token)
    if inner is not None:
        stack.append(inner)
        return
    if token.startswith('"'):
        for idx, sub in enumerate(EXPANSION_SPAN_RE.finditer(token[1:-1])):
            if idx == MAX_RUN_TOKENS:
                break
            sub_inner = _inner_expansion_work(sub.group(0))
            if sub_inner is not None:
                stack.append(sub_inner)


def _is_open_ansi_quote(segment: str, start: int, token: str) -> bool:
    """Return True when `$'...'` ends with an odd number of backslashes before `'`."""
    return (
        token.startswith("'")
        and start > 0
        and segment[start - 1] == "$"
        and _continues_line(token[:-1])
    )


def _segment_tokens_closed(
    segment: str, allow_comment: bool, stack: list[tuple[str, bool]]
) -> bool:
    """Verify one shell segment has no unclosed token or heredoc using WORKFLOW_BOUNDARY_RE."""
    prev_end = 0
    for idx, match in enumerate(WORKFLOW_BOUNDARY_RE.finditer(segment)):
        if idx == MAX_RUN_TOKENS:
            return False
        gap = segment[prev_end : match.start()]
        if UNCLOSED_SHELL_GAP_RE.search(gap) is not None:
            return False
        token = match.group(0)
        if _is_open_ansi_quote(segment, match.start(), token):
            return False
        stop = match["stop"]
        if stop is not None and stop.startswith("#"):
            return allow_comment or UNCLOSED_SHELL_GAP_RE.search(stop) is None
        _enqueue_token_expansions(token, stack)
        prev_end = match.end()
    return True


def _is_lexically_closed_line(line: str) -> bool:
    """Return True when logical shell line closes all quotes/expansions and has no heredoc."""
    stack: list[tuple[str, bool]] = [(line, True)]
    for _ in range(MAX_EXPANSION_DEPTH):
        if not stack:
            return True
        segment, allow_comment = stack.pop()
        if not _segment_tokens_closed(segment, allow_comment, stack):
            return False
    return not stack


def _run_logical_lines(run_node: Any) -> list[tuple[int, str]] | None:
    """Split a literal-block or single-line plain `run` scalar into `(line_no, text)` pairs."""
    run_text = str(run_node.value)
    if not run_text:
        return []
    trimmed = run_text[:-1] if run_text.endswith("\n") else run_text
    raw_lines = trimmed.split("\n")
    if len(raw_lines) > MAX_RUN_LINES:
        return None
    base_line = int(run_node.start_mark.line) + (2 if run_node.style == "|" else 1)
    logical: list[tuple[int, str]] = []
    buf: list[str] = []
    start_line = base_line
    for idx, raw in enumerate(raw_lines[:MAX_RUN_LINES]):
        if not buf:
            start_line = base_line + idx
        if idx < len(raw_lines) - 1 and _continues_line(raw):
            buf.append(raw[:-1])
            continue
        buf.append(raw)
        logical.append((start_line, "".join(buf)))
        buf = []
    return logical


def _ort_run_views(step: WorkflowStep) -> tuple[int, Any, str, str, bool] | None:
    """Return `(key_line, run_node, norm_view, spaced_view, stable)` when step touches ORT."""
    for key_line, run_node in step.run_nodes[:MAX_YAML_NODES]:
        if not isinstance(run_node, yaml.ScalarNode):
            continue
        bash_text = _bash_view(str(run_node.value))
        norm_raw, norm_ok = _strip_expansions(bash_text, "")
        norm_view = _unquoted_view(norm_raw)
        spaced_view, spaced_ok = _strip_expansions(bash_text, " ")
        if _has_ort_marker(bash_text) or _has_ort_marker(norm_view):
            return key_line, run_node, norm_view, spaced_view, norm_ok and spaced_ok
    return None


def _valid_ort_run_style(step: WorkflowStep, run_node: Any) -> bool:
    """Return True when step uses a single literal-block or one-line plain `run` scalar."""
    if "run" in step.duplicate_keys or not isinstance(run_node, yaml.ScalarNode):
        return False
    if step.run_key_line is None or int(run_node.start_mark.line) != step.run_key_line:
        return False
    if run_node.style == "|":
        return True
    return run_node.style is None and int(run_node.start_mark.line) == int(run_node.end_mark.line)


def _valid_ort_shell(step: WorkflowStep) -> bool:
    """Return True when the effective shell is bash: step `shell`, else job, else workflow default."""
    if step.default_shell == "dup" or "shell" in step.duplicate_keys:
        return False
    if step.shell_node is None:
        return step.default_shell != "other"
    return _is_bash_scalar(step.shell_node)


def _first_unclosed_line(run_node: Any, fallback_line: int) -> int | None:
    """Return the 1-based physical start line of the first unclosed logical shell line."""
    logical_lines = _run_logical_lines(run_node)
    if logical_lines is None:
        return fallback_line
    for line_no, logical in logical_lines[:MAX_RUN_LINES]:
        if not _is_lexically_closed_line(logical):
            return line_no
    return None


def _ort_step_finding(step: WorkflowStep, path: Path) -> str | None:
    """Validate ONNX Runtime step allow-list rules in order, returning first finding."""
    views = _ort_run_views(step)
    if views is None:
        return None
    key_line, run_node, norm_view, spaced_view, stable = views
    run_line = key_line + 1
    if step.has_flow_style:
        return f"{path}:{run_line}: {FLOW_STEP_FINDING}"
    if not _valid_ort_run_style(step, run_node):
        return f"{path}:{run_line}: {RUN_STYLE_FINDING}"
    if not _valid_ort_shell(step):
        return f"{path}:{run_line}: {SHELL_FINDING}"
    bad_line = _first_unclosed_line(run_node, run_line)
    if bad_line is not None:
        return f"{path}:{bad_line}: {SHELL_LINE_FINDING}"
    return (
        f"{path}:{run_line}: {MARKER_SPLIT_FINDING}"
        if _has_split_marker(norm_view, spaced_view, stable)
        else None
    )


def _blocked_ort_steps(model: WorkflowModel, path: Path) -> dict[int, tuple[int, str]]:
    """Map `step.first_line` to `(step.last_line, finding)` for rejected ORT steps."""
    blocked: dict[int, tuple[int, str]] = {}
    for step in model.steps[:MAX_YAML_NODES]:
        finding = _ort_step_finding(step, path)
        if finding is None:
            continue
        existing = blocked.get(step.first_line)
        if existing is None:
            blocked[step.first_line] = (step.last_line, finding)
        else:
            blocked[step.first_line] = (max(existing[0], step.last_line), existing[1])
    return blocked


def _check_tracked_tarball_line(
    lines: list[str],
    idx: int,
    path: Path,
    is_workflow: bool,
) -> tuple[list[str], tuple[str, str, str, str, Path, int] | None]:
    """Validate non-ORT tracked tarball pins and verification order on `lines[idx]`."""
    entry = _match_tracked_entry(lines[idx])
    if entry is None or entry.name == "ONNX Runtime":
        return [], None
    site_line_num = idx + 1
    start_idx, end_idx = find_block_for_site(lines, idx, is_workflow)
    block_lines = lines[start_idx : end_idx + 1]
    sha_val, sha_line_num, sha_findings = _check_sha_pin(
        entry, block_lines, start_idx, site_line_num, path
    )
    findings = [
        *sha_findings,
        *_check_verification_order(entry, block_lines, start_idx, site_line_num, path),
    ]
    flavour, version = _extract_site_metadata(entry, "\n".join(block_lines))
    record = (
        (entry.name, flavour, version, sha_val, path, sha_line_num)
        if sha_val and HEX_RE.match(sha_val)
        else None
    )
    return findings, record


def _prepare_workflow_scan(
    content: str, path: Path, is_workflow: bool
) -> tuple[dict[int, tuple[int, str]], list[str] | None]:
    """Parse workflow YAML and collect rejected ORT step spans, or return error finding."""
    if not is_workflow:
        return {}, None
    model = _workflow_model(content)
    if model.error_line is not None:
        return {}, [f"{path}:{model.error_line}: {model.error_message}"]
    return _blocked_ort_steps(model, path), None


def scan_file(
    path: Path,
    packages: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[str], list[tuple[str, str, str, str, Path, int]]]:
    """Scan a file for tracked tarball download sites."""
    try:
        content = path.read_text(encoding="utf-8")
    except OSError as err:
        raise OSError(f"Cannot read {path}: {err}") from err

    lines = content.splitlines()
    if len(lines) > MAX_RUN_LINES:
        return [f"{path}:1: file exceeds {MAX_RUN_LINES} lines"], []
    is_workflow = path.suffix in (".yml", ".yaml")
    blocked_steps, parse_findings = _prepare_workflow_scan(content, path, is_workflow)
    if parse_findings is not None:
        return parse_findings, []

    findings: list[str] = []
    site_records: list[tuple[str, str, str, str, Path, int]] = []
    workflow_skip_until = -1
    blocked_until = -1

    for i in range(min(len(lines), MAX_RUN_LINES)):
        if is_workflow:
            if i in blocked_steps and i > blocked_until:
                blocked_until, blocked_finding = blocked_steps[i]
                findings.append(blocked_finding)
            if i <= blocked_until:
                continue
            if i > workflow_skip_until:
                workflow_skip_until, step_findings = _scan_workflow_line(lines, i, path, packages)
                findings.extend(step_findings)
        else:
            findings.extend(_scan_container_line(lines, i, path, packages))
        tar_findings, record = _check_tracked_tarball_line(lines, i, path, is_workflow)
        findings.extend(tar_findings)
        if record is not None:
            site_records.append(record)

    return findings, site_records


def _find_target_files(repo_root: Path) -> list[Path]:
    """Find all candidate files under repo_root."""
    patterns = [
        ".github/workflows/*.yml",
        ".github/workflows/*.yaml",
        "Dockerfile*",
        "Containerfile*",
        "**/Dockerfile*",
        "**/Containerfile*",
    ]
    target_files: list[Path] = []
    for pat in patterns:
        for path in sorted(repo_root.glob(pat)):
            if path.is_file():
                target_files.append(path)
    return sorted(set(target_files))


def _load_pins_for_check(
    root: Path | None, files: list[Path] | None
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Resolve and validate the ONNX Runtime NuGet pin file."""
    base = root if root is not None else DEFAULT_ROOT
    pin_file = base / "scripts/ci/ort-nuget-pins.json"
    if not pin_file.exists() and files is not None:
        pin_file = DEFAULT_ROOT / "scripts/ci/ort-nuget-pins.json"
    packages, pin_findings = _validate_pin_table(pin_file)
    return packages, pin_findings


def _resolve_target_files(root: Path | None, files: list[Path] | None) -> list[Path]:
    """Return explicit target files or discover candidate files under root."""
    if files:
        return files
    return _find_target_files(root if root else DEFAULT_ROOT)


def _scan_target_files(
    target_files: list[Path],
    packages: dict[str, dict[str, Any]],
) -> tuple[list[str], list[tuple[str, str, str, str, Path, int]]]:
    """Scan candidate files other than the NuGet pin table."""
    all_findings: list[str] = []
    all_sites: list[tuple[str, str, str, str, Path, int]] = []
    for path in target_files:
        if path.name == "ort-nuget-pins.json":
            continue
        findings, sites = scan_file(path, packages=packages)
        all_findings.extend(findings)
        all_sites.extend(sites)
    return all_findings, all_sites


def _check_cross_site_digests(
    all_sites: list[tuple[str, str, str, str, Path, int]],
) -> list[str]:
    """Report conflicting SHA-256 digests across sites sharing (name, flavour, version)."""
    findings: list[str] = []
    known_pairs: dict[tuple[str, str, str], tuple[str, Path, int]] = {}
    for entry_name, flavour, version, sha_val, path, line_no in all_sites:
        key = (entry_name, flavour, version)
        if key not in known_pairs:
            known_pairs[key] = (sha_val, path, line_no)
            continue
        orig_sha, orig_path, orig_line = known_pairs[key]
        if orig_sha != sha_val:
            findings.append(
                f"{path}:{line_no}: {entry_name}: conflicting sha256 for ({flavour}, {version}): "
                f"'{sha_val}' vs '{orig_sha}' at {orig_path}:{orig_line}"
            )
    return findings


def check_tarball_pins(
    root: Path | None = None,
    files: list[Path] | None = None,
) -> tuple[int, list[str]]:
    """Scan candidate files for tracked download verification."""
    target_files = _resolve_target_files(root, files)
    try:
        packages, pin_findings = _load_pins_for_check(root, files)
    except (OSError, ValueError, KeyError, TypeError) as err:
        return EXIT_ERROR, [f"check_ort_tarball_pins: error: {err}"]

    all_findings = list(pin_findings)
    try:
        scan_findings, all_sites = _scan_target_files(target_files, packages)
    except OSError as err:
        return EXIT_ERROR, [f"check_ort_tarball_pins: error: {err}"]

    all_findings.extend(scan_findings)
    all_findings.extend(_check_cross_site_digests(all_sites))
    if all_findings:
        return EXIT_FINDINGS, all_findings
    return EXIT_SUCCESS, []


check_ort_pins = check_tarball_pins


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Verify SHA-256 verification on all tracked release tarball downloads (ADR-3334, ADR-3336)."
    )
    parser.add_argument("--root", type=Path, default=None, help="Root directory to scan from.")
    parser.add_argument("files", nargs="*", type=Path, help="Specific files to scan.")
    args = parser.parse_args()

    files = [f.resolve() for f in args.files] if args.files else None
    root = args.root.resolve() if args.root else None

    if root and not root.is_dir():
        print(f"check_ort_tarball_pins: error: root directory not found: {root}", file=sys.stderr)
        return EXIT_ERROR

    if files:
        for f in files:
            if not f.exists():
                print(f"check_ort_tarball_pins: error: file not found: {f}", file=sys.stderr)
                return EXIT_ERROR

    code, findings = check_tarball_pins(root=root, files=files)
    if code == EXIT_ERROR:
        for err in findings:
            print(err, file=sys.stderr)
        return EXIT_ERROR

    if code == EXIT_FINDINGS:
        for finding in findings:
            print(finding)
        return EXIT_FINDINGS

    return EXIT_SUCCESS


if __name__ == "__main__":
    sys.exit(main())
