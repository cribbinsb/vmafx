#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Files hashed or compared byte for byte check out with LF everywhere.

`* text=auto` in .gitattributes checks a text file out with core.eol, whose
default is the platform's line ending. On Windows that gave CRLF even with
core.autocrlf=false, and the pinned praetorctl reads these files as raw bytes:
the archetype digest no longer matched .standards.lock and compile-context
found CLAUDE.md out of sync with AGENTS.md
(T-WINDOWS-CRLF-PRAETOR-HASHED-FILES-2026-10-06). The test checks each file out
the way a Windows host does (core.eol=crlf) and requires the bytes of the
commit, so it fails for any such file without an `eol=lf` rule.

The VMAFx model files are the second group: the build embeds each built-in
model byte for byte (`xxd -i` in core/src/meson.build) and vmafx_model_hash()
is the SHA-256 of the bytes as loaded (docs/api/vmafx/index.md), so a CRLF checkout gave every
Windows build and every model file loaded there another hash
(T-WINDOWS-CRLF-MODEL-HASH-2026-10-08).

Files sourced by a POSIX shell without a `*.sh` extension are the third group:
every lefthook hook shim sources `.config/lefthook/hook-args.rc` with `/bin/sh`,
where a trailing carriage return breaks `export` and leaves `\r` on the
forwarded message path.

Workflow files are pinned to LF as well: the pinned engine refuses one above
its byte bound, and CRLF would add a byte per line. The last group measures
each workflow as a Windows host checks it out.
"""

from __future__ import annotations

import hashlib
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import yaml  # type: ignore[import-untyped]  # hook environments omit PyYAML stubs

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from scripts.lib.safe_subprocess import BinaryCommandResult, TextCommandResult
from scripts.lib.safe_subprocess import run as run_command

ROOT = Path(__file__).resolve().parents[3]
GIT = shutil.which("git") or "/usr/bin/git"
TIMEOUT_SECONDS = 120.0
WINDOWS_CHECKOUT = ("-c", "core.autocrlf=false", "-c", "core.eol=crlf")
MODEL_DIR = "model/"
SHELL_SOURCED = (".config/lefthook/hook-args.rc",)
WORKFLOW_DIR = ".github/workflows/"
# The engine's default bound, maxVerificationInputBytes in internal/adopt/verification_inputs.go.
DEFAULT_MAX_FILE_BYTES = 65536

# What the pinned engine reads as raw bytes, by its source
# (tekmora/praetor at the standards-gate.yml PRAETOR_REF):
# internal/config/lockdigest.go hashes .config/archetypes; the effective policy
# digest reads .standards.yaml and .standards.lock; internal/agentcontext/render.go
# lists the compiled targets and their persona directories,
# internal/agentcontext/readonly.go names the read-only projection, and
# internal/compiler/agent_projection.go the persona sources under .agents/.
EXACT = (
    "AGENTS.md",
    "AGENTS.readonly.md",
    "CLAUDE.md",
    ".windsurfrules",
    ".github/copilot-instructions.md",
    ".gemini/GEMINI.md",
    ".codex/rules.md",
    ".standards.yaml",
    ".standards.lock",
    ".standards-baseline.json",
)
PREFIXES = (
    ".cursor/rules/",
    ".agents/",
    ".claude/agents/",
    ".github/agents/",
    ".gemini/agents/",
    ".codex/agents/",
    ".config/archetypes/",
)


def git_text(*args: str) -> TextCommandResult:
    return run_command(
        [GIT, *args],
        allowed_executables=(GIT,),
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
        timeout_seconds=TIMEOUT_SECONDS,
    )


def git_bytes(*args: str) -> BinaryCommandResult:
    return run_command(
        [GIT, *args],
        allowed_executables=(GIT,),
        cwd=ROOT,
        capture_output=True,
        check=True,
        timeout_seconds=TIMEOUT_SECONDS,
    )


def hashed_files() -> list[str]:
    tracked = git_text("ls-files", "-z").stdout.split("\0")
    return sorted(
        path
        for path in tracked
        if path in EXACT or (path.startswith(PREFIXES) and not path.endswith("/"))
    )


def model_files() -> list[str]:
    tracked = git_text("ls-files", "-z").stdout.split("\0")
    return sorted(path for path in tracked if path.startswith(MODEL_DIR) and path.endswith(".json"))


def built_in_models() -> list[str]:
    """The model file names core/src/meson.build embeds into the library."""
    build = (ROOT / "core" / "src" / "meson.build").read_text(encoding="utf-8")
    return sorted(set(re.findall(r"'(vmaf_[^'/]+\.json)'", build)))


def windows_checkout(paths: list[str], prefix: Path) -> None:
    """Write paths under prefix with the conversion a Windows host applies."""
    git_text(*WINDOWS_CHECKOUT, "checkout-index", f"--prefix={prefix.as_posix()}/", "--", *paths)


def converted_on_windows(paths: list[str]) -> list[str]:
    """The paths whose Windows checkout differs from the committed blob."""
    with tempfile.TemporaryDirectory(prefix="lf-") as scratch:
        prefix = Path(scratch)
        windows_checkout(paths, prefix)
        return [
            path
            for path in paths
            if (prefix / path).read_bytes() != git_bytes("cat-file", "blob", f":{path}").stdout
        ]


class PraetorHashedFilesCheckOutLf(unittest.TestCase):
    def test_every_group_has_files(self) -> None:
        files = hashed_files()
        for exact in EXACT:
            self.assertIn(exact, files, f"{exact} is not tracked; update the test with praetor")
        for prefix in PREFIXES:
            self.assertTrue(
                any(path.startswith(prefix) for path in files),
                f"no tracked file under {prefix}; update the test with praetor",
            )

    def test_windows_checkout_keeps_the_committed_bytes(self) -> None:
        converted = converted_on_windows(hashed_files())
        self.assertEqual(converted, [], "a Windows checkout rewrites these files; add eol=lf")

    def test_windows_checkout_of_each_archetype_hashes_to_its_pin(self) -> None:
        lock = (ROOT / ".standards.lock").read_text(encoding="utf-8")
        pins = re.findall(r"sha256:([0-9a-f]{64})", lock)
        archetypes = [path for path in hashed_files() if path.startswith(".config/archetypes/")]
        with tempfile.TemporaryDirectory(prefix="praetor-lf-") as scratch:
            prefix = Path(scratch)
            windows_checkout(archetypes, prefix)
            digests = {
                path: hashlib.sha256((prefix / path).read_bytes()).hexdigest()
                for path in archetypes
            }
        unpinned = sorted(path for path, digest in digests.items() if digest not in pins)
        self.assertEqual(unpinned, [], "the .standards.lock pin no longer matches on Windows")

    def test_checkout_conversion_is_observable(self) -> None:
        """Negative case: the emulated Windows checkout does convert a plain text file."""
        sample = "docs/index.md"
        with tempfile.TemporaryDirectory(prefix="praetor-lf-") as scratch:
            prefix = Path(scratch)
            windows_checkout([sample], prefix)
            self.assertIn(b"\r\n", (prefix / sample).read_bytes())


class ModelFilesCheckOutLf(unittest.TestCase):
    def test_every_built_in_model_is_a_tracked_model_file(self) -> None:
        names = {Path(path).name for path in model_files()}
        built_in = built_in_models()
        self.assertGreaterEqual(len(built_in), 9, "the built-in list in core/src/meson.build moved")
        self.assertEqual([name for name in built_in if name not in names], [])

    def test_windows_checkout_keeps_the_committed_bytes(self) -> None:
        converted = converted_on_windows(model_files())
        self.assertEqual(converted, [], "a Windows checkout rewrites these models; add eol=lf")


class ShellSourcedFilesCheckOutLf(unittest.TestCase):
    def test_every_shell_sourced_file_is_tracked(self) -> None:
        tracked = set(git_text("ls-files", "-z").stdout.split("\0"))
        for path in SHELL_SOURCED:
            self.assertIn(path, tracked, f"{path} is not tracked; update SHELL_SOURCED")

    def test_windows_checkout_keeps_the_committed_bytes(self) -> None:
        converted = converted_on_windows(list(SHELL_SOURCED))
        self.assertEqual(converted, [], "a Windows checkout rewrites these files; add eol=lf")


def declared_file_bound(manifest: str) -> int:
    """verification.max_file_bytes in the manifest, or the engine's default."""
    section = (yaml.safe_load(manifest) or {}).get("verification") or {}
    return int(section.get("max_file_bytes", DEFAULT_MAX_FILE_BYTES))


def windows_workflow_sizes() -> dict[str, int]:
    """The byte count of every workflow file in a Windows checkout."""
    tracked = git_text("ls-files", "-z").stdout.split("\0")
    paths = sorted(path for path in tracked if path.startswith(WORKFLOW_DIR))
    with tempfile.TemporaryDirectory(prefix="wf-") as scratch:
        prefix = Path(scratch)
        windows_checkout(paths, prefix)
        return {path: (prefix / path).stat().st_size for path in paths}


def keeps_lf(paths: list[str]) -> set[str]:
    """The paths .gitattributes checks out with LF on every platform."""
    fields = git_text("check-attr", "-z", "eol", "--", *paths).stdout.split("\0")
    return {path for path, value in zip(fields[::3], fields[2::3], strict=False) if value == "lf"}


def above(sizes: dict[str, int], bound: int) -> list[str]:
    return [path for path, size in sizes.items() if size > bound]


class WorkflowsFitTheEngineByteBound(unittest.TestCase):
    def test_every_workflow_fits_on_windows(self) -> None:
        manifest = (ROOT / ".standards.yaml").read_text(encoding="utf-8")
        refused = above(windows_workflow_sizes(), declared_file_bound(manifest))
        self.assertEqual(refused, [], "raise verification.max_file_bytes in .standards.yaml")

    def test_a_workflow_one_byte_over_the_bound_is_refused(self) -> None:
        """Negative and boundary case, on the largest workflow of the tree."""
        sizes = windows_workflow_sizes()
        largest = max(sizes, key=lambda path: sizes[path])
        self.assertIn(largest, above(sizes, sizes[largest] - 1))
        self.assertEqual(above(sizes, sizes[largest]), [])

    def test_every_workflow_keeps_lf(self) -> None:
        """.gitattributes pins workflows to LF, so the size gate reads the committed bytes."""
        paths = sorted(windows_workflow_sizes())
        self.assertTrue(paths)
        self.assertEqual(sorted(keeps_lf(paths)), paths)

    def test_a_new_yaml_workflow_would_keep_lf(self) -> None:
        """No tracked workflow ends in .yaml today; the attribute covers the next one."""
        path = ".github/workflows/planned.yaml"
        self.assertEqual(keeps_lf([path]), {path})

    def test_the_measured_size_counts_the_added_carriage_returns(self) -> None:
        """A file marked eol=lf keeps its size; any other grows by a byte per line."""
        sizes = windows_workflow_sizes()
        unconverted = keeps_lf(list(sizes))
        for path, size in sizes.items():
            with self.subTest(path=path):
                blob = git_bytes("cat-file", "blob", f":{path}").stdout
                added = 0 if path in unconverted else blob.count(b"\n")
                self.assertEqual(size, len(blob) + added)

    def test_the_line_ending_attribute_is_read(self) -> None:
        self.assertEqual(keeps_lf([".standards.yaml", "docs/index.md"]), {".standards.yaml"})

    def test_only_the_verification_section_sets_the_bound(self) -> None:
        other = "documentation:\n  max_file_bytes: 4194304\n"
        for manifest in (
            "",
            "# comment only\n",
            "version: 1\n",
            other,
            f"verification:\n{other}",
            f"verification:\n  max_files: 9\n{other}",
        ):
            with self.subTest(manifest=manifest):
                self.assertEqual(declared_file_bound(manifest), DEFAULT_MAX_FILE_BYTES)

    def test_the_bound_is_read_in_any_yaml_layout(self) -> None:
        for manifest in (
            "verification:\n  # why\n  max_file_bytes: 7\n",
            "verification:\n  max_file_bytes: 7  # Windows CRLF allowance\n",
            "verification:\n\n  max_file_bytes: 7\n",
            "verification: {max_file_bytes: 7}\n",
        ):
            with self.subTest(manifest=manifest):
                self.assertEqual(declared_file_bound(manifest), 7)


if __name__ == "__main__":
    unittest.main()
