#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Regression tests for hash-locked Python install policy."""

from __future__ import annotations

import ast
import importlib.util
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Iterable, Sequence
from contextlib import redirect_stderr
from pathlib import Path, PureWindowsPath
from typing import Any, cast
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from scripts.ci.tests import symlink_test_support as links
from scripts.lib.safe_subprocess import (
    BinaryCommandResult,
    CommandOutputLimitExceeded,
    CommandTimedOut,
    CommandValidationError,
)
from scripts.lib.safe_subprocess import run as run_command

ROOT = Path(__file__).resolve().parents[3]
CHECKER = ROOT / "scripts/ci/check_python_dependency_locks.py"
SCRIPT_TIMEOUT_S = 60


def load_checker() -> Any:
    spec = importlib.util.spec_from_file_location("python_dependency_locks", CHECKER)
    if spec is None or spec.loader is None:
        raise AssertionError(f"cannot load {CHECKER}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_uv_pin_fixture(root: Path, inputs: dict[str, str], version: str) -> None:
    """Write a minimal lock manifest and the named input files."""
    manifest_path = root / "requirements/locks/manifest.json"
    manifest_path.parent.mkdir(parents=True)
    entry = {"output": "tooling-lock.txt", "inputs": list(inputs), "compile_args": list(inputs)}
    manifest_path.write_text(
        json.dumps({"uv_version": version, "locks": [entry]}), encoding="utf-8"
    )
    for relative, contents in inputs.items():
        (root / relative).write_text(contents, encoding="utf-8")


class InstallCommandTests(unittest.TestCase):
    checker: Any

    @classmethod
    def setUpClass(cls) -> None:
        cls.checker = load_checker()

    def findings(
        self,
        text: str,
        path: str = ".github/workflows/example.yml",
        root: Path | None = None,
    ) -> list[str]:
        target_root = root if root is not None else ROOT
        try:
            return cast(
                list[str],
                self.checker.scan_install_commands(Path(path), text, root=target_root),
            )
        except TypeError:
            return cast(list[str], self.checker.scan_install_commands(Path(path), text))

    def test_install_surface_byte_limit(self) -> None:
        limit = self.checker.MAX_INSTALL_SURFACE_BYTES
        text = "#" + "é" * ((limit - 1) // 2)
        text += " " * (limit - len(text.encode("utf-8")))
        self.assertEqual(self.findings(text), [])
        with self.assertRaisesRegex(self.checker.ContractError, f"exceeds {limit} bytes"):
            self.findings(text + " ")

    def _minimal_consumer_root(self, root: Path) -> Path:
        version = "0.12.18"
        digest = "--hash=sha256:" + "a" * 64
        write_uv_pin_fixture(
            root, {"requirements/locks/tooling-tests.in": f"uv=={version}\n"}, version
        )
        manifest = self.checker.load_manifest(root)
        generated = root / "generated.txt"
        generated.write_text(f"uv=={version} {digest}\n", encoding="utf-8")
        self.checker.stamp_lock(root, manifest, manifest["locks"][0], generated)
        generated.unlink()
        consumer = root / "scripts/setup/install.sh"
        consumer.parent.mkdir(parents=True)
        return consumer

    def test_check_refuses_crlf_consumer_over_on_disk_byte_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            consumer = self._minimal_consumer_root(root)
            limit = self.checker.MAX_INSTALL_SURFACE_BYTES
            at_cap = b"#" + b"x" * (limit - 3) + b"\r\n"
            self.assertEqual(len(at_cap), limit)
            consumer.write_bytes(at_cap)
            self.assertEqual(self.checker.check(root), 0)

            over_cap = b"#" + b"x" * (limit - 2) + b"\r\n"
            self.assertEqual(len(over_cap), limit + 1)
            consumer.write_bytes(over_cap)
            self.assertEqual(len(consumer.read_text(encoding="utf-8").encode("utf-8")), limit)
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                self.assertEqual(self.checker.check(root), 1)
            self.assertIn(
                f"ERROR: scripts/setup/install.sh: install surface exceeds {limit} bytes",
                stderr.getvalue(),
            )

    def test_check_keeps_earlier_findings_when_consumer_exceeds_line_cap(self) -> None:
        """Negative: a line-capped consumer adds its finding and keeps a stale-lock finding."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            consumer = self._minimal_consumer_root(root)
            source = root / "requirements/locks/tooling-tests.in"
            source.write_text(source.read_text(encoding="utf-8") + "# planted\n", encoding="utf-8")
            limit = self.checker.MAX_INSTALL_SURFACE_LINES
            consumer.write_text("#\n" * (limit + 1), encoding="utf-8")
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                self.assertEqual(self.checker.check(root), 1)
            self.assertIn("source fingerprint is stale", stderr.getvalue())
            self.assertIn(
                f"ERROR: scripts/setup/install.sh: install surface exceeds {limit} physical lines",
                stderr.getvalue(),
            )

    def test_check_scans_crlf_consumer_like_lf_twin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            lf_root = base / "lf"
            crlf_root = base / "crlf"
            lf_consumer = self._minimal_consumer_root(lf_root)
            crlf_consumer = self._minimal_consumer_root(crlf_root)
            lf_ok = b"# header\npython -m pip install --require-hashes \\\n  -r tooling-lock.txt\n"
            lf_consumer.write_bytes(lf_ok)
            crlf_consumer.write_bytes(lf_ok.replace(b"\n", b"\r\n"))
            self.assertEqual(self.checker.check(lf_root), 0)
            self.assertEqual(self.checker.check(crlf_root), 0)

            lf_bad = lf_ok + b"# lone-cr\npython -m pip install pytest\n"
            crlf_bad = (
                lf_ok.replace(b"\n", b"\r\n") + b"# lone-cr\rpython -m pip install pytest\r\n"
            )
            lf_consumer.write_bytes(lf_bad)
            crlf_consumer.write_bytes(crlf_bad)
            lf_err = io.StringIO()
            crlf_err = io.StringIO()
            with redirect_stderr(lf_err):
                self.assertEqual(self.checker.check(lf_root), 1)
            with redirect_stderr(crlf_err):
                self.assertEqual(self.checker.check(crlf_root), 1)
            self.assertEqual(crlf_err.getvalue(), lf_err.getvalue())
            self.assertIn(
                "scripts/setup/install.sh:5: pip install must use --require-hashes",
                crlf_err.getvalue(),
            )

            crlf_consumer.write_bytes(b"# \xff\r\n")
            decode_err = io.StringIO()
            with redirect_stderr(decode_err):
                self.assertEqual(self.checker.check(crlf_root), 1)
            self.assertIn("ERROR: scripts/setup/install.sh:", decode_err.getvalue())

    def test_format_repo_path_uses_posix_separators(self) -> None:
        windows_rel = PureWindowsPath("scripts", "setup", "install.sh")
        self.assertIn("\\", str(windows_rel))
        self.assertEqual(self.checker._format_repo_path(windows_rel), "scripts/setup/install.sh")

    def test_install_surface_line_limit(self) -> None:
        limit = self.checker.MAX_INSTALL_SURFACE_LINES
        text = "\n" * limit
        self.assertEqual(self.findings(text), [])
        with self.assertRaisesRegex(self.checker.ContractError, f"exceeds {limit} physical lines"):
            self.findings(text + "#")

    def test_hash_locked_requirements_install_is_accepted(self) -> None:
        text = "run: python -m pip install --require-hashes -r requirements/locks/build.txt\n"
        self.assertEqual(self.findings(text), [])

    def test_system_install_without_ignore_installed_is_rejected(self) -> None:
        text = (
            "run: sudo pip3 install --break-system-packages --require-hashes "
            "-r requirements/locks/build.txt\n"
        )
        findings = self.findings(text)
        self.assertEqual(len(findings), 1)
        self.assertIn("--ignore-installed", findings[0])

    def test_system_install_with_ignore_installed_is_accepted(self) -> None:
        text = (
            "run: sudo pip3 install --break-system-packages --ignore-installed "
            "--require-hashes -r requirements/locks/build.txt\n"
        )
        self.assertEqual(self.findings(text), [])

    def test_user_install_with_break_system_packages_is_exempt(self) -> None:
        text = (
            "run: python3 -m pip install --user --break-system-packages --require-hashes "
            "-r requirements/locks/build.txt\n"
        )
        self.assertEqual(self.findings(text), [])

    def test_unhashed_system_install_reports_both_rules(self) -> None:
        findings = self.findings("run: sudo pip3 install --break-system-packages meson\n")
        self.assertEqual(len(findings), 2)

    def test_unhashed_install_is_rejected(self) -> None:
        findings = self.findings("run: sudo pip3 install --quiet meson\n")
        self.assertEqual(len(findings), 1)
        self.assertIn("--require-hashes", findings[0])

    def test_multiline_unhashed_install_is_rejected(self) -> None:
        text = """run: |
  python3 -m pip install --user --upgrade \\
    pre-commit ruff black
"""
        self.assertEqual(len(self.findings(text)), 1)

    def test_venv_pip_path_is_scanned(self) -> None:
        text = 'run: "${venv}/bin/pip" install pytest\n'
        self.assertEqual(len(self.findings(text)), 1)

    def test_local_editable_install_requires_no_deps_and_no_build_isolation(self) -> None:
        self.assertEqual(
            self.findings("run: pip install --no-deps --no-build-isolation -e ai\n"), []
        )
        self.assertEqual(len(self.findings("run: pip install --no-deps -e ai\n")), 1)
        self.assertEqual(len(self.findings("run: pip install --no-build-isolation -e ai\n")), 1)
        self.assertEqual(len(self.findings("run: pip install -e ai\n")), 1)

    def test_local_wheel_install_requires_no_deps(self) -> None:
        self.assertEqual(self.findings("RUN pip install --no-deps /wheels/*.whl\n"), [])
        targeted = "RUN pip install --no-deps --target /root /wheels/pkg.whl\n"
        self.assertEqual(self.findings(targeted), [])
        self.assertEqual(len(self.findings("RUN pip install /wheels/*.whl\n")), 1)
        wheel_build_and_install = (
            "run: |\n"
            "  pip wheel --no-deps --no-build-isolation --wheel-dir dist/rc1-wheel ./tools/rc1-tester\n"
            "  pip install --no-deps dist/rc1-wheel/*.whl\n"
        )
        self.assertEqual(self.findings(wheel_build_and_install), [])

    def test_non_editable_local_source_tree_is_refused(self) -> None:
        self.assertEqual(
            len(
                self.findings(
                    "RUN pip install --no-deps --no-build-isolation /opt/vmaf-mcp\n", "Dockerfile"
                )
            ),
            1,
        )
        self.assertEqual(
            len(self.findings("RUN pip install --no-deps /opt/vmaf-mcp\n", "Dockerfile")), 1
        )
        self.assertEqual(
            len(
                self.findings("RUN pip install --no-build-isolation /opt/vmaf-mcp\n", "Dockerfile")
            ),
            1,
        )
        self.assertEqual(len(self.findings("RUN pip install /opt/vmaf-mcp\n", "Dockerfile")), 1)
        self.assertEqual(
            len(
                self.findings(
                    "RUN pip install --no-deps --no-build-isolation /tmp/pkg.tar.gz\n",
                    "Dockerfile",
                )
            ),
            1,
        )

    def test_documentation_echo_is_not_an_install(self) -> None:
        text = 'echo "Install with: pip install -r docs/requirements.txt" >&2\n'
        self.assertEqual(self.findings(text, "scripts/setup/example.sh"), [])

    def test_quoted_error_message_is_not_an_install(self) -> None:
        text = 'fail "torch unavailable" "pip install -r requirements.txt"\n'
        self.assertEqual(self.findings(text, "scripts/setup/example.sh"), [])

    def test_remote_wheel_is_not_treated_as_a_local_pin(self) -> None:
        text = "RUN pip install --no-deps https://example.invalid/pkg.whl\n"
        self.assertEqual(len(self.findings(text, "Dockerfile")), 1)

    def test_makefile_pip_variable_expansion_is_scanned(self) -> None:
        text = "\t$(VENV_PIP) install pytest\n"
        self.assertEqual(len(self.findings(text, "Makefile")), 1)
        text_brace = "\t${VENV_PIP} install pytest\n"
        self.assertEqual(len(self.findings(text_brace, "Makefile")), 1)

    def test_makefile_hash_locked_install_is_accepted(self) -> None:
        text = "\t$(VENV_PIP) install --require-hashes -r requirements/locks/build.txt\n"
        self.assertEqual(self.findings(text, "Makefile"), [])

    def test_nox_session_install_is_scanned(self) -> None:
        text = 'def tests(session):\n    session.install("pytest")\n'
        self.assertEqual(len(self.findings(text, "noxfile.py")), 1)

    def test_nox_hash_locked_install_is_accepted(self) -> None:
        text = (
            "def tests(session):\n"
            '    session.install("--require-hashes", "-r", '
            '"requirements/locks/build.txt")\n'
        )
        self.assertEqual(self.findings(text, "noxfile.py"), [])

    def test_nox_dynamic_install_argument_is_rejected(self) -> None:
        text = (
            "def tests(session):\n"
            '    lock_path = "requirements/locks/build.txt"\n'
            '    session.install("--require-hashes", "-r", lock_path)\n'
        )
        self.assertEqual(len(self.findings(text, "noxfile.py")), 1)

    def test_tracked_consumer_paths_includes_makefile(self) -> None:
        paths = self.checker.tracked_consumer_paths(ROOT)
        self.assertIn(Path("Makefile"), paths)

    def _co_install_root(self, root: Path, first: list[str], second: list[str]) -> None:
        """Write a manifest with locks first.txt and second.txt holding the given pins."""
        digest = " --hash=sha256:" + "a" * 64
        locks = root / "requirements/locks"
        locks.mkdir(parents=True)
        entries = [
            {
                "output": f"requirements/locks/{name}.txt",
                "inputs": [f"requirements/locks/{name}.in"],
                "compile_args": [f"requirements/locks/{name}.in"],
            }
            for name in ("first", "second")
        ]
        (locks / "manifest.json").write_text(
            json.dumps({"uv_version": "0.12.18", "locks": entries}), encoding="utf-8"
        )
        for name, pins in (("first", first), ("second", second)):
            body = "".join(f"{pin}{digest}\n" for pin in pins)
            (locks / f"{name}.txt").write_text(body, encoding="utf-8")

    def co_install_findings(
        self, first: list[str], second: list[str], text: str, path: str = ".github/workflows/x.yml"
    ) -> list[str]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._co_install_root(root, first, second)
            return self.findings(text, path, root=root)

    CO_INSTALL = (
        "run: python -m pip install --require-hashes "
        "-r requirements/locks/first.txt -r requirements/locks/second.txt\n"
    )

    def test_co_installed_locks_with_matching_pins_are_accepted(self) -> None:
        pins = ["packaging==26.4", "wheel==0.48.0"]
        self.assertEqual(self.co_install_findings(pins, pins, self.CO_INSTALL), [])

    def test_co_installed_locks_with_disjoint_packages_are_accepted(self) -> None:
        findings = self.co_install_findings(["wheel==0.48.0"], ["twine==6.2.0"], self.CO_INSTALL)
        self.assertEqual(findings, [])

    def test_co_installed_locks_with_conflicting_pin_are_rejected(self) -> None:
        findings = self.co_install_findings(
            ["packaging==26.3", "wheel==0.48.0"],
            ["packaging==26.4", "wheel==0.48.0"],
            self.CO_INSTALL,
        )
        self.assertEqual(len(findings), 1)
        self.assertIn(".github/workflows/x.yml:1:", findings[0])
        self.assertIn("requirements/locks/first.txt and requirements/locks/second.txt", findings[0])
        self.assertIn("pin packaging to 26.3 and 26.4", findings[0])

    def test_co_install_conflict_compares_canonical_names(self) -> None:
        findings = self.co_install_findings(
            ["Typing_Extensions==4.14.0"], ["typing.extensions==4.15.0"], self.CO_INSTALL
        )
        self.assertEqual(len(findings), 1)
        self.assertIn("pin typing-extensions to 4.14.0 and 4.15.0", findings[0])

    def test_co_install_conflict_counts_every_marker_pin(self) -> None:
        first = [
            "numpy==2.2.6 ; python_version < '3.11'",
            "numpy==2.5.3 ; python_version >= '3.11'",
        ]
        findings = self.co_install_findings(first, ["numpy==2.5.3"], self.CO_INSTALL)
        self.assertEqual(len(findings), 1)
        self.assertIn("pin numpy to 2.2.6, 2.5.3 and 2.5.3", findings[0])

    def test_co_install_conflict_is_found_for_reversed_markers(self) -> None:
        first = [
            "packaging==26.3 ; sys_platform == 'linux'",
            "packaging==26.4 ; sys_platform != 'linux'",
        ]
        second = [
            "packaging==26.4 ; sys_platform == 'linux'",
            "packaging==26.3 ; sys_platform != 'linux'",
        ]
        findings = self.co_install_findings(first, second, self.CO_INSTALL)
        self.assertEqual(len(findings), 1)
        self.assertIn(
            "pin packaging to 26.3, 26.4 under different environment markers", findings[0]
        )

    def test_co_installed_locks_with_matching_marker_pins_are_accepted(self) -> None:
        pins = [
            "packaging==26.3 ; sys_platform == 'linux'",
            "packaging==26.4 ; sys_platform  !=  'linux'",
        ]
        second = [
            "packaging==26.3 ; sys_platform == 'linux'",
            "packaging==26.4 ; sys_platform != 'linux'",
        ]
        self.assertEqual(self.co_install_findings(pins, second, self.CO_INSTALL), [])

    def test_co_installed_locks_with_one_version_under_other_markers_are_accepted(self) -> None:
        first = ["colorama==0.4.6 ; sys_platform == 'win32'"]
        second = ["colorama==0.4.6 ; os_name == 'nt' or sys_platform == 'win32'"]
        self.assertEqual(self.co_install_findings(first, second, self.CO_INSTALL), [])

    def test_co_install_conflict_is_found_with_joined_requirement_option(self) -> None:
        text = (
            "run: pip install --require-hashes --requirement=requirements/locks/first.txt "
            "-r=requirements/locks/second.txt\n"
        )
        findings = self.co_install_findings(["packaging==26.3"], ["packaging==26.4"], text)
        self.assertEqual(len(findings), 1)

    def test_co_install_conflict_is_found_in_nox_session(self) -> None:
        text = (
            "def tests(session):\n"
            '    session.install("--require-hashes", "-r", "requirements/locks/first.txt", '
            '"-r", "requirements/locks/second.txt")\n'
        )
        findings = self.co_install_findings(
            ["packaging==26.3"], ["packaging==26.4"], text, "noxfile.py"
        )
        self.assertEqual(len(findings), 1)
        self.assertIn("noxfile.py:2:", findings[0])

    def test_single_lock_install_is_not_compared(self) -> None:
        text = (
            "run: pip install --require-hashes -r requirements/locks/first.txt "
            "-r requirements/locks/first.txt\n"
        )
        findings = self.co_install_findings(["packaging==26.3"], ["packaging==26.4"], text)
        self.assertEqual(findings, [])

    def test_separate_installs_are_not_compared(self) -> None:
        text = (
            "run: pip install --require-hashes -r requirements/locks/first.txt\n"
            "run: pip install --require-hashes -r requirements/locks/second.txt\n"
        )
        findings = self.co_install_findings(["packaging==26.3"], ["packaging==26.4"], text)
        self.assertEqual(findings, [])

    def test_hash_install_with_injected_package_is_rejected(self) -> None:
        text = "run: pip install --require-hashes -r requirements/locks/build.txt malicious-pkg\n"
        self.assertEqual(len(self.findings(text)), 1)

    def test_hash_install_with_unmanifested_requirement_is_rejected(self) -> None:
        text_raw = "run: pip install --require-hashes -r python/requirements.txt\n"
        self.assertEqual(len(self.findings(text_raw)), 1)
        text_abs = "run: pip install --require-hashes -r /etc/passwd\n"
        self.assertEqual(len(self.findings(text_abs)), 1)
        text_traversal = "run: pip install --require-hashes -r ../../outside.txt\n"
        self.assertEqual(len(self.findings(text_traversal)), 1)

    def test_hash_install_with_manifest_suffix_under_untrusted_root_is_rejected(self) -> None:
        text = "run: pip install --require-hashes -r /tmp/untrusted/requirements/locks/build.txt\n"
        self.assertEqual(len(self.findings(text)), 1)

    def test_editable_install_with_injected_package_is_rejected(self) -> None:
        text = "run: pip install --no-deps --no-build-isolation -e ai malicious-pkg\n"
        self.assertEqual(len(self.findings(text)), 1)

    def test_echo_chained_pip_install_is_scanned(self) -> None:
        text = 'run: echo "starting setup" && pip install meson\n'
        self.assertEqual(len(self.findings(text)), 1)

    def test_pip_flags_before_install_is_scanned(self) -> None:
        text_pip = "run: pip --no-cache-dir install meson\n"
        self.assertEqual(len(self.findings(text_pip)), 1)
        text_py = "run: python3 -m pip --isolated install meson\n"
        self.assertEqual(len(self.findings(text_py)), 1)

    def test_editable_install_with_requirement_or_insecure_flags_is_rejected(self) -> None:
        text_req = "run: pip install --no-deps --no-build-isolation -e ai -r malicious.txt\n"
        self.assertEqual(len(self.findings(text_req)), 1)
        text_url = (
            "run: pip install --no-deps --no-build-isolation -e ai --index-url https://evil.com\n"
        )
        self.assertEqual(len(self.findings(text_url)), 1)
        text_short = "run: pip install --no-deps --no-build-isolation -e ai -i https://evil.com\n"
        self.assertEqual(len(self.findings(text_short)), 1)
        text_constraint = (
            "run: pip install --no-deps --no-build-isolation -e ai -c constraints.txt\n"
        )
        self.assertEqual(len(self.findings(text_constraint)), 1)

    def test_wheel_install_with_requirement_or_insecure_flags_is_rejected(self) -> None:
        text_req = "run: pip install --no-deps /wheels/pkg.whl -r malicious.txt\n"
        self.assertEqual(len(self.findings(text_req)), 1)
        text_url = "run: pip install --no-deps /wheels/pkg.whl --extra-index-url https://evil.com\n"
        self.assertEqual(len(self.findings(text_url)), 1)
        text_constraint = "run: pip install --no-deps /wheels/pkg.whl -c constraints.txt\n"
        self.assertEqual(len(self.findings(text_constraint)), 1)

    def test_hash_install_with_editable_or_insecure_flags_is_rejected(self) -> None:
        text_e = "run: pip install --require-hashes -r requirements/locks/build.txt -e ai\n"
        self.assertEqual(len(self.findings(text_e)), 1)
        text_url = "run: pip install --require-hashes -r requirements/locks/build.txt --index-url https://evil.com\n"
        self.assertEqual(len(self.findings(text_url)), 1)
        text_short = "run: pip install --require-hashes -r requirements/locks/build.txt -i https://evil.com\n"
        self.assertEqual(len(self.findings(text_short)), 1)
        text_find = (
            "run: pip install --require-hashes -r requirements/locks/build.txt -f /tmp/wheels\n"
        )
        self.assertEqual(len(self.findings(text_find)), 1)

    def test_nox_session_install_with_custom_param_name_is_scanned(self) -> None:
        text = 'def tests(s):\n    s.install("pytest")\n'
        self.assertEqual(len(self.findings(text, "noxfile.py")), 1)

    def test_nox_session_install_with_kwargs_fails_closed(self) -> None:
        text_kwargs = (
            "def tests(session):\n"
            '    session.install("--require-hashes", "-r", '
            '"requirements/locks/build.txt", silent=False)\n'
        )
        self.assertEqual(len(self.findings(text_kwargs, "noxfile.py")), 1)
        text_star = "def tests(session):\n    session.install(**kwargs)\n"
        self.assertEqual(len(self.findings(text_star, "noxfile.py")), 1)

    def test_nox_session_run_pip_install_is_scanned(self) -> None:
        text_pip = 'def tests(session):\n    session.run("pip", "install", "malicious-pkg")\n'
        self.assertEqual(len(self.findings(text_pip, "noxfile.py")), 1)
        text_py = (
            "def tests(session):\n"
            '    session.run("python3", "-m", "pip", "install", "malicious-pkg")\n'
        )
        self.assertEqual(len(self.findings(text_py, "noxfile.py")), 1)
        text_ok = (
            "def tests(session):\n"
            '    session.run("pip", "install", "--require-hashes", "-r", '
            '"requirements/locks/build.txt")\n'
        )
        self.assertEqual(self.findings(text_ok, "noxfile.py"), [])

    def test_hash_install_with_joined_malicious_requirement_is_rejected(self) -> None:
        text = "run: pip install --require-hashes -r requirements/locks/build.txt -rmalicious.txt\n"
        self.assertEqual(len(self.findings(text)), 1)

    def test_hash_install_with_joined_constraint_is_rejected(self) -> None:
        text = (
            "run: pip install --require-hashes -r requirements/locks/build.txt -cconstraints.txt\n"
        )
        self.assertEqual(len(self.findings(text)), 1)

    def test_local_source_with_joined_malicious_requirement_is_rejected(self) -> None:
        text = "run: pip install --no-deps --no-build-isolation -e ai -rmalicious.txt\n"
        self.assertEqual(len(self.findings(text)), 1)

    def test_local_source_with_joined_index_url_is_rejected(self) -> None:
        text = "run: pip install --no-deps --no-build-isolation -e ai -ihttps://evil.invalid\n"
        self.assertEqual(len(self.findings(text)), 1)

    def test_multiple_editable_targets_local_plus_remote_rejected(self) -> None:
        text = "run: pip install --no-deps --no-build-isolation -e ai -e https://evil.com/pkg.git\n"
        self.assertEqual(len(self.findings(text)), 1)

    def test_multiple_editable_targets_remote_plus_local_reordered_rejected(self) -> None:
        text = "run: pip install --no-deps --no-build-isolation -e https://evil.com/pkg.git -e ai\n"
        self.assertEqual(len(self.findings(text)), 1)

    def test_multiple_editable_targets_joined_and_long_forms_rejected(self) -> None:
        text_joined = "run: pip install --no-deps --no-build-isolation -eai --editable=https://evil.com/pkg.git\n"
        self.assertEqual(len(self.findings(text_joined)), 1)
        text_long_first = "run: pip install --no-deps --no-build-isolation --editable=https://evil.com/pkg.git -eai\n"
        self.assertEqual(len(self.findings(text_long_first)), 1)
        text_long_local = "run: pip install --no-deps --no-build-isolation --editable=ai -e https://evil.com/pkg.git\n"
        self.assertEqual(len(self.findings(text_long_local)), 1)
        text_short_joined_remote = (
            "run: pip install --no-deps --no-build-isolation -ehttps://evil.com/pkg.git -e ai\n"
        )
        self.assertEqual(len(self.findings(text_short_joined_remote)), 1)
        text_eq_remote = (
            "run: pip install --no-deps --no-build-isolation -e ai -e=https://evil.com/pkg.git\n"
        )
        self.assertEqual(len(self.findings(text_eq_remote)), 1)

    def test_multiple_editable_targets_reordered_flags_rejected(self) -> None:
        text1 = (
            "run: pip install --no-deps -e https://evil.com/pkg.git --no-build-isolation -e ai\n"
        )
        self.assertEqual(len(self.findings(text1)), 1)
        text2 = (
            "run: pip install -e ai --no-deps -e https://evil.com/pkg.git --no-build-isolation\n"
        )
        self.assertEqual(len(self.findings(text2)), 1)

    def test_multiple_editable_targets_with_unauthorized_bare_name_rejected(self) -> None:
        text = "run: pip install --no-deps --no-build-isolation -e ai -e malicious-pkg\n"
        self.assertEqual(len(self.findings(text)), 1)
        text_rev = "run: pip install --no-deps --no-build-isolation -e malicious-pkg -e ai\n"
        self.assertEqual(len(self.findings(text_rev)), 1)

    def test_multiple_editable_targets_multiple_locals_accepted(self) -> None:
        text_dirs = "run: pip install --no-deps --no-build-isolation -e ai -e python\n"
        self.assertEqual(self.findings(text_dirs), [])
        text_rel = (
            "run: pip install --no-deps --no-build-isolation -e ./ai -e ./mcp-server/vmaf-mcp\n"
        )
        self.assertEqual(self.findings(text_rel), [])
        text_joined = "run: pip install --no-deps --no-build-isolation -eai -epython\n"
        self.assertEqual(self.findings(text_joined), [])
        text_long = (
            "run: pip install --no-deps --no-build-isolation --editable=ai --editable=python\n"
        )
        self.assertEqual(self.findings(text_long), [])

    def test_editable_target_dangling_or_empty_rejected(self) -> None:
        self.assertEqual(
            len(self.findings("run: pip install --no-deps --no-build-isolation -e\n")), 1
        )
        self.assertEqual(
            len(self.findings("run: pip install --no-deps --no-build-isolation --editable\n")), 1
        )
        self.assertEqual(
            len(self.findings("run: pip install --no-deps --no-build-isolation -e --no-deps\n")), 1
        )

    def test_pip_trusted_host_before_install_is_rejected(self) -> None:
        text = "run: pip --trusted-host evil.invalid install --require-hashes -r requirements/locks/build.txt\n"
        self.assertEqual(len(self.findings(text)), 1)

    def test_combined_short_options_parsed_strictly(self) -> None:
        text_qr_ok = "run: pip install --require-hashes -qr requirements/locks/build.txt\n"
        self.assertEqual(self.findings(text_qr_ok), [])
        text_qr_joined = "run: pip install --require-hashes -qrrequirements/locks/build.txt\n"
        self.assertEqual(self.findings(text_qr_joined), [])
        text_qr_bad = "run: pip install --require-hashes -qrmalicious.txt\n"
        self.assertEqual(len(self.findings(text_qr_bad)), 1)

    def test_unrelated_workflow_cannot_use_container_alias(self) -> None:
        text = "run: pip install --require-hashes -r /tmp/requirements-runtime-lock.txt\n"
        self.assertEqual(len(self.findings(text, ".github/workflows/example.yml")), 1)
        text_docker = (
            "RUN pip install --no-cache-dir --break-system-packages --ignore-installed "
            "--require-hashes -r /tmp/requirements-runtime-lock.txt\n"
        )
        self.assertEqual(self.findings(text_docker, "mcp-server/vmaf-mcp/Dockerfile"), [])

    def test_consumer_alias_requires_exact_repo_relative_path(self) -> None:
        text = (
            "python3 -m pip install --user --require-hashes "
            '-r "$REPO_ROOT/requirements/locks/build.txt"\n'
        )
        self.assertEqual(self.findings(text, "scripts/setup/ubuntu.sh"), [])
        lookalikes = (
            "evil/scripts/setup/ubuntu.sh",
            "ubuntu.sh",
            "/tmp/evil/scripts/setup/ubuntu.sh",  # noqa: S108
        )
        for consumer in lookalikes:
            with self.subTest(consumer=consumer):
                findings = self.findings(text, consumer)
                self.assertEqual(len(findings), 1)
                self.assertIn("pip install must use", findings[0])

    def test_nox_unrelated_plugin_install_is_not_flagged(self) -> None:
        text = 'plugin.install("pytest")\n'
        self.assertEqual(self.findings(text, "noxfile.py"), [])
        text_inside = (
            "def tests(session):\n"
            '    plugin.install("pytest")\n'
            '    session.install("--require-hashes", "-r", "requirements/locks/build.txt")\n'
        )
        self.assertEqual(self.findings(text_inside, "noxfile.py"), [])

    def test_nox_session_alias_is_rejected_and_scanned(self) -> None:
        text = 'def tests(session):\n    s2 = session\n    s2.install("malicious-pkg")\n'
        self.assertGreaterEqual(len(self.findings(text, "noxfile.py")), 1)

    def test_nox_method_alias_is_rejected(self) -> None:
        text = (
            'def tests(session):\n    installer = session.install\n    installer("malicious-pkg")\n'
        )
        self.assertGreaterEqual(len(self.findings(text, "noxfile.py")), 1)

    def test_nox_annotated_session_alias_is_rejected_and_scanned(self) -> None:
        text = (
            "def tests(session):\n"
            "    aliased: object = session\n"
            '    aliased.install("malicious-pkg")\n'
        )
        self.assertGreaterEqual(len(self.findings(text, "noxfile.py")), 1)

    def test_nox_getattr_install_alias_is_rejected_and_scanned(self) -> None:
        text = (
            "def tests(session):\n"
            '    installer = getattr(session, "install")\n'
            '    installer("malicious-pkg")\n'
        )
        self.assertGreaterEqual(len(self.findings(text, "noxfile.py")), 1)

    def test_nox_annotated_method_alias_is_rejected_and_scanned(self) -> None:
        text = (
            "def tests(session):\n"
            "    installer: object = session.install\n"
            '    installer("malicious-pkg")\n'
        )
        self.assertGreaterEqual(len(self.findings(text, "noxfile.py")), 1)

    def test_nox_shell_runner_is_scanned_fail_closed(self) -> None:
        text_sh_bad = (
            'def tests(session):\n    session.run("sh", "-c", "pip install malicious-pkg")\n'
        )
        self.assertEqual(len(self.findings(text_sh_bad, "noxfile.py")), 1)
        text_sh_ok = (
            "def tests(session):\n"
            '    session.run("sh", "-c", "pip install --require-hashes -r requirements/locks/build.txt")\n'
        )
        self.assertEqual(self.findings(text_sh_ok, "noxfile.py"), [])
        text_always_bad = (
            "def tests(session):\n"
            '    session.run_always("bash", "-c", "pip install malicious-pkg")\n'
        )
        self.assertEqual(len(self.findings(text_always_bad, "noxfile.py")), 1)
        text_getattr = (
            "def tests(session):\n"
            '    getattr(session, "run")("sh", "-c", "pip install malicious-pkg")\n'
        )
        self.assertEqual(len(self.findings(text_getattr, "noxfile.py")), 1)


class LockValidationTests(unittest.TestCase):
    checker: Any

    @classmethod
    def setUpClass(cls) -> None:
        cls.checker = load_checker()

    def test_requirement_lines_match_pip(self) -> None:
        """Expected records from pip 26.2.2 join_lines followed by ignore_comments."""
        cases = (
            (
                "uv==1 \\\n  --hash=sha256:aa \\\n# comment \\\nother==1 \\\n  --hash=sha256:bb",
                [(1, "uv==1   --hash=sha256:aa"), (4, "other==1   --hash=sha256:bb")],
            ),
            ("uv==1\\\n  # comment\nother==1", [(1, "uv==1"), (3, "other==1")]),
            ("uv==1\\", [(1, "uv==1")]),
            ("uv==1\\\n", [(1, "uv==1")]),
            ("# comment \\\nother==1", [(2, "other==1")]),
            ("uv==1 # note \\\nother==1", [(1, "uv==1")]),
            ("uv==1\\\n\nother==1", [(1, "uv==1"), (3, "other==1")]),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(
                    list(self.checker._requirements_file_lines(text, "pins")), expected
                )

    def test_unhashed_requirement_after_continued_comment(self) -> None:
        text = f"uv==1 --hash=sha256:{'a' * 64}\n  # comment \\\nother==1\n"
        self.assertEqual(
            self.checker._validate_lock_requirements(text, "lock.txt"),
            ["lock.txt:3: dependency has no sha256 artifact hash"],
        )

    def test_unpinned_requirement_is_rejected(self) -> None:
        manifest = {"uv_version": "0.12.18", "locks": []}
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            input_file = temp_root / "dummy.in"
            input_file.write_text("pytest\n", encoding="utf-8")
            entry = {"output": "dummy.txt", "inputs": ["dummy.in"], "compile_args": ["dummy.in"]}
            lock_path = temp_root / "dummy.txt"
            lock_path.write_text(
                "# VMAFx hash lock; regenerate with: make python-locks-write\n"
                "# vmafx-uv-version: 0.12.18\n"
                f"# vmafx-input-sha256: {self.checker.entry_digest(temp_root, entry)}\n"
                "pytest>=8.0.0 --hash=sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef\n",
                encoding="utf-8",
            )
            problems = self.checker.validate_lock(temp_root, manifest, entry)
            self.assertTrue(any("not exactly version-pinned" in p for p in problems))

    def test_missing_hash_is_rejected(self) -> None:
        manifest = {"uv_version": "0.12.18", "locks": []}
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            input_file = temp_root / "dummy.in"
            input_file.write_text("pytest\n", encoding="utf-8")
            entry = {"output": "dummy.txt", "inputs": ["dummy.in"], "compile_args": ["dummy.in"]}
            lock_path = temp_root / "dummy.txt"
            lock_path.write_text(
                "# VMAFx hash lock; regenerate with: make python-locks-write\n"
                "# vmafx-uv-version: 0.12.18\n"
                f"# vmafx-input-sha256: {self.checker.entry_digest(temp_root, entry)}\n"
                "pytest==8.0.0\n",
                encoding="utf-8",
            )
            problems = self.checker.validate_lock(temp_root, manifest, entry)
            self.assertTrue(any("has no sha256 artifact hash" in p for p in problems))

    def test_generator_version_mismatch_is_rejected(self) -> None:
        manifest = {"uv_version": "0.12.18", "locks": []}
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            input_file = temp_root / "dummy.in"
            input_file.write_text("pytest\n", encoding="utf-8")
            entry = {"output": "dummy.txt", "inputs": ["dummy.in"], "compile_args": ["dummy.in"]}
            lock_path = temp_root / "dummy.txt"
            lock_path.write_text(
                "# VMAFx hash lock; regenerate with: make python-locks-write\n"
                "# vmafx-uv-version: 0.11.0\n"
                f"# vmafx-input-sha256: {self.checker.entry_digest(temp_root, entry)}\n"
                "pytest==8.0.0 --hash=sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef\n",
                encoding="utf-8",
            )
            problems = self.checker.validate_lock(temp_root, manifest, entry)
            self.assertIn(
                "dummy.txt: generator version 0.11.0 does not match manifest uv_version 0.12.18",
                problems,
            )

    def test_remote_output_is_rejected(self) -> None:
        entry = {
            "output": "https://example.com/lock.txt",
            "inputs": ["dummy.in"],
            "compile_args": ["dummy.in"],
        }
        problems = self.checker.validate_manifest_entry(entry)
        self.assertTrue(any("cannot be remote, absolute, or traverse" in p for p in problems))

    def test_traversal_output_is_rejected(self) -> None:
        entry_parent = {
            "output": "../outside.txt",
            "inputs": ["dummy.in"],
            "compile_args": ["dummy.in"],
        }
        problems_parent = self.checker.validate_manifest_entry(entry_parent)
        self.assertTrue(
            any("cannot be remote, absolute, or traverse" in p for p in problems_parent)
        )

        entry_abs = {
            "output": "/var/outside.txt",
            "inputs": ["dummy.in"],
            "compile_args": ["dummy.in"],
        }
        problems_abs = self.checker.validate_manifest_entry(entry_abs)
        self.assertTrue(any("cannot be remote, absolute, or traverse" in p for p in problems_abs))

    def test_manifest_output_windows_absolute_paths_are_rejected_cross_platform(self) -> None:
        for output in (
            "C:/outside.txt",
            r"C:\outside.txt",
            r"C:outside.txt",
            r"\\server\share\lock.txt",
        ):
            with self.subTest(output=output):
                entry = {
                    "output": output,
                    "inputs": ["dummy.in"],
                    "compile_args": ["dummy.in"],
                }
                problems = self.checker.validate_manifest_entry(entry)
                self.assertTrue(
                    any("cannot be remote, absolute, or traverse" in p for p in problems)
                )

    def test_duplicate_inputs_is_rejected(self) -> None:
        entry = {
            "output": "dummy.txt",
            "inputs": ["dummy.in", "dummy.in"],
            "compile_args": ["dummy.in"],
        }
        problems = self.checker.validate_manifest_entry(entry)
        self.assertTrue(any("contains duplicate paths" in p for p in problems))

    def test_compile_args_output_override_is_rejected(self) -> None:
        entry_dash_o = {
            "output": "dummy.txt",
            "inputs": ["dummy.in"],
            "compile_args": ["dummy.in", "-o", "override.txt"],
        }
        problems_dash_o = self.checker.validate_manifest_entry(entry_dash_o)
        self.assertTrue(
            any("cannot specify -o or --output-file override" in p for p in problems_dash_o)
        )

        entry_eq = {
            "output": "dummy.txt",
            "inputs": ["dummy.in"],
            "compile_args": ["dummy.in", "--output-file=override.txt"],
        }
        problems_eq = self.checker.validate_manifest_entry(entry_eq)
        self.assertTrue(
            any("cannot specify -o or --output-file override" in p for p in problems_eq)
        )

    def test_unregistered_lock_file_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            manifest_dir = temp_root / "requirements" / "locks"
            manifest_dir.mkdir(parents=True)
            input_file = temp_root / "dummy.in"
            input_file.write_text("pytest\n", encoding="utf-8")
            entry = {
                "output": "dummy-lock.txt",
                "inputs": ["dummy.in"],
                "compile_args": ["dummy.in"],
            }
            lock_path = temp_root / "dummy-lock.txt"
            lock_path.write_text(
                "# VMAFx hash lock; regenerate with: make python-locks-write\n"
                "# vmafx-uv-version: 0.12.18\n"
                f"# vmafx-input-sha256: {self.checker.entry_digest(temp_root, entry)}\n"
                "pytest==8.0.0 --hash=sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef\n",
                encoding="utf-8",
            )
            manifest_file = manifest_dir / "manifest.json"
            manifest_file.write_text(
                json.dumps({"uv_version": "0.12.18", "locks": [entry]}),
                encoding="utf-8",
            )

            # Valid setup passes check
            self.assertEqual(self.checker.check(temp_root), 0)

            # Creating an unregistered lock file causes failure
            unregistered = temp_root / "unregistered-lock.txt"
            unregistered.write_text("# dummy lock\n", encoding="utf-8")
            self.assertEqual(self.checker.check(temp_root), 1)

    def test_manifest_input_traversal_rejected(self) -> None:
        entry = {
            "output": "dummy.txt",
            "inputs": ["../outside.in"],
            "compile_args": ["dummy.in"],
        }
        problems = self.checker.validate_manifest_entry(entry)
        self.assertTrue(any("cannot be remote, absolute, or traverse" in p for p in problems))

    def test_manifest_input_absolute_rejected(self) -> None:
        entry = {
            "output": "dummy.txt",
            "inputs": ["/etc/passwd"],
            "compile_args": ["dummy.in"],
        }
        problems = self.checker.validate_manifest_entry(entry)
        self.assertTrue(any("cannot be remote, absolute, or traverse" in p for p in problems))

    def test_manifest_input_url_rejected(self) -> None:
        entry = {
            "output": "dummy.txt",
            "inputs": ["https://evil.com/deps.in"],
            "compile_args": ["dummy.in"],
        }
        problems = self.checker.validate_manifest_entry(entry)
        self.assertTrue(any("cannot be remote, absolute, or traverse" in p for p in problems))

    def test_manifest_input_windows_absolute_paths_are_rejected_cross_platform(self) -> None:
        for manifest_input in (
            "C:/outside.in",
            r"C:\outside.in",
            r"C:outside.in",
            r"\\server\share\deps.in",
        ):
            with self.subTest(manifest_input=manifest_input):
                entry = {
                    "output": "dummy.txt",
                    "inputs": [manifest_input],
                    "compile_args": ["dummy.in"],
                }
                problems = self.checker.validate_manifest_entry(entry)
                self.assertTrue(
                    any("cannot be remote, absolute, or traverse" in p for p in problems)
                )

    def test_compile_args_insecure_flags_rejected(self) -> None:
        insecure_flags = [
            ["--index-url", "https://pypi.evil.org/simple"],
            ["--extra-index-url", "https://pypi.evil.org/simple"],
            ["--find-links", "insecure-wheels/"],
            ["--trusted-host", "evil.org"],
            ["--no-index"],
            ["https://evil.com/packages.in"],
            ["../outside.in"],
        ]
        for flags in insecure_flags:
            with self.subTest(flags=flags):
                entry = {
                    "output": "dummy.txt",
                    "inputs": ["dummy.in"],
                    "compile_args": ["dummy.in", *flags],
                }
                problems = self.checker.validate_manifest_entry(entry)
                self.assertTrue(
                    any(
                        "insecure index/find-links/host argument" in p
                        or "cannot reference remote URLs" in p
                        or "cannot traverse outside the repository" in p
                        for p in problems
                    ),
                    f"Expected rejection for {flags}, got: {problems}",
                )

    def test_scan_install_remote_requirement_rejected(self) -> None:
        text = "pip install --require-hashes -r https://evil.com/lock.txt\n"
        findings = self.checker.scan_install_commands(Path("ci.sh"), text)
        self.assertEqual(len(findings), 1)

    def test_lock_directives_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            entry = {
                "output": "dummy-lock.txt",
                "inputs": ["dummy.in"],
                "compile_args": ["dummy.in"],
            }
            (temp_root / "dummy.in").write_text("pytest\n", encoding="utf-8")
            digest = self.checker.entry_digest(temp_root, entry)
            lock_path = temp_root / "dummy-lock.txt"
            lock_path.write_text(
                "# VMAFx hash lock; regenerate with: make python-locks-write\n"
                "# vmafx-uv-version: 0.12.18\n"
                f"# vmafx-input-sha256: {digest}\n"
                "--index-url https://evil.com/simple\n"
                "pytest==8.0.0 --hash=sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef\n",
                encoding="utf-8",
            )
            manifest = {"uv_version": "0.12.18", "locks": [entry]}
            problems = self.checker.validate_lock(temp_root, manifest, entry)
            self.assertTrue(
                any("lock file cannot contain unpinned directive" in p for p in problems)
            )

    def test_manifest_install_alias_must_be_local_and_non_bare(self) -> None:
        base_entry = {
            "output": "dummy.txt",
            "inputs": ["dummy.in"],
            "compile_args": ["dummy.in"],
        }
        for alias in ("lock.txt", "https://example.invalid/lock.txt"):
            with self.subTest(alias=alias):
                entry = {**base_entry, "install_aliases": [alias]}
                self.assertTrue(self.checker.validate_manifest_entry(entry))

    def test_manifest_install_alias_must_end_with_txt_and_be_trimmed(self) -> None:
        base_entry = {
            "output": "dummy.txt",
            "inputs": ["dummy.in"],
            "compile_args": ["dummy.in"],
        }
        for alias in ("dummy", "/etc/passwd", " dummy.txt ", "path/dummy.sh"):
            with self.subTest(alias=alias):
                entry = {**base_entry, "install_aliases": [alias]}
                self.assertTrue(self.checker.validate_manifest_entry(entry))

    def test_manifest_install_alias_cannot_duplicate_output_or_aliases(self) -> None:
        base_entry = {
            "output": "locks/dummy.txt",
            "inputs": ["dummy.in"],
            "compile_args": ["dummy.in"],
        }
        entry_dupe_output = {**base_entry, "install_aliases": ["locks/dummy.txt"]}
        self.assertTrue(self.checker.validate_manifest_entry(entry_dupe_output))

        entry_dupe_norm = {**base_entry, "install_aliases": [r"locks\dummy.txt"]}
        self.assertTrue(self.checker.validate_manifest_entry(entry_dupe_norm))

        entry_dupe_aliases = {**base_entry, "install_aliases": ["path/a.txt", r"path\a.txt"]}
        self.assertTrue(self.checker.validate_manifest_entry(entry_dupe_aliases))

    def test_manifest_install_targets_are_unique_after_separator_normalization(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            manifest_dir = temp_root / "requirements" / "locks"
            manifest_dir.mkdir(parents=True)
            entries = [
                {
                    "output": "first.txt",
                    "install_aliases": [
                        {
                            "alias": "runtime/lock.txt",
                            "consumer": "Dockerfile",
                            "context": "container-build",
                        }
                    ],
                    "inputs": ["first.in"],
                    "compile_args": ["first.in"],
                },
                {
                    "output": "second.txt",
                    "install_aliases": [
                        {
                            "alias": r"runtime\lock.txt",
                            "consumer": "Dockerfile",
                            "context": "container-build",
                        }
                    ],
                    "inputs": ["second.in"],
                    "compile_args": ["second.in"],
                },
            ]
            (manifest_dir / "manifest.json").write_text(
                json.dumps({"uv_version": "0.12.18", "locks": entries}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(self.checker.ContractError, "install target"):
                self.checker.load_manifest(temp_root)

    def test_manifest_rejects_duplicate_json_keys(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            manifest_dir = temp_root / "requirements" / "locks"
            manifest_dir.mkdir(parents=True)
            bad_json = '{"uv_version": "0.12.18", "uv_version": "0.12.18", "locks": []}'
            (manifest_dir / "manifest.json").write_text(bad_json, encoding="utf-8")
            with self.assertRaises(self.checker.ContractError):
                self.checker.load_manifest(temp_root)

    def test_manifest_install_alias_must_be_bound_object(self) -> None:
        base_entry = {
            "output": "dummy.txt",
            "inputs": ["dummy.in"],
            "compile_args": ["dummy.in"],
        }
        # Flat string alias should be rejected under new schema
        entry_flat = {**base_entry, "install_aliases": ["path/alias.txt"]}
        self.assertTrue(self.checker.validate_manifest_entry(entry_flat))

        # Missing consumer
        entry_no_consumer = {
            **base_entry,
            "install_aliases": [{"alias": "path/alias.txt", "context": "container-build"}],
        }
        self.assertTrue(self.checker.validate_manifest_entry(entry_no_consumer))

        # Missing context/provenance
        entry_no_ctx = {
            **base_entry,
            "install_aliases": [{"alias": "path/alias.txt", "consumer": "Dockerfile"}],
        }
        self.assertTrue(self.checker.validate_manifest_entry(entry_no_ctx))

    def test_manifest_install_alias_rejects_traversal_and_windows_paths(self) -> None:
        base_entry = {
            "output": "dummy.txt",
            "inputs": ["dummy.in"],
            "compile_args": ["dummy.in"],
        }
        for bad_alias in (
            "../../outside.txt",
            "core/../../outside.txt",
            r"..\..\outside.txt",
            "C:/path/lock.txt",
            r"C:\path\lock.txt",
            "D:/lock.txt",
            "/etc/passwd.txt",
            "/var/tmp/lock.txt",  # noqa: S108
        ):
            with self.subTest(alias=bad_alias):
                entry = {
                    **base_entry,
                    "install_aliases": [
                        {
                            "alias": bad_alias,
                            "consumer": "Dockerfile",
                            "context": "container-build",
                        }
                    ],
                }
                self.assertTrue(self.checker.validate_manifest_entry(entry))

    def test_manifest_install_alias_consumers_must_be_repo_relative(self) -> None:
        base_entry = {
            "output": "dummy.txt",
            "inputs": ["dummy.in"],
            "compile_args": ["dummy.in"],
        }
        bad_consumers = (
            "../Dockerfile",
            r"..\Dockerfile",
            "/etc/passwd",
            "C:/repo/Dockerfile",
            r"C:\repo\Dockerfile",
            r"C:repo\Dockerfile",
            r"\\server\share\Dockerfile",
            "https://example.invalid/Dockerfile",
        )
        for consumer in bad_consumers:
            with self.subTest(consumer=consumer):
                entry = {
                    **base_entry,
                    "install_aliases": [
                        {
                            "alias": "runtime/lock.txt",
                            "consumer": consumer,
                            "context": "container-build",
                        }
                    ],
                }
                problems = self.checker.validate_manifest_entry(entry)
                self.assertTrue(any("consumer path" in problem for problem in problems))

        entry_list = {
            **base_entry,
            "install_aliases": [
                {
                    "alias": "runtime/lock.txt",
                    "consumers": ["Dockerfile", "C:/repo/Dockerfile"],
                    "context": "container-build",
                }
            ],
        }
        problems = self.checker.validate_manifest_entry(entry_list)
        self.assertTrue(any("consumer path" in problem for problem in problems))


class RepositoryContractTests(unittest.TestCase):
    checker: Any

    @classmethod
    def setUpClass(cls) -> None:
        cls.checker = load_checker()

    def test_tracked_consumer_paths_fails_closed_on_called_process_error(self) -> None:
        with mock.patch(
            "subprocess.run",
            side_effect=subprocess.CalledProcessError(1, ["git", "ls-files"]),
        ):
            with self.assertRaises(self.checker.ContractError):
                self.checker.tracked_consumer_paths(ROOT)

    def test_tracked_consumer_paths_fails_closed_on_os_error(self) -> None:
        with mock.patch("subprocess.run", side_effect=OSError("disk error")):
            with self.assertRaises(self.checker.ContractError):
                self.checker.tracked_consumer_paths(ROOT)

    def test_check_fails_closed_when_git_ls_files_fails(self) -> None:
        with mock.patch(
            "subprocess.run",
            side_effect=subprocess.CalledProcessError(1, ["git", "ls-files"]),
        ):
            exit_code = self.checker.check(ROOT)
            self.assertNotEqual(exit_code, 0)

    def test_nox_sessions_respect_package_python_bounds(self) -> None:
        tree = ast.parse((ROOT / "noxfile.py").read_text(encoding="utf-8"))
        session_pythons: dict[str, str | None] = {}
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in node.decorator_list:
                if not isinstance(decorator, ast.Call):
                    continue
                if not isinstance(decorator.func, ast.Attribute):
                    continue
                if not isinstance(decorator.func.value, ast.Name):
                    continue
                if decorator.func.value.id != "nox" or decorator.func.attr != "session":
                    continue
                keywords = {keyword.arg: keyword.value for keyword in decorator.keywords}
                name_node = keywords.get("name")
                if not isinstance(name_node, ast.Constant) or not isinstance(name_node.value, str):
                    continue
                python_node = keywords.get("python")
                python_value = (
                    python_node.value
                    if isinstance(python_node, ast.Constant) and isinstance(python_node.value, str)
                    else None
                )
                session_pythons[name_node.value] = python_value

        # vmaf-roi-score allows Python 3.10 to 3.14 since ADR-1528, so its
        # session uses the CI interpreter series. The ensemble kit's only test
        # is a shell script: its session creates no venv and pins no Python.
        self.assertEqual(session_pythons["roi_score"], "3.14")
        self.assertIsNone(session_pythons["ensemble_kit"])

    def test_nox_consumed_locks_have_no_python_platform_and_are_universal(self) -> None:
        manifest = self.checker.load_manifest(ROOT)
        tree = ast.parse((ROOT / "noxfile.py").read_text(encoding="utf-8"))
        installed_locks: set[str] = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if isinstance(node.func, ast.Attribute) and node.func.attr == "install":
                for idx, arg in enumerate(node.args):
                    if (
                        isinstance(arg, ast.Constant)
                        and arg.value == "-r"
                        and idx + 1 < len(node.args)
                    ):
                        next_arg = node.args[idx + 1]
                        if isinstance(next_arg, ast.Constant) and isinstance(next_arg.value, str):
                            installed_locks.add(next_arg.value)

        self.assertGreaterEqual(len(installed_locks), 4)
        for entry in manifest["locks"]:
            if entry["output"] in installed_locks:
                compile_args = entry.get("compile_args", [])
                self.assertNotIn(
                    "--python-platform",
                    compile_args,
                    f"Nox-consumed lock {entry['output']} must not specify --python-platform",
                )
                self.assertIn(
                    "--universal",
                    compile_args,
                    f"Nox-consumed lock {entry['output']} must specify --universal",
                )

    @staticmethod
    def _extract_lock_pythons(manifest: dict[str, Any]) -> dict[str, str]:
        lock_pythons: dict[str, str] = {}
        for entry in manifest["locks"]:
            compile_args = entry.get("compile_args", [])
            if "--python-version" in compile_args:
                idx = compile_args.index("--python-version")
                if idx + 1 < len(compile_args):
                    lock_pythons[entry["output"]] = compile_args[idx + 1]
        return lock_pythons

    @staticmethod
    def _session_info(node: ast.AST) -> tuple[str, str | None] | None:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return None
        for decorator in node.decorator_list:
            if not (isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute)):
                continue
            if not (
                isinstance(decorator.func.value, ast.Name)
                and decorator.func.value.id == "nox"
                and decorator.func.attr == "session"
            ):
                continue
            keywords = {keyword.arg: keyword.value for keyword in decorator.keywords}
            name_node = keywords.get("name")
            if not isinstance(name_node, ast.Constant) or not isinstance(name_node.value, str):
                continue
            session_name = name_node.value
            python_node = keywords.get("python")
            python_value = (
                python_node.value
                if isinstance(python_node, ast.Constant) and isinstance(python_node.value, str)
                else None
            )
            return session_name, python_value
        return None

    @staticmethod
    def _extract_installed_locks(node: ast.AST) -> list[str]:
        session_locks: list[str] = []
        for sub in ast.walk(node):
            if (
                isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and sub.func.attr == "install"
            ):
                for idx, arg in enumerate(sub.args):
                    if (
                        isinstance(arg, ast.Constant)
                        and arg.value == "-r"
                        and idx + 1 < len(sub.args)
                    ):
                        next_arg = sub.args[idx + 1]
                        if isinstance(next_arg, ast.Constant) and isinstance(next_arg.value, str):
                            session_locks.append(next_arg.value)
        return session_locks

    def test_nox_sessions_and_locks_exact_python_agreement(self) -> None:
        manifest = self.checker.load_manifest(ROOT)
        tree = ast.parse((ROOT / "noxfile.py").read_text(encoding="utf-8"))
        lock_pythons = self._extract_lock_pythons(manifest)

        for node in tree.body:
            info = self._session_info(node)
            if not info:
                continue
            session_name, python_value = info
            session_locks = self._extract_installed_locks(node)
            if not session_locks:
                continue
            pkg_locks = [
                loc for loc in session_locks if loc != "requirements/locks/package-build.txt"
            ]
            target_lock = pkg_locks[0] if pkg_locks else session_locks[0]
            expected_python = lock_pythons.get(target_lock)
            self.assertIsNotNone(
                python_value,
                f"Session {session_name} must explicitly pin python version to agree with lock {target_lock}",
            )
            self.assertEqual(
                python_value,
                expected_python,
                f"Session {session_name} python {python_value} does not agree with lock {target_lock} python {expected_python}",
            )

    def test_ensemble_kit_lock_has_no_unconditional_nvidia_triton_residue(self) -> None:
        lock_path = ROOT / "tools/ensemble-training-kit/requirements-dev-lock.txt"
        if not lock_path.exists():
            self.skipTest("ensemble lock not yet generated")
        content = lock_path.read_text(encoding="utf-8")
        for line in content.splitlines():
            line_str = line.strip()
            if line_str.startswith("triton=="):
                self.assertIn(
                    "sys_platform == 'linux'",
                    line_str,
                    f"triton in ensemble lock must have sys_platform == 'linux' marker: {line_str}",
                )
            if line_str.startswith("cuda-bindings=="):
                self.assertIn(
                    "sys_platform == 'linux'",
                    line_str,
                    f"cuda-bindings in ensemble lock must have sys_platform == 'linux' marker: {line_str}",
                )

    def test_tracked_consumer_paths_distinguishes_docs_from_container_recipes(self) -> None:
        paths = self.checker.tracked_consumer_paths(ROOT)
        # Markdown / docs should NOT be included
        self.assertNotIn(Path("docs/adr/by-tag/containerfile.md"), paths)
        self.assertNotIn(Path("changelog.d/fixed/containerfile-dpkg-gitam-bash.md"), paths)
        self.assertNotIn(Path("changelog.d/fixed/containerfile-post-rename-sweep.md"), paths)
        # Real Dockerfile and Containerfile variants MUST be included
        self.assertIn(Path("Dockerfile"), paths)
        self.assertIn(Path("docker/Dockerfile.production"), paths)
        self.assertIn(Path("dev/Containerfile"), paths)
        self.assertIn(Path("dev/Containerfile.runner"), paths)
        self.assertIn(Path("docker/dev/ubuntu-26.04.Dockerfile"), paths)
        self.assertIn(Path("docker/dev/alpine-3.20.Dockerfile"), paths)
        self.assertIn(Path("mcp-server/vmaf-mcp/Dockerfile"), paths)
        self.assertIn(Path(".devcontainer/Dockerfile.praetor"), paths)

    def test_out_of_tree_cli_check_passes_from_unrelated_cwd(self) -> None:
        """The lock checker passes when run from an unrelated working directory."""
        with tempfile.TemporaryDirectory() as temp_dir:
            result = subprocess.run(  # noqa: S603
                [sys.executable, str(CHECKER), "--root", str(ROOT), "check"],
                cwd=temp_dir,
                capture_output=True,
                text=True,
                check=False,
                timeout=SCRIPT_TIMEOUT_S,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("python dependency locks: OK", result.stdout)

    def test_out_of_tree_local_source_resolution_without_global_chdir(self) -> None:
        # Bare name 'ai' must resolve against explicit ROOT even if current working directory has no 'ai'
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            self.assertFalse((temp_path / "ai").exists())
            findings = self.checker.scan_install_commands(
                Path(".github/workflows/example.yml"),
                "run: pip install --no-deps --no-build-isolation -e ai\n",
                root=ROOT,
            )
            self.assertEqual(findings, [])
            bad_findings = self.checker.scan_install_commands(
                Path(".github/workflows/example.yml"),
                "run: pip install --no-deps --no-build-isolation -e nonexistent-package\n",
                root=ROOT,
            )
            self.assertEqual(len(bad_findings), 1)

    def test_local_source_check_resolves_against_explicit_root(self) -> None:
        self.assertTrue(self.checker._is_local_source("ai", root=ROOT))
        self.assertTrue(self.checker._is_local_source(".", root=ROOT))
        self.assertTrue(self.checker._is_local_source("./ai", root=ROOT))
        self.assertFalse(self.checker._is_local_source("malicious-pkg", root=ROOT))
        self.assertFalse(self.checker._is_local_source("https://evil.com/pkg", root=ROOT))
        self.assertFalse(self.checker._is_local_source("git@github.com:evil/pkg.git", root=ROOT))

    def test_build_lock_input_excludes_installer_tooling(self) -> None:
        build_in = (ROOT / "requirements/locks/build.in").read_text(encoding="utf-8")
        build_txt = (ROOT / "requirements/locks/build.txt").read_text(encoding="utf-8")
        # Build lanes bootstrap meson and ninja; pip is installer tooling and must not be pinned
        # in the build lock to avoid conflicting with Debian/runner-managed pip packages.
        self.assertNotIn("pip==", build_in)
        self.assertNotIn("pip==", build_txt)
        self.assertIn("meson==", build_in)
        self.assertIn("ninja==", build_in)
        self.assertIn("meson==", build_txt)
        self.assertIn("ninja==", build_txt)

    def _assert_dockerfile_python_contract(self, dockerfile: str) -> None:
        self.assertIn("python3 -m venv /opt/vmaf-venv", dockerfile)
        self.assertEqual(
            dockerfile.count("/opt/vmaf-venv/bin/pip install"),
            2,
            "Both Python installs in Dockerfile must use /opt/vmaf-venv/bin/pip install",
        )
        self.assertIn(
            "/opt/vmaf-venv/bin/pip install --no-cache-dir --require-hashes \\\n"
            "        -r /vmaf/requirements/locks/package-build.txt",
            dockerfile,
        )
        self.assertIn(
            "/opt/vmaf-venv/bin/pip install --no-cache-dir --no-build-isolation --require-hashes \\\n"
            "        -r /vmaf/python/requirements-lock.txt",
            dockerfile,
        )
        self.assertIn('ENV PATH="/opt/vmaf-venv/bin:${PATH}"', dockerfile)
        self.assertNotIn("--break-system-packages", dockerfile)

    def test_root_dockerfile_isolates_python_in_virtualenv(self) -> None:
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        self._assert_dockerfile_python_contract(dockerfile)
        # Ensure scan_install_commands detects no violations in Dockerfile
        findings = self.checker.scan_install_commands(Path("Dockerfile"), dockerfile, root=ROOT)
        self.assertEqual(findings, [])

    def test_root_dockerfile_contract_mutations_rejected(self) -> None:
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        # Mutation 1: Reverting invocation 1 to system pip
        mut_inv1 = dockerfile.replace(
            "/opt/vmaf-venv/bin/pip install --no-cache-dir --require-hashes \\\n"
            "        -r /vmaf/requirements/locks/package-build.txt",
            "pip install --no-cache-dir --require-hashes \\\n"
            "        -r /vmaf/requirements/locks/package-build.txt",
        )
        with self.assertRaises(AssertionError):
            self._assert_dockerfile_python_contract(mut_inv1)

        # Mutation 2: Reverting invocation 2 to system pip
        mut_inv2 = dockerfile.replace(
            "/opt/vmaf-venv/bin/pip install --no-cache-dir --no-build-isolation --require-hashes \\\n"
            "        -r /vmaf/python/requirements-lock.txt",
            "pip install --no-cache-dir --no-build-isolation --require-hashes \\\n"
            "        -r /vmaf/python/requirements-lock.txt",
        )
        with self.assertRaises(AssertionError):
            self._assert_dockerfile_python_contract(mut_inv2)

        # Mutation 3: Reverting ENV PATH
        mut_path = dockerfile.replace(
            'ENV PATH="/opt/vmaf-venv/bin:${PATH}"',
            'ENV PATH="/usr/local/bin:${PATH}"',
        )
        with self.assertRaises(AssertionError):
            self._assert_dockerfile_python_contract(mut_path)

        # Mutation 4: Reverting virtualenv creation
        mut_venv = dockerfile.replace("python3 -m venv /opt/vmaf-venv && \\\n    ", "")
        with self.assertRaises(AssertionError):
            self._assert_dockerfile_python_contract(mut_venv)

    def test_repository_contract_is_current(self) -> None:
        """The repository satisfies the Python dependency lock contract."""
        result = subprocess.run(  # noqa: S603
            [sys.executable, str(CHECKER), "--root", str(ROOT), "check"],
            text=True,
            capture_output=True,
            check=False,
            timeout=SCRIPT_TIMEOUT_S,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class WorkflowCheckoutOrderingTests(unittest.TestCase):
    checker: Any

    @classmethod
    def setUpClass(cls) -> None:
        cls.checker = load_checker()

    def test_workflow_checkout_ordering_enforced_across_repository(self) -> None:
        workflows = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
        self.assertGreaterEqual(len(workflows), 30)
        for workflow in workflows:
            text = workflow.read_text(encoding="utf-8")
            findings = self.checker.scan_workflow_checkout_ordering(workflow, text, root=ROOT)
            self.assertEqual(
                findings,
                [],
                f"Workflow {workflow.name} consumes repo resources before actions/checkout: {findings}",
            )

    def test_precheckout_requirements_lockfile_rejected(self) -> None:
        text = """
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - name: Install
        run: python -m pip install --require-hashes -r requirements/locks/build.txt
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1
"""
        findings = self.checker.scan_workflow_checkout_ordering(
            Path(".github/workflows/test.yml"), text, root=ROOT
        )
        self.assertEqual(len(findings), 1)
        self.assertIn(
            "consumes repo-local requirements file 'requirements/locks/build.txt'", findings[0]
        )

    def test_no_checkout_requirements_lockfile_rejected(self) -> None:
        text = """
jobs:
  sbom:
    runs-on: ubuntu-latest
    steps:
      - name: Prepare
        run: python -m pip install --require-hashes -r mcp-server/vmaf-mcp/requirements-runtime-lock.txt
"""
        findings = self.checker.scan_workflow_checkout_ordering(
            Path(".github/workflows/supply-chain.yml"), text, root=ROOT
        )
        self.assertEqual(len(findings), 1)
        self.assertIn(
            "consumes repo-local requirements file 'mcp-server/vmaf-mcp/requirements-runtime-lock.txt'",
            findings[0],
        )

    def test_precheckout_helper_file_rejected(self) -> None:
        text = """
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - name: Load config
        run: scripts/ci/load-build-config.sh >> "$GITHUB_ENV"
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1
"""
        findings = self.checker.scan_workflow_checkout_ordering(
            Path(".github/workflows/test.yml"), text, root=ROOT
        )
        self.assertEqual(len(findings), 1)
        self.assertIn(
            "consumes repo-local helper file 'scripts/ci/load-build-config.sh'", findings[0]
        )

    def test_precheckout_editable_package_rejected(self) -> None:
        text = """
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - name: Install editable
        run: pip install --no-deps --no-build-isolation -e .
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1
"""
        findings = self.checker.scan_workflow_checkout_ordering(
            Path(".github/workflows/test.yml"), text, root=ROOT
        )
        self.assertEqual(len(findings), 1)
        self.assertIn("consumes repo-local editable target '.'", findings[0])

    def test_precheckout_non_pip_dash_c_accepted(self) -> None:
        # -c is jq's and bash's own flag, not a pip constraint file.
        text = """
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - name: Compact JSON
        run: echo "$PAYLOAD" | jq -c . > out.json
      - name: Shell
        run: bash -c "echo ok" && grep -c x -r .
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1
"""
        findings = self.checker.scan_workflow_checkout_ordering(
            Path(".github/workflows/test.yml"), text, root=ROOT
        )
        self.assertEqual(findings, [])

    def test_precheckout_pip_tool_constraint_rejected(self) -> None:
        # A pip-like tool other than pip install still reads its -r / -c file.
        text = """
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - name: Sync
        run: echo start && uv pip sync -c requirements/locks/build.txt requirements/locks/build.txt
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1
"""
        findings = self.checker.scan_workflow_checkout_ordering(
            Path(".github/workflows/test.yml"), text, root=ROOT
        )
        self.assertEqual(len(findings), 1)
        self.assertIn(
            "consumes repo-local requirements file 'requirements/locks/build.txt'", findings[0]
        )

    def test_precheckout_local_action_rejected(self) -> None:
        text = """
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: ./.github/actions/setup-build
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1
"""
        findings = self.checker.scan_workflow_checkout_ordering(
            Path(".github/workflows/test.yml"), text, root=ROOT
        )
        self.assertEqual(len(findings), 1)
        self.assertIn("consumes local action './.github/actions/setup-build'", findings[0])

    def test_post_checkout_consumers_accepted(self) -> None:
        text = """
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1
      - name: Load config
        run: scripts/ci/load-build-config.sh >> "$GITHUB_ENV"
      - name: Install
        run: python -m pip install --require-hashes -r requirements/locks/build.txt
      - name: Editable
        run: pip install --no-deps --no-build-isolation -e .
"""
        findings = self.checker.scan_workflow_checkout_ordering(
            Path(".github/workflows/test.yml"), text, root=ROOT
        )
        self.assertEqual(findings, [])

    def test_fallback_parser_detects_precheckout_violations(self) -> None:
        text = """
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - name: Run script
        run: scripts/ci/load-build-config.sh
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
"""
        with mock.patch.object(self.checker, "yaml", None):
            findings = self.checker.scan_workflow_checkout_ordering(
                Path(".github/workflows/test.yml"), text, root=ROOT
            )
            self.assertEqual(len(findings), 1)
            self.assertIn("consumes repo-local helper file", findings[0])

    def test_fallback_parser_fails_closed_on_flow_style_steps(self) -> None:
        text = """
jobs:
  test:
    runs-on: ubuntu-latest
    steps: [{run: scripts/ci/load-build-config.sh}, {uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1}]
"""
        pyyaml_findings = self.checker.scan_workflow_checkout_ordering(
            Path(".github/workflows/test.yml"), text, root=ROOT
        )
        self.assertEqual(len(pyyaml_findings), 1)
        self.assertIn("consumes repo-local helper file", pyyaml_findings[0])
        with mock.patch.object(self.checker, "yaml", None):
            with self.assertRaisesRegex(self.checker.ContractError, "unsupported flow-style steps"):
                self.checker.scan_workflow_checkout_ordering(
                    Path(".github/workflows/test.yml"), text, root=ROOT
                )

    def test_fallback_parser_fails_closed_on_flow_style_jobs(self) -> None:
        text = """
jobs: {test: {runs-on: ubuntu-latest, steps: [{run: scripts/ci/load-build-config.sh}, {uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1}]}}
"""
        pyyaml_findings = self.checker.scan_workflow_checkout_ordering(
            Path(".github/workflows/test.yml"), text, root=ROOT
        )
        self.assertEqual(len(pyyaml_findings), 1)
        self.assertIn("consumes repo-local helper file", pyyaml_findings[0])
        with mock.patch.object(self.checker, "yaml", None):
            with self.assertRaisesRegex(self.checker.ContractError, "unsupported flow-style jobs"):
                self.checker.scan_workflow_checkout_ordering(
                    Path(".github/workflows/test.yml"), text, root=ROOT
                )

    def test_fallback_parser_fails_closed_on_flow_style_step_mapping(self) -> None:
        text = """
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - {run: scripts/ci/load-build-config.sh}
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
"""
        pyyaml_findings = self.checker.scan_workflow_checkout_ordering(
            Path(".github/workflows/test.yml"), text, root=ROOT
        )
        self.assertEqual(len(pyyaml_findings), 1)
        with mock.patch.object(self.checker, "yaml", None):
            with self.assertRaisesRegex(self.checker.ContractError, "flow-style step mapping"):
                self.checker.scan_workflow_checkout_ordering(
                    Path(".github/workflows/test.yml"), text, root=ROOT
                )

    def test_fallback_parser_fails_closed_on_inline_job_mapping(self) -> None:
        text = """
jobs:
  safe:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
  test: {runs-on: ubuntu-latest, steps: [{run: scripts/ci/load-build-config.sh}]}
"""
        pyyaml_findings = self.checker.scan_workflow_checkout_ordering(
            Path(".github/workflows/test.yml"), text, root=ROOT
        )
        self.assertEqual(len(pyyaml_findings), 1)
        with mock.patch.object(self.checker, "yaml", None):
            with self.assertRaisesRegex(self.checker.ContractError, "inline job mapping"):
                self.checker.scan_workflow_checkout_ordering(
                    Path(".github/workflows/test.yml"), text, root=ROOT
                )

    def test_fallback_parser_fails_closed_on_inline_checkout_with(self) -> None:
        templates = (
            """
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
        with: {repository: evil/repository}
      - run: scripts/ci/load-build-config.sh
""",
            """
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - with: {repository: evil/repository}
        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
      - run: scripts/ci/load-build-config.sh
""",
        )
        for text in templates:
            pyyaml_findings = self.checker.scan_workflow_checkout_ordering(
                Path(".github/workflows/test.yml"), text, root=ROOT
            )
            self.assertEqual(len(pyyaml_findings), 1)
            with mock.patch.object(self.checker, "yaml", None):
                with self.assertRaisesRegex(self.checker.ContractError, "flow-style checkout with"):
                    self.checker.scan_workflow_checkout_ordering(
                        Path(".github/workflows/test.yml"), text, root=ROOT
                    )

    def _scan_both_modes(self, path: Path, text: str) -> tuple[list[str], list[str]]:
        pyyaml_findings = self.checker.scan_workflow_checkout_ordering(path, text, root=ROOT)
        with mock.patch.object(self.checker, "yaml", None):
            fallback_findings = self.checker.scan_workflow_checkout_ordering(path, text, root=ROOT)
        return pyyaml_findings, fallback_findings

    def test_quoted_jobs_job_and_steps_keys_match_pyyaml(self) -> None:
        templates = (
            """
{quote}jobs{quote}:
  {quote}test{quote}:
    runs-on: ubuntu-latest
    {quote}steps{quote}:
      - name: Load config
        run: scripts/ci/load-build-config.sh
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
""",
            """
{quote}jobs{quote}:
  {quote}test{quote}:
    runs-on: ubuntu-latest
    {quote}steps{quote}:
      - {quote}name{quote}: Load config
        {quote}run{quote}: scripts/ci/load-build-config.sh
      - {quote}uses{quote}: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
""",
        )
        for template in templates:
            for quote in ('"', "'"):
                text = template.format(quote=quote)
                pyyaml_res, fallback_res = self._scan_both_modes(
                    Path(".github/workflows/test.yml"), text
                )
                self.assertEqual(fallback_res, pyyaml_res)
                self.assertEqual(len(fallback_res), 1)
                self.assertIn("consumes repo-local helper file", fallback_res[0])

    def test_spoofed_or_unpinned_checkout_rejected_both_modes(self) -> None:
        template = """
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: {uses}
      - name: Load config
        run: scripts/ci/load-build-config.sh
"""
        invalid_uses = [
            "spoofed/actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
            "actions/checkout-spoof@3d3c42e5aac5ba805825da76410c181273ba90b1",
            "evil-actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
            "actions/checkout@v4",
            "actions/checkout@3d3c42",
            "actions/checkout@master",
        ]
        for uses in invalid_uses:
            text = template.format(uses=uses)
            pyyaml_res, fallback_res = self._scan_both_modes(
                Path(".github/workflows/test.yml"), text
            )
            self.assertEqual(len(pyyaml_res), 1, f"PyYAML accepted invalid uses: {uses}")
            self.assertEqual(len(fallback_res), 1, f"Fallback accepted invalid uses: {uses}")
            self.assertIn("consumes repo-local helper file", pyyaml_res[0])
            self.assertIn("consumes repo-local helper file", fallback_res[0])

        valid_text = template.format(
            uses="actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
        )
        pyyaml_res, fallback_res = self._scan_both_modes(
            Path(".github/workflows/test.yml"), valid_text
        )
        self.assertEqual(pyyaml_res, [])
        self.assertEqual(fallback_res, [])

    def test_foreign_repository_checkout_rejected_both_modes(self) -> None:
        template = """
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
        with:
          repository: {repo}
      - name: Load config
        run: scripts/ci/load-build-config.sh
"""
        foreign_repos = ["foreign/repo", "vidiko/pelorus", "Netflix/vmaf", "evil/checkout"]
        for repo in foreign_repos:
            text = template.format(repo=repo)
            pyyaml_res, fallback_res = self._scan_both_modes(
                Path(".github/workflows/test.yml"), text
            )
            self.assertEqual(len(pyyaml_res), 1, f"PyYAML accepted foreign repo: {repo}")
            self.assertEqual(len(fallback_res), 1, f"Fallback accepted foreign repo: {repo}")
            self.assertIn("consumes repo-local helper file", pyyaml_res[0])
            self.assertIn("consumes repo-local helper file", fallback_res[0])

        for local_repo in ["${{ github.repository }}", "vidiko/vmafx", "vmafx/vmafx"]:
            valid_text = template.format(repo=local_repo)
            pyyaml_res, fallback_res = self._scan_both_modes(
                Path(".github/workflows/test.yml"), valid_text
            )
            self.assertEqual(pyyaml_res, [], f"PyYAML rejected local repo: {local_repo}")
            self.assertEqual(fallback_res, [], f"Fallback rejected local repo: {local_repo}")

    def test_conditional_checkout_rejected_both_modes(self) -> None:
        template = """
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
        if: {cond}
      - name: Install
        run: python -m pip install --require-hashes -r requirements/locks/build.txt
"""
        conditions = [
            "github.event_name == 'push'",
            "always()",
            "true",
            "success()",
            "${{ github.event_name == 'pull_request' }}",
        ]
        for cond in conditions:
            text = template.format(cond=cond)
            pyyaml_res, fallback_res = self._scan_both_modes(
                Path(".github/workflows/test.yml"), text
            )
            self.assertEqual(len(pyyaml_res), 1, f"PyYAML accepted conditional checkout: {cond}")
            self.assertEqual(
                len(fallback_res), 1, f"Fallback accepted conditional checkout: {cond}"
            )
            self.assertIn("consumes repo-local requirements file", pyyaml_res[0])
            self.assertIn("consumes repo-local requirements file", fallback_res[0])

    def test_continue_on_error_checkout_rejected_both_modes(self) -> None:
        template = """
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
        continue-on-error: {coe}
      - name: Install
        run: python -m pip install --require-hashes -r requirements/locks/build.txt
"""
        truthy_values = ["true", "True", "yes", "1", "${{ matrix.experimental }}"]
        for coe in truthy_values:
            text = template.format(coe=coe)
            pyyaml_res, fallback_res = self._scan_both_modes(
                Path(".github/workflows/test.yml"), text
            )
            self.assertEqual(
                len(pyyaml_res), 1, f"PyYAML accepted continue-on-error checkout: {coe}"
            )
            self.assertEqual(
                len(fallback_res), 1, f"Fallback accepted continue-on-error checkout: {coe}"
            )
            self.assertIn("consumes repo-local requirements file", pyyaml_res[0])
            self.assertIn("consumes repo-local requirements file", fallback_res[0])

        valid_text = template.format(coe="false")
        pyyaml_res, fallback_res = self._scan_both_modes(
            Path(".github/workflows/test.yml"), valid_text
        )
        self.assertEqual(pyyaml_res, [])
        self.assertEqual(fallback_res, [])

    def test_subdirectory_path_checkout_rejected_both_modes(self) -> None:
        template = """
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
        with:
          path: {path}
      - name: Install
        run: python -m pip install --require-hashes -r requirements/locks/build.txt
"""
        subdirs = ["sub/directory", ".ci/pelorus", "nested", "./sub"]
        for path in subdirs:
            text = template.format(path=path)
            pyyaml_res, fallback_res = self._scan_both_modes(
                Path(".github/workflows/test.yml"), text
            )
            self.assertEqual(len(pyyaml_res), 1, f"PyYAML accepted subdirectory path: {path}")
            self.assertEqual(len(fallback_res), 1, f"Fallback accepted subdirectory path: {path}")
            self.assertIn("consumes repo-local requirements file", pyyaml_res[0])
            self.assertIn("consumes repo-local requirements file", fallback_res[0])

        for root_path in [".", "./", '""']:
            valid_text = template.format(path=root_path)
            pyyaml_res, fallback_res = self._scan_both_modes(
                Path(".github/workflows/test.yml"), valid_text
            )
            self.assertEqual(pyyaml_res, [], f"PyYAML rejected root path: {root_path}")
            self.assertEqual(fallback_res, [], f"Fallback rejected root path: {root_path}")

    def test_folded_yaml_run_split_flags_detected_both_modes(self) -> None:
        text_folded = """
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - name: Install
        run: >
          python -m pip install --require-hashes -r
          requirements/locks/build.txt
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
"""
        text_folded_chomp = """
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - name: Install
        run: >-
          python -m pip install
          --require-hashes
          -r
          requirements/locks/build.txt
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
"""
        for text in [text_folded, text_folded_chomp]:
            pyyaml_res, fallback_res = self._scan_both_modes(
                Path(".github/workflows/test.yml"), text
            )
            self.assertEqual(len(pyyaml_res), 1)
            self.assertEqual(len(fallback_res), 1)
            self.assertIn(
                "consumes repo-local requirements file 'requirements/locks/build.txt'",
                pyyaml_res[0],
            )
            self.assertIn(
                "consumes repo-local requirements file 'requirements/locks/build.txt'",
                fallback_res[0],
            )

    def test_joined_pip_options_and_local_sources_rejected_both_modes(self) -> None:
        template = """
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - name: Install
        run: {cmd}
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
"""
        cases = [
            (
                "python -m pip install --require-hashes -rrequirements/locks/build.txt",
                "consumes repo-local requirements file 'requirements/locks/build.txt'",
            ),
            (
                "pip install --no-deps --no-build-isolation -eai",
                "consumes repo-local editable target 'ai'",
            ),
            (
                "pip install --no-build-isolation ai",
                "consumes repo-local source target 'ai'",
            ),
            (
                "pip install --no-deps --no-build-isolation ai",
                "consumes repo-local source target 'ai'",
            ),
        ]
        for cmd, expected in cases:
            text = template.format(cmd=cmd)
            pyyaml_res, fallback_res = self._scan_both_modes(
                Path(".github/workflows/test.yml"), text
            )
            self.assertEqual(len(pyyaml_res), 1, f"PyYAML failed to detect: {cmd}")
            self.assertEqual(len(fallback_res), 1, f"Fallback failed to detect: {cmd}")
            self.assertIn(expected, pyyaml_res[0])
            self.assertIn(expected, fallback_res[0])

    def test_post_checkout_joined_pip_options_and_local_sources_accepted_both_modes(self) -> None:
        template = """
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
      - name: Install
        run: {cmd}
"""
        cmds = [
            "python -m pip install --require-hashes -rrequirements/locks/build.txt",
            "pip install --no-deps --no-build-isolation -eai",
            "pip install --no-build-isolation ai",
            "pip install --no-deps --no-build-isolation ai",
        ]
        for cmd in cmds:
            text = template.format(cmd=cmd)
            pyyaml_res, fallback_res = self._scan_both_modes(
                Path(".github/workflows/test.yml"), text
            )
            self.assertEqual(pyyaml_res, [], f"PyYAML false positive on post-checkout: {cmd}")
            self.assertEqual(fallback_res, [], f"Fallback false positive on post-checkout: {cmd}")

    def test_malformed_yaml_fails_closed_with_pyyaml(self) -> None:
        self.assertIsNotNone(self.checker.yaml)
        malformed_texts = [
            "jobs:\n  test:\n    steps:\n      - uses: [unclosed bracket",
            "jobs:\n  test:\n    steps:\n      bad indentation:\n   key: val",
            "not a mapping at top level",
            "jobs: 'not a mapping'",
        ]
        for bad_yaml in malformed_texts:
            with self.assertRaises(self.checker.ContractError):
                self.checker.scan_workflow_checkout_ordering(
                    Path(".github/workflows/test.yml"), bad_yaml, root=ROOT
                )

    def test_repository_workflows_enforced_in_fallback_mode(self) -> None:
        workflows = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
        self.assertGreaterEqual(len(workflows), 30)
        with mock.patch.object(self.checker, "yaml", None):
            for workflow in workflows:
                text = workflow.read_text(encoding="utf-8")
                findings = self.checker.scan_workflow_checkout_ordering(workflow, text, root=ROOT)
                self.assertEqual(
                    findings,
                    [],
                    f"Fallback parser reported false-positive on {workflow.name}: {findings}",
                )


PYPROJECT = """[project]
name = "vmafx-demo"
version = "1.0.0"
dependencies = ["numpy>=2.5.3"]

[tool.demo]
version = "7"
"""


class UvVersionEchoTests(unittest.TestCase):
    """A guide that restates the uv version goes stale on the next uv update."""

    checker: Any

    @classmethod
    def setUpClass(cls) -> None:
        cls.checker = load_checker()

    def test_overlong_line_is_refused_not_skipped(self) -> None:
        limit = self.checker.MAX_GUIDE_LINE_LENGTH
        text = "uv 0.13.1 " + "x" * limit + "\n"
        problems = self.checker.scan_uv_version_echo(Path("docs/guide.md"), text)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("docs/guide.md:1:", problems[0])
        self.assertIn("exceeds the scan limit", problems[0])

    def test_planted_restated_version_is_refused(self) -> None:
        text = "1. x\n   - Pinned generator `uv_version` is exact (`0.13.1`).\n"
        problems = self.checker.scan_uv_version_echo(Path("requirements/AGENTS.md"), text)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("requirements/AGENTS.md:2:", problems[0])

    def test_new_forms_and_reversed_orders_are_refused(self) -> None:
        forms = [
            "uv 0.13.5",
            "uv v0.13.5",
            "uv==0.13.6",
            "uv==v0.13.6",
            "uv@0.13.5",
            "uv@v0.13.5",
            "uv @ 0.13.5",
            "uv @ v0.13.5",
            "`uv` (`0.13.5`)",
            "`uv` (`v0.13.5`)",
            "pinned uv 0.13.5",
            "pinned uv v0.13.5",
            "version of `uv` (`0.13.5`)",
            "version of `uv` (`v0.13.5`)",
            "uv_version: 0.13.5",
            "uv_version: v0.13.5",
            "0.13.5 (uv_version)",
            "v0.13.5 (uv_version)",
            "vmafx-uv-version: 0.13.5",
            "vmafx-uv-version: v0.13.5",
            "0.13.5 (vmafx-uv-version)",
            "v0.13.5 (vmafx-uv-version)",
            "uv version 0.13.5",
            "uv version v0.13.5",
            "uv (version 0.13.5)",
            "uv: 0.13.5",
            "uv: v0.13.5",
        ]
        for line in forms:
            with self.subTest(line=line):
                problems = self.checker.scan_uv_version_echo(Path("docs/guide.md"), line)
                self.assertEqual(
                    len(problems), 1, f"Expected 1 problem for {line!r}, got {problems}"
                )

    def test_negatives_do_not_match(self) -> None:
        negatives = [
            "uvicorn 0.29.0",
            "uvloop 0.19.0",
            "uv " + ("x" * 39) + " 0.13.5",
            "Python 3.11.0 with uv",
            "Run with uv on Python 3.11.0",
            "Install uv for Python 3.12.0",
            "using uv with CPython 3.10.4",
            "uv and pip 24.0.0",
            "uv with pytest 8.0.0",
            "use uv to test against python 3.11.0",
        ]
        for line in negatives:
            with self.subTest(line=line):
                problems = self.checker.scan_uv_version_echo(Path("docs/guide.md"), line)
                self.assertEqual(problems, [], f"Expected no problems for {line!r}, got {problems}")

    def test_streaming_scan_uv_version_echo(self) -> None:
        def line_stream() -> Iterable[str]:
            yield "intro line\n"
            yield "pinned uv v0.13.5\n"
            yield "conclusion\n"

        problems = self.checker.scan_uv_version_echo(Path("docs/guide.md"), line_stream())
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("docs/guide.md:2:", problems[0])

    def test_pointer_without_number_passes(self) -> None:
        text = "version of `uv` (`uv_version` in `requirements/locks/manifest.json`).\n"
        self.assertEqual(self.checker.scan_uv_version_echo(Path("docs/development/x.md"), text), [])

    def test_history_and_non_guides_keep_their_numbers(self) -> None:
        text = "binary (`uv_version: 0.12.18`).\n"
        for name in (
            "docs/adr/1305-x.md",
            "CHANGELOG.md",
            "changelog.d/security/x.md",
            "docs/changelog-archive/1.0.0-rc.1.md",
            "docs/rebase-notes.md",
            "docs/rebase-notes.d/x.md",
            "docs/research/1305-x.md",
            "docs/state.md",
            "docs/state.d/x.md",
            "a.py",
        ):
            with self.subTest(name=name):
                self.assertEqual(self.checker.scan_uv_version_echo(Path(name), text), [])
        for live in ("docs/adr.md", "docs/state.d/_README.md"):
            with self.subTest(live=live):
                self.assertEqual(len(self.checker.scan_uv_version_echo(Path(live), text)), 1)
        self.assertEqual(
            len(self.checker.scan_uv_version_echo(Path("CHANGELOG.md-foo.md"), text)), 1
        )

    def test_planted_guide_in_temp_root_fails_check(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            manifest_dir = temp_root / "requirements" / "locks"
            manifest_dir.mkdir(parents=True)
            manifest_file = manifest_dir / "manifest.json"
            manifest_file.write_text(
                json.dumps({"uv_version": "0.13.6", "locks": []}),
                encoding="utf-8",
            )
            self.assertEqual(self.checker.check(temp_root), 0)
            guide = temp_root / "docs" / "guide.md"
            guide.parent.mkdir(parents=True)
            guide.write_text("pinned uv 0.13.6\n", encoding="utf-8")
            self.assertEqual(self.checker.check(temp_root), 1)

    def test_oversized_guide_fails_check(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            manifest_dir = temp_root / "requirements" / "locks"
            manifest_dir.mkdir(parents=True)
            manifest_file = manifest_dir / "manifest.json"
            manifest_file.write_text(
                json.dumps({"uv_version": "0.13.6", "locks": []}),
                encoding="utf-8",
            )
            guide = temp_root / "docs" / "oversized.md"
            guide.parent.mkdir(parents=True)
            with guide.open("wb") as f:
                f.seek(self.checker.MAX_GUIDE_SIZE_BYTES + 1)
                f.write(b"\n")
            self.assertEqual(self.checker.check(temp_root), 1)

    def test_check_integration_exempts_history_paths_with_version_echo(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            manifest_dir = temp_root / "requirements" / "locks"
            manifest_dir.mkdir(parents=True)
            manifest_file = manifest_dir / "manifest.json"
            manifest_file.write_text(
                json.dumps({"uv_version": "0.13.6", "locks": []}),
                encoding="utf-8",
            )
            history_adr = temp_root / "docs" / "adr" / "1000-historical.md"
            history_adr.parent.mkdir(parents=True)
            history_adr.write_text(
                "binary (`uv_version: 0.12.18`)\npinned uv 0.13.6\n", encoding="utf-8"
            )

            history_changelog = temp_root / "CHANGELOG.md"
            history_changelog.write_text("uv 0.13.5 released\n", encoding="utf-8")

            history_rebase = temp_root / "docs" / "rebase-notes.md"
            history_rebase.write_text("uv 0.13.1 used\n", encoding="utf-8")

            history_state = temp_root / "docs" / "state.md"
            history_state.write_text("| 2026-10-01 | uv 0.13.0 |\n", encoding="utf-8")

            self.assertEqual(self.checker.check(temp_root), 0)

            guide = temp_root / "docs" / "guide.md"
            guide.write_text("pinned uv 0.13.6\n", encoding="utf-8")
            self.assertEqual(self.checker.check(temp_root), 1)

    def test_pre_commit_exclude_anchors_exact_files(self) -> None:
        pre_commit_path = ROOT / ".pre-commit-config.yaml"
        text = pre_commit_path.read_text(encoding="utf-8")
        match = re.search(
            r"id:\s*check-python-dependency-locks.*?exclude:\s*'([^']*)'",
            text,
            re.DOTALL,
        )
        self.assertIsNotNone(match, "Hook exclude pattern not found in .pre-commit-config.yaml")
        pattern = re.compile(cast(re.Match[str], match).group(1))

        exact_history = [
            "CHANGELOG.md",
            "docs/rebase-notes.md",
            "docs/state.md",
            "changelog.d/feature.md",
            "docs/adr/1000.md",
            "docs/changelog-archive/1.0.0.md",
            "docs/rebase-notes.d/note.md",
            "docs/research/paper.md",
        ]
        for path in exact_history:
            with self.subTest(path=path):
                self.assertIsNotNone(pattern.search(path), f"Expected {path} to be excluded")

        non_history_guides = [
            "CHANGELOG.md-foo.md",
            "CHANGELOG.md.bak",
            "docs/rebase-notes.md.bak",
            "docs/state.md-old.md",
            "docs/guide.md",
            "docs/adr.md",
        ]
        for path in non_history_guides:
            with self.subTest(path=path):
                self.assertIsNone(pattern.search(path), f"Expected {path} not to be excluded")

    def test_inaccessible_tracked_guide_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            guide = temp_root / "docs" / "inaccessible.md"
            guide.parent.mkdir(parents=True)
            guide.write_text("content\n", encoding="utf-8")

            orig_stat = Path.stat

            def fake_stat(path_obj: Path, *args: Any, **kwargs: Any) -> Any:
                if path_obj == guide:
                    raise PermissionError(13, "Permission denied")
                return orig_stat(path_obj, *args, **kwargs)

            def fake_is_file(path_obj: Path, *args: Any, **kwargs: Any) -> bool:
                try:
                    st = path_obj.stat(*args, **kwargs)
                except OSError:
                    return False
                return stat.S_ISREG(st.st_mode)

            with (
                mock.patch.object(Path, "stat", fake_stat),
                mock.patch.object(Path, "is_file", fake_is_file),
            ):
                problems = self.checker._scan_guides(temp_root, [Path("docs/inaccessible.md")])
            self.assertEqual(len(problems), 1, problems)
            self.assertIn("docs/inaccessible.md: cannot read guide: ", problems[0])
            self.assertIn("Permission denied", problems[0])

            missing_problems = self.checker._scan_guides(temp_root, [Path("docs/missing.md")])
            self.assertEqual(missing_problems, [])

            dir_guide = temp_root / "docs" / "directory.md"
            dir_guide.mkdir(parents=True)
            dir_problems = self.checker._scan_guides(temp_root, [Path("docs/directory.md")])
            self.assertEqual(dir_problems, [])

    def test_repository_guides_do_not_restate_the_version(self) -> None:
        problems = [
            problem
            for relative in self.checker.tracked_paths(ROOT)
            if relative.suffix.lower() == ".md"
            and not self.checker.is_uv_version_history_path(relative)
            and (ROOT / relative).is_file()
            for problem in self.checker.scan_uv_version_echo(
                relative, (ROOT / relative).read_text(encoding="utf-8", errors="replace")
            )
        ]
        self.assertEqual(problems, [])


class FingerprintTests(unittest.TestCase):
    """ADR-1344: a release version bump must not make a lock stale."""

    def setUp(self) -> None:
        self.checker = load_checker()

    def fingerprint(self, text: str, name: str = "ai/pyproject.toml") -> bytes:
        return cast(bytes, self.checker.fingerprint_content(name, text.encode()))

    def test_project_version_bump_keeps_the_fingerprint(self) -> None:
        bumped = PYPROJECT.replace('version = "1.0.0"', 'version = "1.0.0-rc.1"')
        self.assertEqual(self.fingerprint(PYPROJECT), self.fingerprint(bumped))

    def test_dependency_change_changes_the_fingerprint(self) -> None:
        changed = PYPROJECT.replace("numpy>=2.5.3", "numpy>=2.6.0")
        self.assertNotEqual(self.fingerprint(PYPROJECT), self.fingerprint(changed))

    def test_version_key_in_another_table_still_counts(self) -> None:
        changed = PYPROJECT.replace('version = "7"', 'version = "8"')
        self.assertNotEqual(self.fingerprint(PYPROJECT), self.fingerprint(changed))

    def test_non_pyproject_inputs_are_hashed_verbatim(self) -> None:
        text = 'version = "1.0.0"\nnumpy==2.5.3\n'
        self.assertEqual(self.fingerprint(text, "requirements/locks/x.in"), text.encode())

    def test_entry_digest_ignores_only_the_project_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pkg").mkdir()
            source = root / "pkg/pyproject.toml"
            entry = {
                "output": "pkg/lock.txt",
                "inputs": ["pkg/pyproject.toml"],
                "compile_args": ["pkg/pyproject.toml", "--generate-hashes"],
            }
            with mock.patch.object(self.checker, "validate_manifest_entry", return_value=[]):
                source.write_text(PYPROJECT, encoding="utf-8")
                before = self.checker.entry_digest(root, entry)
                source.write_text(PYPROJECT.replace("1.0.0", "2.0.0"), encoding="utf-8")
                self.assertEqual(before, self.checker.entry_digest(root, entry))
                source.write_text(PYPROJECT.replace("numpy", "scipy"), encoding="utf-8")
                self.assertNotEqual(before, self.checker.entry_digest(root, entry))


class BoundedReadTests(unittest.TestCase):
    """Every lock and consumer read is bounded before the bytes are loaded."""

    def setUp(self) -> None:
        self.checker = load_checker()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write(self, relative: str, size: int) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)
        return path

    def test_reader_accepts_exactly_the_cap_and_refuses_one_byte_over(self) -> None:
        path = self.write("data.txt", 10)
        self.assertEqual(self.checker.read_bounded(path, "data.txt", max_bytes=10), b"x" * 10)
        self.write("data.txt", 11)
        with self.assertRaisesRegex(
            self.checker.BoundedReadError, "data.txt: exceeds maximum read limit of 10 bytes"
        ):
            self.checker.read_bounded(path, "data.txt", max_bytes=10)

    def test_reader_refuses_a_file_whose_stat_lies_about_its_size(self) -> None:
        # Regression for issue 3681: the cap must come from what is
        # actually read, not from a stat result a swapped or grown file betrays.
        path = self.write("data.txt", 100)
        real_stat = Path.stat

        def lying_stat(path_obj: Path, *args: Any, **kwargs: Any) -> Any:
            if path_obj == path:
                return os.stat_result(
                    (stat.S_IFREG | 0o644, 0, 0, 1, 0, 0, 5, 0, 0, 0),
                )
            return real_stat(path_obj, *args, **kwargs)

        with mock.patch.object(Path, "stat", lying_stat):
            with self.assertRaisesRegex(
                self.checker.BoundedReadError,
                "data.txt: exceeds maximum read limit of 10 bytes",
            ):
                self.checker.read_bounded(path, "data.txt", max_bytes=10)

    def test_reader_reads_exactly_one_byte_past_the_cap(self) -> None:
        # Pins the bounded read itself (issue 3681): the handle is read
        # once with limit + 1, and never to EOF.
        path = self.write("data.txt", 10)
        real_open = Path.open
        read_sizes: list[int | None] = []

        class Recording(io.BytesIO):
            def read(self, size: int | None = -1) -> bytes:
                read_sizes.append(size)
                return super().read(size)

        def recording_open(path_obj: Path, *args: Any, **kwargs: Any) -> Any:
            if path_obj == path and args and "b" in str(args[0]):
                return Recording(path_obj.read_bytes())
            return real_open(path_obj, *args, **kwargs)

        with mock.patch.object(Path, "open", recording_open):
            self.assertEqual(self.checker.read_bounded(path, "data.txt", max_bytes=10), b"x" * 10)
        self.assertEqual(read_sizes, [11])

    def test_reader_refuses_a_path_that_is_not_a_regular_file(self) -> None:
        directory = self.root / "data.d"
        directory.mkdir()
        with self.assertRaisesRegex(self.checker.BoundedReadError, "data.d: not a regular file"):
            self.checker.read_bounded(directory, "data.d")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "os.mkfifo is POSIX-only")
    def test_reader_refuses_a_fifo(self) -> None:
        fifo = self.root / "data.fifo"
        os.mkfifo(fifo)
        with self.assertRaisesRegex(self.checker.BoundedReadError, "data.fifo: not a regular file"):
            self.checker.read_bounded(fifo, "data.fifo")

    def test_text_reader_wraps_invalid_utf8_as_a_bounded_read_error(self) -> None:
        path = self.root / "data.bin"
        path.write_bytes(b"ok\n\xff\xfe\n")
        with self.assertRaisesRegex(
            self.checker.BoundedReadError, r"data\.bin: 'utf-8' codec can't decode"
        ):
            self.checker.read_bounded_text(path, "data.bin")

    def test_manifest_over_the_cap_is_not_read(self) -> None:
        manifest = self.root / "requirements/locks/manifest.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text('{"uv_version": "0.12.18", "locks": []}', encoding="utf-8")
        with (
            mock.patch.object(self.checker, "MAX_READ_SIZE_BYTES", 8),
            self.assertRaisesRegex(
                self.checker.ContractError,
                r"manifest\.json: exceeds maximum read limit of 8 bytes",
            ),
        ):
            self.checker.load_manifest(self.root)

    def test_input_pin_over_the_cap_is_not_read(self) -> None:
        write_uv_pin_fixture(self.root, {"tooling.in": "uv==0.12.18\n"}, "0.12.18")
        manifest = self.checker.load_manifest(self.root)
        with (
            mock.patch.object(self.checker, "MAX_READ_SIZE_BYTES", 8),
            self.assertRaisesRegex(
                self.checker.BoundedReadError,
                "tooling.in: exceeds maximum read limit of 8 bytes",
            ),
        ):
            self.checker.check_uv_input_pins(self.root, manifest)

    def test_entry_digest_over_the_cap_is_not_read(self) -> None:
        self.write("dummy.in", 11)
        entry = {"output": "dummy.txt", "inputs": ["dummy.in"], "compile_args": ["dummy.in"]}
        with (
            mock.patch.object(self.checker, "MAX_READ_SIZE_BYTES", 10),
            self.assertRaisesRegex(
                self.checker.BoundedReadError,
                "dummy.in: exceeds maximum read limit of 10 bytes",
            ),
        ):
            self.checker.entry_digest(self.root, entry)

    def test_lock_outside_the_cap_is_reported_without_reading(self) -> None:
        self.write("dummy.in", 5)
        self.write("dummy.txt", 11)
        entry = {"output": "dummy.txt", "inputs": ["dummy.in"], "compile_args": ["dummy.in"]}
        with mock.patch.object(self.checker, "MAX_LOCK_BYTES", 10):
            problems = self.checker.validate_lock(self.root, {"uv_version": "0.12.18"}, entry)
        self.assertEqual(problems, ["dummy.txt: lock exceeds 10 bytes"])

    def test_validate_lock_reports_an_oversized_input_through_the_digest(self) -> None:
        self.write("dummy.in", 11)
        self.write("dummy.txt", 5)
        entry = {"output": "dummy.txt", "inputs": ["dummy.in"], "compile_args": ["dummy.in"]}
        with mock.patch.object(self.checker, "MAX_READ_SIZE_BYTES", 10):
            problems = self.checker.validate_lock(self.root, {"uv_version": "0.12.18"}, entry)
        self.assertEqual(problems, ["dummy.in: exceeds maximum read limit of 10 bytes"])

    def test_validate_lock_reports_an_undecodable_input_through_the_digest(self) -> None:
        pyproject = self.root / "pkg/pyproject.toml"
        pyproject.parent.mkdir(parents=True)
        pyproject.write_bytes(b"\xff\xfe\n")
        self.write("dummy.txt", 5)
        entry = {
            "output": "dummy.txt",
            "inputs": ["pkg/pyproject.toml"],
            "compile_args": ["pkg/pyproject.toml"],
        }
        problems = self.checker.validate_lock(self.root, {"uv_version": "0.12.18"}, entry)
        self.assertEqual(len(problems), 1, problems)
        self.assertRegex(
            problems[0], r"^pkg[/\\]pyproject\.toml: 'utf-8' codec can't decode byte 0xff"
        )

    def test_alias_consumer_over_the_cap_is_reported_without_reading(self) -> None:
        self.write("scripts/setup.sh", 11)
        entry = {
            "output": "dummy.txt",
            "inputs": ["dummy.in"],
            "compile_args": ["dummy.in"],
            "install_aliases": [
                {
                    "alias": "requirements/locks/dummy.txt",
                    "consumer": "scripts/setup.sh",
                    "context": "scripts/setup",
                }
            ],
        }
        with mock.patch.object(self.checker, "MAX_READ_SIZE_BYTES", 10):
            problems = self.checker._check_alias_liveness(self.root, [entry])
        self.assertEqual(problems, ["scripts/setup.sh: exceeds maximum read limit of 10 bytes"])

    def test_consumer_scan_reports_the_oversized_file_and_continues(self) -> None:
        manifest = self.root / "requirements/locks/manifest.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text('{"uv_version": "0.12.18", "locks": []}', encoding="utf-8")
        self.write("scripts/setup.sh", 101)
        # Sorted after scripts/setup.sh: the finding must appear only if the
        # scan really continues past the oversized file.
        (self.root / "scripts/zz-other.sh").write_text(
            "pip install --break-system-packages somepkg\n", encoding="utf-8"
        )
        with (
            mock.patch.object(self.checker, "MAX_INSTALL_SURFACE_BYTES", 100),
            # Pins that the rejected file stays out of the aggregate: with the
            # aggregate cap at 100 too, adding the 101-byte file's bytes before
            # the `continue` would cross the cap and stop the scan before
            # zz-other.sh is reached (issue 3681).
            mock.patch.object(self.checker, "MAX_AGGREGATE_CONSUMER_BYTES", 100),
            redirect_stderr(stderr := io.StringIO()),
        ):
            self.assertEqual(self.checker.check(self.root), 1)
        stderr_text = stderr.getvalue()
        self.assertIn("setup.sh: install surface exceeds 100 bytes", stderr_text)
        self.assertIn("zz-other.sh", stderr_text)
        self.assertIn("--break-system-packages", stderr_text)

    def test_consumer_scan_stops_at_the_aggregate_cap(self) -> None:
        manifest = self.root / "requirements/locks/manifest.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text('{"uv_version": "0.12.18", "locks": []}', encoding="utf-8")
        self.write("scripts/a.sh", 30)
        self.write("scripts/b.sh", 30)
        # A third consumer after the crossing point, with a finding the scan
        # would report: it must stay unreported because the scan stopped.
        (self.root / "scripts/c.sh").write_text(
            "pip install --break-system-packages somepkg\n", encoding="utf-8"
        )
        with (
            mock.patch.object(self.checker, "MAX_INSTALL_SURFACE_BYTES", 100),
            mock.patch.object(self.checker, "MAX_AGGREGATE_CONSUMER_BYTES", 50),
            redirect_stderr(stderr := io.StringIO()),
        ):
            self.assertEqual(self.checker.check(self.root), 1)
        stderr_text = stderr.getvalue()
        self.assertIn("aggregate consumer size 60 exceeds limit of 50 bytes", stderr_text)
        self.assertRegex(stderr_text, r"the consumer that crossed it is scripts[/\\]b\.sh")
        self.assertIn("2 consumers, including this one, left unscanned", stderr_text)
        self.assertNotIn("c.sh", stderr_text)
        self.assertNotIn("--break-system-packages", stderr_text)

    def test_consumer_scan_accepts_an_aggregate_exactly_at_the_cap(self) -> None:
        manifest = self.root / "requirements/locks/manifest.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text('{"uv_version": "0.12.18", "locks": []}', encoding="utf-8")
        self.write("scripts/a.sh", 25)
        self.write("scripts/b.sh", 25)
        with (
            mock.patch.object(self.checker, "MAX_INSTALL_SURFACE_BYTES", 100),
            mock.patch.object(self.checker, "MAX_AGGREGATE_CONSUMER_BYTES", 50),
            redirect_stderr(stderr := io.StringIO()),
        ):
            self.assertEqual(self.checker.check(self.root), 0)
        self.assertEqual(stderr.getvalue(), "")

    def test_file_that_grows_after_the_size_check_is_still_refused(self) -> None:
        path = self.write("dummy.txt", 11)
        small = os.stat_result((stat.S_IFREG, 0, 0, 1, 0, 0, 5, 0, 0, 0))
        with (
            mock.patch.object(Path, "stat", return_value=small),
            self.assertRaisesRegex(
                self.checker.BoundedReadError, "dummy.txt: exceeds maximum read limit of 10 bytes"
            ),
        ):
            self.checker._read_capped(path, "dummy.txt", 10, "refused by size")

    def test_consumer_text_has_lf_line_ends_only(self) -> None:
        self.write("scripts/setup.sh", 1).write_bytes(b"a\r\nb\rc\nd")
        relative = Path("scripts/setup.sh")
        raw = self.checker._read_consumer_bytes(self.root, relative)
        self.assertEqual(raw, b"a\r\nb\rc\nd")
        text = self.checker._consumer_text(relative, raw)
        self.assertEqual(text, "a\nb\nc\nd")

    def test_undecodable_consumer_is_one_finding(self) -> None:
        with self.assertRaisesRegex(
            self.checker.ContractError, r"^scripts/setup\.sh: 'utf-8' codec can't decode"
        ):
            self.checker._consumer_text(Path("scripts/setup.sh"), b"\xff\n")

    def scan_two_consumers(self, first: bytes, second: bytes, aggregate: int) -> list[str]:
        self.write("scripts/a.sh", 1).write_bytes(first)
        self.write("scripts/b.sh", 1).write_bytes(second)
        consumers = [Path("scripts/a.sh"), Path("scripts/b.sh")]
        with mock.patch.object(self.checker, "MAX_AGGREGATE_CONSUMER_BYTES", aggregate):
            found: list[str] = self.checker._scan_consumers(
                self.root, {"uv_version": "0.12.18", "locks": []}, consumers
            )
        return found

    def test_aggregate_counts_crlf_bytes_as_stored(self) -> None:
        lf, crlf = b"true\n" * 4, b"true\r\n" * 4
        self.assertEqual(self.scan_two_consumers(lf, lf, 47), [])
        self.assertEqual(self.scan_two_consumers(crlf, crlf, 48), [])
        problems = self.scan_two_consumers(crlf, crlf, 47)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("aggregate consumer size 48 exceeds limit of 47 bytes", problems[0])

    def test_aggregate_counts_a_consumer_that_does_not_decode(self) -> None:
        problems = self.scan_two_consumers(b"\xff" * 30, b"#" * 30, 59)
        self.assertEqual(len(problems), 2, problems)
        self.assertIn("codec can't decode", problems[0])
        self.assertIn("aggregate consumer size 60 exceeds limit of 59 bytes", problems[1])

    def test_consumer_that_grows_after_the_size_check_is_refused(self) -> None:
        self.write("scripts/setup.sh", 11)
        small = os.stat_result((stat.S_IFREG, 0, 0, 1, 0, 0, 5, 0, 0, 0))
        with (
            mock.patch.object(self.checker, "MAX_INSTALL_SURFACE_BYTES", 10),
            mock.patch.object(Path, "stat", return_value=small),
            self.assertRaisesRegex(
                self.checker.BoundedReadError, "exceeds maximum read limit of 10 bytes"
            ),
        ):
            self.checker._read_consumer_bytes(self.root, Path("scripts/setup.sh"))

    def test_stamp_lock_refuses_an_oversized_generated_lock(self) -> None:
        generated = self.write("generated.txt", 11)
        entry = {"output": "dummy.txt", "inputs": ["dummy.in"], "compile_args": ["dummy.in"]}
        with (
            mock.patch.object(self.checker, "MAX_LOCK_BYTES", 10),
            self.assertRaisesRegex(
                self.checker.ContractError,
                "generated.txt: lock exceeds 10 bytes",
            ),
        ):
            self.checker.stamp_lock(self.root, {"uv_version": "0.12.18"}, entry, generated)


class UvInputPinTests(unittest.TestCase):
    """The checker and writer enforce the manifest version across lock inputs."""

    def setUp(self) -> None:
        self.checker = load_checker()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.version = "0.12.18"
        self.tooling_input = self.root / "tooling.in"
        self.other_input = self.root / "other.in"
        write_uv_pin_fixture(
            self.root, {"tooling.in": f"uv=={self.version}\n", "other.in": "pyyaml\n"}, self.version
        )
        self.manifest = self.checker.load_manifest(self.root)

    def assert_one_pin_bump_fails(self, *, manifest_only: bool) -> None:
        root = self.root / "pair"
        relative = "requirements/locks/tooling-tests.in"
        newer = "0.12.19"
        write_uv_pin_fixture(root, {relative: f"uv=={self.version}\n"}, self.version)
        manifest = self.checker.load_manifest(root)
        generated = root / "generated.txt"
        generated.write_text(f"uv=={self.version} --hash=sha256:{'a' * 64}\n", encoding="utf-8")
        self.checker.stamp_lock(root, manifest, manifest["locks"][0], generated)
        self.assertEqual(self.checker.check(root), 0)
        if manifest_only:
            manifest["uv_version"] = newer
            (root / self.checker.MANIFEST_PATH).write_text(json.dumps(manifest), encoding="utf-8")
            pinned, expected = self.version, newer
        else:
            (root / relative).write_text(f"uv=={newer}\n", encoding="utf-8")
            pinned, expected = newer, self.version
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(self.checker.check(root), 1)
        self.assertIn(
            f"ERROR: {relative}:1: uv=={pinned} differs from uv_version {expected}.",
            stderr.getvalue(),
        )

    def test_check_rejects_manifest_only_bump(self) -> None:
        self.assert_one_pin_bump_fails(manifest_only=True)

    def test_check_rejects_tooling_input_only_bump(self) -> None:
        self.assert_one_pin_bump_fails(manifest_only=False)

    def test_matching_pin_passes(self) -> None:
        self.assertEqual(self.checker.check_uv_input_pins(self.root, self.manifest), [])

    def test_reports_every_mismatched_pin_with_its_location(self) -> None:
        self.tooling_input.write_text("pyyaml\nuv==0.0.1\n", encoding="utf-8")
        self.other_input.write_text(f"uv=={self.version}\nuv==0.0.2 # comment\n", encoding="utf-8")
        problems = self.checker.check_uv_input_pins(self.root, self.manifest)
        self.assertEqual(len(problems), 2)
        self.assertIn("tooling.in:2: uv==0.0.1", problems[0])
        self.assertIn("other.in:2: uv==0.0.2", problems[1])
        for problem in problems:
            self.assertIn(f"uv_version {self.version}", problem)
            self.assertIn("make python-locks-write", problem)

    def test_requirement_file_pin_forms(self) -> None:
        forms = (
            "uv[pypy]==0.0.1",
            'UV == 0.0.1 ; python_version >= "3.11"',
            "uv == \\\n    0.0.1",
            "u\\\nv === 0.0.1",
            "uv [ pypy, test-tools ] === 0.0.1",
        )
        for form in forms:
            with self.subTest(form=form):
                self.tooling_input.write_text(f"# comment \\\n{form}\n", encoding="utf-8")
                problems = self.checker.check_uv_input_pins(self.root, self.manifest)
                self.assertEqual(len(problems), 1)
                self.assertIn("tooling.in:2: uv==0.0.1", problems[0])

    def test_pyproject_pin_forms(self) -> None:
        declarations = {
            "project.dependencies": '[project]\ndependencies = ["uv==0.0.1"]',
            "project.optional-dependencies.dev": (
                '[project.optional-dependencies]\ndev = ["uv[pypy] == 0.0.1"]'
            ),
            "dependency-groups.lint": (
                '[dependency-groups]\nlint = [{include-group = "uv==0.0.2"}, "uv===0.0.1"]'
            ),
            "build-system.requires": '[build-system]\nrequires = ["uv==0.0.1"]',
        }
        for key, declaration in declarations.items():
            with self.subTest(key=key), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                write_uv_pin_fixture(root, {"pyproject.toml": declaration}, self.version)
                manifest = self.checker.load_manifest(root)
                problems = self.checker.check_uv_input_pins(root, manifest)
                self.assertEqual(len(problems), 1)
                self.assertIn(f"pyproject.toml:{key}: uv==0.0.1", problems[0])

    def test_invalid_toml_input_raises_contract_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_uv_pin_fixture(
                root, {"pyproject.toml": "[project\ndependencies = ["}, self.version
            )
            manifest = self.checker.load_manifest(root)
            with self.assertRaisesRegex(
                self.checker.ContractError, r"^pyproject\.toml: invalid TOML"
            ):
                self.checker.check_uv_input_pins(root, manifest)
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                self.assertEqual(self.checker.check(root), 1)
            self.assertIn("ERROR: pyproject.toml: invalid TOML", stderr.getvalue())

    def test_check_rejects_mismatch_even_with_current_lock_fingerprint(self) -> None:
        self.tooling_input.write_text("uv==0.0.1\n", encoding="utf-8")
        generated = self.root / "generated.txt"
        generated.write_text(f"uv==0.0.1 --hash=sha256:{'a' * 64}\n", encoding="utf-8")
        self.checker.stamp_lock(self.root, self.manifest, self.manifest["locks"][0], generated)
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(self.checker.check(self.root), 1)
        self.assertIn("ERROR: tooling.in:1: uv==0.0.1", stderr.getvalue())

    def test_write_rejects_mismatch_before_running_uv(self) -> None:
        self.tooling_input.write_text("uv==0.0.1\n", encoding="utf-8")
        with mock.patch.object(self.checker, "_run_uv", side_effect=AssertionError("uv ran")):
            with self.assertRaisesRegex(self.checker.ContractError, r"tooling\.in:1: uv==0\.0\.1"):
                self.checker.write(self.root, sys.executable)

    def test_missing_and_commented_out_pins_are_ignored(self) -> None:
        self.tooling_input.write_text("  # uv==0.0.1\nuvicorn==1.0\nuv>=0.1\n", encoding="utf-8")
        self.assertEqual(self.checker.check_uv_input_pins(self.root, self.manifest), [])

    def test_trailing_comment_is_ignored(self) -> None:
        self.tooling_input.write_text(f"uv=={self.version} # comment\n", encoding="utf-8")
        self.assertEqual(self.checker.check_uv_input_pins(self.root, self.manifest), [])

    def test_unreadable_input_raises_contract_error(self) -> None:
        self.other_input.unlink()
        with self.assertRaisesRegex(self.checker.ContractError, r"^other\.in:"):
            self.checker.check_uv_input_pins(self.root, self.manifest)


class UvBootstrapTests(unittest.TestCase):
    """Bootstrap the reviewed generator without changing the manifest's lock outputs."""

    def setUp(self) -> None:
        self.checker = load_checker()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "wt"
        self.output = self.root / "bootstrap.txt"
        self.version = "0.12.18"
        self.old = "0.12.17"
        self.digest = "--hash=sha256:" + "a" * 64
        self.compiled = f"uv=={self.version} {self.digest}\n"
        write_uv_pin_fixture(self.root, {"tools.in": f"uv=={self.version}\n"}, self.version)
        version_patch = mock.patch.object(self.checker, "uv_version", return_value=self.old)
        self.installed = version_patch.start()
        self.addCleanup(version_patch.stop)
        compile_patch = mock.patch.object(self.checker, "_run_uv", side_effect=self.compile)
        self.run_uv = compile_patch.start()
        self.addCleanup(compile_patch.stop)

    def compile(
        self, binary: str, args: list[str], *, cwd: Path
    ) -> subprocess.CompletedProcess[str]:
        Path(args[args.index("-o") + 1]).write_bytes(self.compiled.encode("utf-8"))
        return subprocess.CompletedProcess([binary, *args], 0, "", "")

    def bootstrap(self) -> int:
        return int(self.checker.bootstrap_uv(self.root, sys.executable, self.output))

    def test_old_uv_compiles_the_generator_entry(self) -> None:
        """Positive: use the discovered entry's arguments and emit a hash-pinned lock."""
        manifest_path = self.root / self.checker.MANIFEST_PATH
        manifest = self.checker.load_manifest(self.root)
        args = ["tools.in", "--universal", "--generate-hashes"]
        manifest["locks"][0]["compile_args"] = args
        (self.root / "other.in").write_text("pyyaml\n", encoding="utf-8")
        manifest["locks"].insert(
            0, {"output": "other.txt", "inputs": ["other.in"], "compile_args": ["other.in"]}
        )
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        self.assertEqual(self.bootstrap(), 0)
        self.run_uv.assert_called_once_with(
            self.installed.call_args.args[0],
            ["pip", "compile", *args, "-o", str(self.output)],
            cwd=self.root,
        )
        self.assertEqual(self.output.read_text(encoding="utf-8"), self.compiled)
        self.assertFalse((self.root / "tooling-lock.txt").exists())

    def test_bootstrap_starts_from_the_committed_lock(self) -> None:
        """The job installs this lock, so uv sees the committed pins, not a leftover file."""
        committed = f"uv=={self.old} {self.digest}\nother==1 {self.digest}\n"
        (self.root / "tooling-lock.txt").write_text(committed, encoding="utf-8")
        self.output.write_text("leftover==1\n", encoding="utf-8")
        seeds: list[str] = []

        def record_seed(
            binary: str, args: list[str], *, cwd: Path
        ) -> subprocess.CompletedProcess[str]:
            seeds.append(Path(args[args.index("-o") + 1]).read_text(encoding="utf-8"))
            return self.compile(binary, args, cwd=cwd)

        self.run_uv.side_effect = record_seed
        self.assertEqual(self.bootstrap(), 0)
        self.assertEqual(seeds, [committed])

    def test_stale_tooling_lock_regenerates_after_bootstrap(self) -> None:
        """A manifest bump can refresh the tooling lock that supplied the old uv."""

        def pinned_version(path: Path) -> str:
            lines = path.read_text(encoding="utf-8").splitlines()
            (pin,) = [line.split()[0] for line in lines if line.startswith("uv==")]
            return pin.removeprefix("uv==")

        def compile_input(
            binary: str, args: list[str], *, cwd: Path
        ) -> subprocess.CompletedProcess[str]:
            pins = (cwd / args[2]).read_text(encoding="utf-8").splitlines()
            output = Path(args[args.index("-o") + 1])
            output.write_text("".join(f"{pin} {self.digest}\n" for pin in pins), encoding="utf-8")
            return subprocess.CompletedProcess([binary, *args], 0, "", "")

        manifest = self.checker.load_manifest(self.root)
        entry = manifest["locks"][0]
        tooling_lock = self.root / entry["output"]
        tooling_input = self.root / entry["inputs"][0]
        old_input = f"uv=={self.old}\nother==1\n"
        tooling_input.write_text(old_input, encoding="utf-8")
        self.run_uv.side_effect = compile_input
        self.checker.compile_entry(self.root, sys.executable, entry, tooling_lock)
        self.checker.stamp_lock(self.root, dict(manifest, uv_version=self.old), entry, tooling_lock)
        tooling_input.write_text(f"uv=={self.version}\nother==1\n", encoding="utf-8")

        self.installed.return_value = pinned_version(tooling_lock)
        with self.assertRaises(self.checker.ContractError) as raised:
            self.checker.write(self.root, sys.executable)
        self.assertIn(self.old, str(raised.exception))
        self.assertIn(self.version, str(raised.exception))

        self.assertEqual(self.bootstrap(), 0)
        self.assertIn(
            f"other==1 {self.digest}", self.output.read_text(encoding="utf-8").splitlines()
        )
        self.installed.return_value = pinned_version(self.output)
        self.assertEqual(self.checker.write(self.root, sys.executable), 0)
        lock_lines = tooling_lock.read_text(encoding="utf-8").splitlines()
        self.assertIn(f"# vmafx-uv-version: {self.version}", lock_lines)
        self.assertIn(f"other==1 {self.digest}", lock_lines)
        self.assertEqual(pinned_version(tooling_lock), self.version)

    def test_workflow_install_requires_its_bootstrap_producer(self) -> None:
        """Negative: a missing producer, reassignment or different consumer has no authority."""
        path = Path(".github/workflows/python-lock-refresh.yml")
        text = (ROOT / path).read_text(encoding="utf-8")
        install = 'python -m pip install --no-build-isolation --require-hashes -r "$bootstrap"'
        self.assertIn(install, text)
        self.assertEqual(self.checker.scan_install_commands(path, text, root=ROOT), [])
        for workflow, script in (
            (path, text.replace("bootstrap-uv --output", "outputs --output")),
            (path, text.replace(install, 'bootstrap="unreviewed.txt"\n            ' + install)),
            (path, text + "\n" + install),
            (Path("other") / path, text),
        ):
            with self.subTest(workflow=workflow, script=script[-80:]):
                findings = self.checker.scan_install_commands(workflow, script, root=ROOT)
                self.assertTrue(any("pip install must use" in finding for finding in findings))

    def test_workflow_bootstrap_run_header_comment_and_chomping(self) -> None:
        """Positive: a YAML comment on `run: |` stays authorized; split blocks and `|-` fail."""
        path = Path(".github/workflows/python-lock-refresh.yml")
        text = (ROOT / path).read_text(encoding="utf-8")
        header = (
            "        run: |\n"
            "          set -euo pipefail\n"
            '          bootstrap="$RUNNER_TEMP/uv-bootstrap.txt"'
        )
        self.assertIn(header, text)
        commented = text.replace(
            header,
            header.replace("run: |", "run: | # install the reviewed uv", 1),
            1,
        )
        self.assertEqual(self.checker.scan_install_commands(path, commented, root=ROOT), [])
        install_guard = (
            '          if [ -s "$bootstrap" ]; then\n'
            '            python -m pip install --no-build-isolation --require-hashes -r "$bootstrap"\n'
            "          fi"
        )
        self.assertIn(install_guard, commented)
        split_block = commented.replace(
            install_guard,
            "      - name: Separate bootstrap install\n"
            "        shell: bash\n"
            "        run: |\n" + install_guard,
            1,
        )
        for label, candidate in (
            ("split-run-block", split_block),
            ("strip-chomping", text.replace(header, header.replace("run: |", "run: |-", 1), 1)),
            ("keep-chomping", text.replace(header, header.replace("run: |", "run: |+", 1), 1)),
            ("indent-indicator", text.replace(header, header.replace("run: |", "run: |2", 1), 1)),
            ("unspaced-hash", text.replace(header, header.replace("run: |", "run: |#", 1), 1)),
        ):
            with self.subTest(case=label):
                findings = self.checker.scan_install_commands(path, candidate, root=ROOT)
                self.assertTrue(any("pip install must use" in finding for finding in findings))

    def test_previous_compiled_pin_fails(self) -> None:
        """Negative: the previous uv pin cannot bootstrap the reviewed release."""
        self.compiled = f"uv=={self.old} {self.digest}\n"
        with self.assertRaises(self.checker.ContractError) as raised:
            self.bootstrap()
        self.assertIn(f"found uv=={self.old}, expected uv=={self.version}", str(raised.exception))
        self.assertFalse(self.output.exists())

    def test_bootstrap_comment_ends_hashed_continuation(self) -> None:
        self.output.write_text(
            f"uv=={self.version} \\\n  {self.digest} \\\n# comment \\\nother==1 \\\n  {self.digest}\n",
            encoding="utf-8",
        )
        self.checker._check_bootstrap_pin(self.output, self.version)

    def test_hashed_other_requirement_is_accepted(self) -> None:
        self.compiled += f"other==1 {self.digest}\n"
        self.assertEqual(self.bootstrap(), 0)

    def test_marked_other_requirement_is_accepted(self) -> None:
        self.compiled += f'other==1 ; python_version >= "3.10" {self.digest}\n'
        self.assertEqual(self.bootstrap(), 0)

    def test_committed_tooling_lock_is_accepted(self) -> None:
        version = self.checker.load_manifest(ROOT)["uv_version"]
        self.checker._check_bootstrap_pin(ROOT / "requirements/locks/tooling-tests.txt", version)

    def test_marked_uv_pin_fails(self) -> None:
        self.compiled = f'uv=={self.version} ; sys_platform == "linux" {self.digest}\n'
        with self.assertRaises(self.checker.ContractError):
            self.bootstrap()

    def test_uppercase_uv_pin_is_accepted(self) -> None:
        self.compiled = f"UV=={self.version} {self.digest}\n"
        self.assertEqual(self.bootstrap(), 0)

    def test_unhashed_other_requirement_fails(self) -> None:
        self.compiled += "other==1\n"
        with self.assertRaisesRegex(self.checker.ContractError, "sha256 artifact hash"):
            self.bootstrap()

    def test_invalid_token_after_artifact_hash_fails(self) -> None:
        self.compiled += f"other==1 {self.digest} --no-deps\n"
        with self.assertRaisesRegex(self.checker.ContractError, "sha256 artifact hash"):
            self.bootstrap()

    def test_malformed_hash_alongside_valid_hash_fails(self) -> None:
        self.compiled += f"other==1 {self.digest} --hash=sha256:abc\n"
        with self.assertRaisesRegex(self.checker.ContractError, "sha256 artifact hash"):
            self.bootstrap()

    def test_missing_uv_pin_fails(self) -> None:
        self.compiled = f"other==1 {self.digest}\n"
        with self.assertRaises(self.checker.ContractError) as raised:
            self.bootstrap()
        self.assertIn(f"found no uv pin, expected uv=={self.version}", str(raised.exception))

    def test_alternative_uv_requirement_fails(self) -> None:
        for requirement in (f"uv>={self.version}", f"uv[extra]=={self.version}"):
            with self.subTest(requirement=requirement):
                self.compiled = f"{requirement} {self.digest}\nuv=={self.version} {self.digest}\n"
                with self.assertRaises(self.checker.ContractError):
                    self.bootstrap()

    def test_duplicate_reviewed_uv_pin_fails(self) -> None:
        self.compiled *= 2
        with self.assertRaises(self.checker.ContractError) as raised:
            self.bootstrap()
        pin = f"uv=={self.version}"
        self.assertIn(f"found {pin}, {pin}, expected {pin}", str(raised.exception))

    def test_missing_uv_hash_fails(self) -> None:
        """Negative: another package's hash or an inline comment cannot authorize uv."""
        self.compiled = f"uv=={self.version} # {self.digest}\nother==1 {self.digest}\n"
        with self.assertRaisesRegex(self.checker.ContractError, "sha256 artifact hash"):
            self.bootstrap()

    def test_conflicting_compiled_uv_pins_fail(self) -> None:
        """Negative: a hash for the reviewed version cannot authorize a conflicting uv pin."""
        self.compiled += f"uv=={self.old} {self.digest}\n"
        with self.assertRaises(self.checker.ContractError) as raised:
            self.bootstrap()
        self.assertIn(
            f"found uv=={self.version}, uv=={self.old}, expected uv=={self.version}",
            str(raised.exception),
        )

    def test_conflicting_uv_pin_after_continued_comment(self) -> None:
        self.compiled += f"# comment \\\nuv=={self.old} {self.digest}\n"
        with self.assertRaises(self.checker.ContractError) as raised:
            self.bootstrap()
        self.assertIn(
            f"found uv=={self.version}, uv=={self.old}, expected uv=={self.version}",
            str(raised.exception),
        )

    def test_wrong_version_with_invalid_hash_reports_both_pins(self) -> None:
        for hashes in ("", "--hash=sha256:bad", f"{self.digest} --hash=sha256:bad"):
            with self.subTest(hashes=hashes):
                self.compiled = f"uv=={self.old} {hashes}\n"
                with self.assertRaises(self.checker.ContractError) as raised:
                    self.bootstrap()
                self.assertIn(
                    f"found uv=={self.old}, expected uv=={self.version}", str(raised.exception)
                )
                self.assertIn("sha256 artifact hash", str(raised.exception))

    def test_bootstrap_byte_limit(self) -> None:
        size = len(self.compiled.encode("utf-8"))
        with mock.patch.object(self.checker, "MAX_LOCK_BYTES", size):
            self.assertEqual(self.bootstrap(), 0)
            self.compiled += "\n"
            with self.assertRaisesRegex(self.checker.ContractError, "exceeds .* bytes"):
                self.bootstrap()

    def test_physical_line_limit_counts_continuations(self) -> None:
        self.compiled = f"uv=={self.version} \\\n  {self.digest}\n"
        with mock.patch.object(self.checker, "MAX_REQUIREMENTS_LINES", 2):
            self.assertEqual(self.bootstrap(), 0)
            self.compiled += "# comment\n"
            with self.assertRaisesRegex(self.checker.ContractError, "exceeds 2 physical lines"):
                self.bootstrap()

    def test_check_and_bootstrap_hash_limit(self) -> None:
        limit = self.checker.MAX_HASHES_PER_REQUIREMENT
        self.compiled = f"uv=={self.version}" + f" {self.digest}" * limit + "\n"
        self.installed.return_value = self.version
        self.assertEqual(self.checker.write(self.root, sys.executable), 0)
        lock = self.root / "tooling-lock.txt"
        self.checker._check_bootstrap_pin(lock, self.version)
        text = lock.read_text(encoding="utf-8").rstrip() + f" {self.digest}\n"
        lock.write_text(text, encoding="utf-8")
        location = f"{len(text.splitlines())}: exceeds {limit} hash options"
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(self.checker.check(self.root), 1)
        self.assertEqual(stderr.getvalue().strip(), f"ERROR: {lock.name}:{location}")
        with self.assertRaises(self.checker.ContractError) as raised:
            self.checker._check_bootstrap_pin(lock, self.version)
        self.assertEqual(str(raised.exception), f"{lock}:{location}")

    def test_write_preserves_lock_on_size_refusal(self) -> None:
        self.installed.return_value = self.version
        self.assertEqual(self.checker.write(self.root, sys.executable), 0)
        lock = self.root / "tooling-lock.txt"
        original = lock.read_bytes()
        limit = self.checker.MAX_LOCK_BYTES
        # The removable generator comment exceeds the input limit. The valid
        # requirement fits on input, but its stamp takes the output over the limit.
        for generated in ("#" + "x" * limit, self.compiled.rstrip().ljust(limit)):
            with self.subTest(generated_size=len(generated)):
                self.compiled = generated
                with self.assertRaisesRegex(self.checker.ContractError, f"exceeds {limit} bytes"):
                    self.checker.write(self.root, sys.executable)
                self.assertEqual(lock.read_bytes(), original)

    def test_write_preserves_lock_on_hash_limit_refusal(self) -> None:
        self.installed.return_value = self.version
        limit = self.checker.MAX_HASHES_PER_REQUIREMENT
        self.compiled = f"uv=={self.version}" + f" {self.digest}" * limit + "\n"
        self.assertEqual(self.checker.write(self.root, sys.executable), 0)
        lock = self.root / "tooling-lock.txt"
        temporary = lock.with_suffix(lock.suffix + ".tmp")
        original = lock.read_bytes()
        self.assertIn(f" {self.digest}" * limit, lock.read_text(encoding="utf-8"))
        self.compiled = f"uv=={self.version}" + f" {self.digest}" * (limit + 1) + "\n"
        with self.assertRaisesRegex(
            self.checker.ContractError, rf"^tooling-lock\.txt:\d+: exceeds {limit} hash options$"
        ):
            self.checker.write(self.root, sys.executable)
        self.assertEqual(lock.read_bytes(), original)
        self.assertFalse(temporary.exists())

    def test_write_preserves_lock_on_requirement_validation_refusal(self) -> None:
        self.installed.return_value = self.version
        lock = self.root / "tooling-lock.txt"
        temporary = lock.with_suffix(lock.suffix + ".tmp")
        with mock.patch.object(self.checker, "MAX_REQUIREMENTS_LINES", 5):
            self.assertEqual(self.checker.write(self.root, sys.executable), 0)
            original = lock.read_bytes()
            self.compiled = f"uv=={self.version} \\\n  {self.digest}\n"
            with self.assertRaisesRegex(
                self.checker.ContractError, r"^tooling-lock\.txt: exceeds 5 physical lines$"
            ):
                self.checker.write(self.root, sys.executable)
            self.assertEqual(lock.read_bytes(), original)
            self.assertFalse(temporary.exists())
        self.compiled = f"uv=={self.version}\n"
        with self.assertRaisesRegex(
            self.checker.ContractError,
            r"^tooling-lock\.txt:5: dependency has no sha256 artifact hash$",
        ):
            self.checker.write(self.root, sys.executable)
        self.assertEqual(lock.read_bytes(), original)
        self.assertFalse(temporary.exists())

    def test_write_preserves_lock_on_non_utf8_generated_lock(self) -> None:
        self.installed.return_value = self.version
        self.assertEqual(self.checker.write(self.root, sys.executable), 0)
        lock = self.root / "tooling-lock.txt"
        temporary = lock.with_suffix(lock.suffix + ".tmp")
        original = lock.read_bytes()

        def write_non_utf8(
            binary: str, args: list[str], *, cwd: Path
        ) -> subprocess.CompletedProcess[str]:
            Path(args[args.index("-o") + 1]).write_bytes(b"uv==0.12.18\xff\n")
            return subprocess.CompletedProcess([binary, *args], 0, "", "")

        self.run_uv.side_effect = write_non_utf8
        with self.assertRaisesRegex(
            self.checker.ContractError, r"^tooling-lock\.txt: generated lock is not UTF-8: "
        ):
            self.checker.write(self.root, sys.executable)
        self.assertEqual(lock.read_bytes(), original)
        self.assertFalse(temporary.exists())

    def test_multiline_uv_hash_is_accepted(self) -> None:
        """Boundary: recognize uv's backslash-continued artifact hashes."""
        self.compiled = f"uv=={self.version} \\\n    {self.digest}\n"
        self.assertEqual(self.bootstrap(), 0)
        self.assertEqual(self.output.read_text(encoding="utf-8"), self.compiled)

    def test_mismatched_input_refused_before_uv_runs(self) -> None:
        """Negative: verify the input before invoking even uv --version."""
        (self.root / "tools.in").write_text(f"uv=={self.old}\n", encoding="utf-8")
        with self.assertRaisesRegex(self.checker.ContractError, "differs from uv_version"):
            self.bootstrap()
        self.installed.assert_not_called()
        self.run_uv.assert_not_called()

    def test_matching_version_removes_stale_output(self) -> None:
        """Boundary: a matching generator skips compilation and clears stale output."""
        self.installed.return_value = self.version
        self.output.write_text("stale", encoding="utf-8")
        self.assertEqual(self.bootstrap(), 0)
        self.assertFalse(self.output.exists())
        self.run_uv.assert_not_called()

    def test_failed_bootstrap_compile_leaves_no_output(self) -> None:
        """Negative: a mismatch unlinks existing output before compile and leaves none on error."""
        for partial in (False, True):
            with self.subTest(partial=partial):
                self.output.write_text("stale", encoding="utf-8")
                existed_at_compile: list[bool] = []

                def fail_compile(
                    binary: str,
                    args: list[str],
                    *,
                    cwd: Path,
                    write_partial: bool = partial,
                    seen: list[bool] = existed_at_compile,
                ) -> subprocess.CompletedProcess[str]:
                    target = Path(args[args.index("-o") + 1])
                    seen.append(target.exists())
                    if write_partial:
                        target.write_text("partial", encoding="utf-8")
                    return subprocess.CompletedProcess([binary, *args], 1, "", "compile failed")

                self.run_uv.side_effect = fail_compile
                with self.assertRaisesRegex(
                    self.checker.ContractError, r"^uv failed for tooling-lock\.txt: compile failed$"
                ):
                    self.bootstrap()
                self.assertEqual(existed_at_compile, [False])
                self.assertFalse(self.output.exists())

    def test_ambiguous_generator_entries_fail(self) -> None:
        """Boundary: report both lock entries that carry an exact generator pin."""
        manifest = self.checker.load_manifest(self.root)
        manifest["locks"].append(dict(manifest["locks"][0], output="extra-lock.txt"))
        (self.root / self.checker.MANIFEST_PATH).write_text(json.dumps(manifest), encoding="utf-8")
        for version in (self.version, self.old):
            with self.subTest(installed=version):
                self.installed.return_value = version
                with self.assertRaisesRegex(
                    self.checker.ContractError, "tooling-lock.txt.*extra-lock.txt"
                ):
                    self.bootstrap()
        self.run_uv.assert_not_called()

    def test_no_generator_entry_fails(self) -> None:
        """Boundary: report an empty candidate list when no entry pins uv."""
        (self.root / "tools.in").write_text("uv>=0.1\n", encoding="utf-8")
        for version in (self.version, self.old):
            with self.subTest(installed=version):
                self.installed.return_value = version
                with self.assertRaisesRegex(self.checker.ContractError, r"found \[\]"):
                    self.bootstrap()
        self.run_uv.assert_not_called()

    def test_manifest_output_cannot_be_bootstrap_destination(self) -> None:
        """Negative: neither compilation nor stale-file cleanup can touch a manifest lock."""
        self.output = self.root / "tooling-lock.txt"
        self.output.write_text("committed", encoding="utf-8")
        for version in (self.version, self.old):
            with self.subTest(version=version):
                self.installed.return_value = version
                with self.assertRaisesRegex(self.checker.ContractError, "bootstrap output"):
                    self.bootstrap()
                self.assertEqual(self.output.read_text(encoding="utf-8"), "committed")
        self.run_uv.assert_not_called()

    def test_lock_scan_path_cannot_be_bootstrap_destination(self) -> None:
        """Negative: a temporary lock the lock scan would read as unregistered is refused."""
        for relative in ("requirements/locks/uv-bootstrap.txt", "build/uv-bootstrap-lock.txt"):
            for version in (self.version, self.old):
                with self.subTest(relative=relative, version=version):
                    self.output = self.root / relative
                    self.output.parent.mkdir(parents=True, exist_ok=True)
                    self.installed.return_value = version
                    with self.assertRaisesRegex(self.checker.ContractError, "lock scan"):
                        self.bootstrap()
                    self.assertFalse(self.output.exists())
        self.run_uv.assert_not_called()

    def linked_worktree(self) -> tuple[Path, Path]:
        common = self.root.parent / "main" / ".git"
        git_dir = common / "worktrees" / "wt"
        git_dir.mkdir(parents=True)
        (self.root / ".git").write_text(f"gitdir: {git_dir}\n", encoding="utf-8")
        (git_dir / "HEAD").write_text("ref: refs/heads/topic\n", encoding="utf-8")
        (common / "config").write_text("[core]\n\tbare = false\n", encoding="utf-8")
        return git_dir, common

    def assert_git_metadata_survives(self, path: Path) -> None:
        contents = path.read_bytes()
        self.output = path
        with mock.patch.object(self.checker, "tracked_paths", return_value=[]):
            for version in (self.version, self.old):
                with self.subTest(installed=version):
                    self.installed.return_value = version
                    with self.assertRaisesRegex(
                        self.checker.ContractError,
                        "bootstrap output must not be inside the Git metadata",
                    ):
                        self.bootstrap()
                    self.assertEqual(path.read_bytes(), contents)
        self.run_uv.assert_not_called()

    def test_main_checkout_git_metadata_survives(self) -> None:
        """Negative: bootstrap cannot remove or overwrite the main checkout's config."""
        metadata = self.root / ".git"
        metadata.mkdir()
        (metadata / "config").write_text("[core]\n\tbare = false\n", encoding="utf-8")
        with mock.patch.object(
            self.checker, "_git_metadata_dirs", return_value=(metadata, metadata)
        ):
            self.assert_git_metadata_survives(metadata / "config")

    def test_linked_worktree_git_metadata_survives(self) -> None:
        """Boundary: the worktree's .git pointer file is itself protected."""
        dirs = self.linked_worktree()
        with mock.patch.object(self.checker, "_git_metadata_dirs", return_value=dirs):
            self.assert_git_metadata_survives(self.root / ".git")

    def test_linked_worktree_head_survives(self) -> None:
        """Negative: both bootstrap paths preserve HEAD in the separate Git directory."""
        dirs = self.linked_worktree()
        with mock.patch.object(self.checker, "_git_metadata_dirs", return_value=dirs):
            self.assert_git_metadata_survives(dirs[0] / "HEAD")

    def test_common_git_config_survives(self) -> None:
        """Negative: traversing out of the checkout cannot replace shared Git config."""
        dirs = self.linked_worktree()
        with mock.patch.object(self.checker, "_git_metadata_dirs", return_value=dirs):
            self.assert_git_metadata_survives(self.root / "../main/.git/config")

    def test_unrelated_bootstrap_output_allowed(self) -> None:
        """Positive: a temporary lock outside the checkout and Git directories is writable."""
        dirs = self.linked_worktree()
        self.output = self.root.parent / "runner-temp" / "uv-bootstrap.txt"
        self.output.parent.mkdir()
        with mock.patch.object(self.checker, "_git_metadata_dirs", return_value=dirs):
            self.assertEqual(self.bootstrap(), 0)
        self.assertEqual(self.output.read_text(encoding="utf-8"), self.compiled)

    def test_git_metadata_lookup_failure_preserves_output(self) -> None:
        """Negative: failed, timed-out or output-limited Git discovery preserves the output."""
        git_dir, common = self.linked_worktree()
        self.output = self.root.parent / "bootstrap.txt"
        argv = ("git",)
        stdout = bytes(git_dir) + b"\n" + bytes(common) + b"\n"
        for outcome in (
            BinaryCommandResult(argv, 1, stdout, b""),
            CommandTimedOut(argv, self.checker.GIT_TIMEOUT_S, b"", b""),
            CommandOutputLimitExceeded(argv, len(stdout), stdout, b""),
        ):
            with (
                self.subTest(outcome=outcome),
                mock.patch.object(self.checker, "run_command", side_effect=[outcome]),
            ):
                self.output.write_text("stale", encoding="utf-8")
                self.run_uv.reset_mock()
                with self.assertRaisesRegex(
                    self.checker.ContractError, "cannot determine Git metadata directories"
                ):
                    self.bootstrap()
                self.assertEqual(self.output.read_text(encoding="utf-8"), "stale")
                self.run_uv.assert_not_called()

    def test_invalid_git_metadata_response_refused(self) -> None:
        """Negative: Git must report exactly two absolute paths."""
        directory = bytes(self.root) + b"\n"
        for stdout in (directory, directory * 3, directory + b"relative\n"):
            with (
                self.subTest(stdout=stdout),
                mock.patch.object(
                    self.checker,
                    "run_command",
                    return_value=BinaryCommandResult(("git",), 0, stdout, b""),
                ),
                self.assertRaisesRegex(
                    self.checker.ContractError, "cannot determine Git metadata directories"
                ),
            ):
                self.checker._git_metadata_dirs(self.root)

    def test_real_git_metadata_directories(self) -> None:
        """Boundary: Git locates HEAD and config in the current repository layout."""
        git_dir, common = self.checker._git_metadata_dirs(ROOT)
        self.assertTrue((git_dir / "HEAD").is_file())
        self.assertTrue((common / "config").is_file())

    def test_other_tracked_lock_is_protected(self) -> None:
        """Negative: a tracked lock outside the Python manifest is also protected."""
        (self.root / ".git").mkdir()
        self.output = self.root / "Cargo.lock"
        self.output.write_text("tracked", encoding="utf-8")
        metadata = self.root / ".git"
        with (
            mock.patch.object(
                self.checker, "_git_metadata_dirs", return_value=(metadata, metadata)
            ),
            mock.patch.object(self.checker, "tracked_paths", return_value=[Path("Cargo.lock")]),
        ):
            with self.assertRaisesRegex(self.checker.ContractError, "tracked file"):
                self.bootstrap()
        self.assertEqual(self.output.read_text(encoding="utf-8"), "tracked")
        self.run_uv.assert_not_called()

    def test_bootstrap_cli_requires_output(self) -> None:
        """Negative: missing --output is a usage error without a traceback."""
        stderr = io.StringIO()
        with (
            mock.patch.object(sys, "argv", [str(CHECKER), "bootstrap-uv"]),
            redirect_stderr(stderr),
        ):
            with self.assertRaises(SystemExit) as raised:
                self.checker.main()
        self.assertNotEqual(raised.exception.code, 0)
        self.assertIn("--output", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_write_preserves_compile_failure_detail(self) -> None:
        """Negative: write still names the failed lock and reports uv's stderr."""
        self.installed.return_value = self.version
        self.run_uv.side_effect = None
        self.run_uv.return_value = subprocess.CompletedProcess([], 1, "stdout", "resolver failed")
        with self.assertRaisesRegex(
            self.checker.ContractError, r"^uv failed for tooling-lock\.txt: resolver failed$"
        ):
            self.checker.write(self.root, sys.executable)


class UvExecutionAndCompileArgsTests(unittest.TestCase):
    """Verify uv execution through safe_subprocess and compile_args validation."""

    def setUp(self) -> None:
        self.checker = load_checker()

    def test_missing_uv_executable_raises_contract_error(self) -> None:
        """A missing uv executable raises ContractError on version inspection."""
        with self.assertRaises(self.checker.ContractError):
            self.checker.uv_version("nonexistent-uv-binary")

    def test_missing_uv_cli_write_exits_one_without_traceback(self) -> None:
        """CLI write with missing uv binary exits 1 and prints clean error."""
        result = run_command(
            [sys.executable, str(CHECKER), "--root", str(ROOT), "write", "--uv", "nonexistent-uv"],
            allowed_executables=(sys.executable,),
            capture_output=True,
            text=True,
            check=False,
            timeout_seconds=30,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("ERROR:", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_malformed_compile_args_raises_contract_error(self) -> None:
        """compile_args that is not a list of str must raise ContractError."""
        cases = [
            ("string", "not-a-list"),
            ("none", None),
            ("int-item", [123]),
            ("mixed", ["arg", 456]),
        ]
        for name, bad_args in cases:
            with self.subTest(case=name):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    manifest_dir = root / "requirements" / "locks"
                    manifest_dir.mkdir(parents=True)
                    manifest_file = manifest_dir / "manifest.json"
                    source = root / "pkg/requirements.in"
                    source.parent.mkdir()
                    source.write_text("pyyaml\n", encoding="utf-8")
                    entry = {
                        "output": "pkg/lock.txt",
                        "inputs": ["pkg/requirements.in"],
                        "compile_args": bad_args,
                    }
                    manifest_file.write_text(
                        json.dumps({"uv_version": "0.12.18", "locks": [entry]}),
                        encoding="utf-8",
                    )
                    with (
                        mock.patch.object(self.checker, "uv_version", return_value="0.12.18"),
                        mock.patch.object(
                            self.checker,
                            "load_manifest",
                            return_value={"uv_version": "0.12.18", "locks": [entry]},
                        ),
                    ):
                        with self.assertRaisesRegex(
                            self.checker.ContractError, "compile_args must be a list of str"
                        ):
                            self.checker.write(root, "uv")

    def test_missing_uv_binary_in_write_raises_contract_error_before_compile(self) -> None:
        """A missing uv binary given to write() raises ContractError before running commands."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.object(self.checker, "run_command") as mock_run:
                with self.assertRaisesRegex(self.checker.ContractError, "cannot execute uv"):
                    self.checker.write(root, "nonexistent-uv-binary")
                mock_run.assert_not_called()

    def test_run_uv_timeout_raises_contract_error(self) -> None:
        """CommandTimedOut from run_command causes _run_uv to report timeout."""

        def stub(*_args: Any, **_kwargs: Any) -> Any:
            raise CommandTimedOut(("uv",), 120.0, "", "")

        with mock.patch.object(self.checker, "run_command", stub):
            with self.assertRaises(self.checker.ContractError) as ctx:
                self.checker._run_uv("uv", ["--version"])
        self.assertIn("uv timed out after", str(ctx.exception))

    def test_run_uv_os_error_raises_contract_error(self) -> None:
        """Plain OSError causes _run_uv to report cannot execute without timeout."""

        def stub(*_args: Any, **_kwargs: Any) -> Any:
            raise FileNotFoundError(2, "No such file or directory", "uv")

        with mock.patch.object(self.checker, "run_command", stub):
            with self.assertRaises(self.checker.ContractError) as ctx:
                self.checker._run_uv("uv", ["--version"])
        self.assertIn("cannot execute uv", str(ctx.exception))
        self.assertNotIn("timed out", str(ctx.exception))

    def test_run_uv_output_limit_exceeded_raises_contract_error(self) -> None:
        """CommandOutputLimitExceeded causes _run_uv to report limit exceeded."""

        def stub(*_args: Any, **_kwargs: Any) -> Any:
            raise CommandOutputLimitExceeded(("uv",), 16 * 1_048_576, "", "")

        with mock.patch.object(self.checker, "run_command", stub):
            with self.assertRaises(self.checker.ContractError) as ctx:
                self.checker._run_uv("uv", ["--version"])
        self.assertIn("uv output exceeded", str(ctx.exception))

    def test_run_uv_validation_error_raises_contract_error(self) -> None:
        """CommandValidationError causes _run_uv to report cannot execute uv."""

        def stub(*_args: Any, **_kwargs: Any) -> Any:
            raise CommandValidationError("command not allowed: uv")

        with mock.patch.object(self.checker, "run_command", stub):
            with self.assertRaises(self.checker.ContractError) as ctx:
                self.checker._run_uv("uv", ["--version"])
        self.assertIn("cannot execute uv", str(ctx.exception))


class UpgradePackageTests(unittest.TestCase):
    """write --upgrade-package regenerates only the locks that pin the package."""

    VERSION = "0.13.6"

    def setUp(self) -> None:
        self.checker = load_checker()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.vulnerable = "filelock==4.2.7 \\\n    --hash=sha256:" + "0" * 64 + "\n"
        (self.root / "a-lock.txt").write_text(self.vulnerable, encoding="utf-8")
        (self.root / "b-lock.txt").write_text("nox==2026.4.10\n", encoding="utf-8")
        self.manifest = {
            "uv_version": self.VERSION,
            "locks": [
                {"output": "a-lock.txt", "inputs": ["a.in"], "compile_args": ["a.in"]},
                {"output": "b-lock.txt", "inputs": ["b.in"], "compile_args": ["b.in"]},
            ],
        }
        self.calls: list[tuple[list[str], str | None]] = []

    def fake_uv(self, _binary: str, command: list[str], cwd: Path | None) -> Any:
        """Record the uv argv and what the -o file held when uv started."""
        output = Path(command[command.index("-o") + 1])
        seeded = output.read_text(encoding="utf-8") if output.is_file() else None
        self.calls.append((command, seeded))
        return subprocess.CompletedProcess(command, 0, "", "")

    def run_write(self, upgrade: list[str], *, keep_pins: bool = False) -> int:
        with (
            mock.patch.object(self.checker, "resolve_executable", return_value="uv"),
            mock.patch.object(self.checker, "load_manifest", return_value=self.manifest),
            mock.patch.object(self.checker, "check_uv_input_pins", return_value=[]),
            mock.patch.object(self.checker, "uv_version", return_value=self.VERSION),
            mock.patch.object(self.checker, "_run_uv", side_effect=self.fake_uv),
            mock.patch.object(self.checker, "render_stamped_lock", return_value=b"# stamped\n"),
            mock.patch.object(self.checker, "check", return_value=0),
            redirect_stderr(io.StringIO()),
            mock.patch("sys.stdout", new_callable=io.StringIO) as self.stdout,
        ):
            return cast(int, self.checker.write(self.root, "uv", upgrade, keep_pins=keep_pins))

    def test_pins_any_matches_normalised_exact_pins_only(self) -> None:
        lock = self.root / "names.txt"
        cases = {
            "FileLock==4.2.7\n": True,
            "filelock[extra]==4.2.7\n": True,
            "    filelock==4.2.7\n": True,
            "\tFileLock[extra]==4.2.7\n": True,
            "filelock-extra==1.0\n": False,
            "    # via filelock==4.2.7\n": False,
            "filelock>=4.2\n": False,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                lock.write_text(text, encoding="utf-8", newline="\n")
                self.assertIs(self.checker.pins_any(lock, ["filelock"]), expected)
        lock.write_text("zope.interface==8.0\n", encoding="utf-8", newline="\n")
        self.assertTrue(self.checker.pins_any(lock, ["nox", "Zope_Interface"]))
        self.assertFalse(self.checker.pins_any(self.root / "absent.txt", ["filelock"]))

    def test_pins_any_matches_indented_pin_for_upgrade_selection(self) -> None:
        """Indented exact pins match pins_any() just as lock validation accepts them."""
        (self.root / "a-lock.txt").write_text(
            "  " + self.vulnerable,
            encoding="utf-8",
            newline="\n",
        )
        self.assertTrue(self.checker.pins_any(self.root / "a-lock.txt", ["filelock"]))
        self.assertEqual(self.run_write(["filelock"]), 0)
        self.assertEqual(len(self.calls), 1)

    def test_upgrade_regenerates_only_the_locks_that_pin_it(self) -> None:
        self.assertEqual(self.run_write(["filelock"]), 0)
        self.assertEqual(len(self.calls), 1)
        command, seeded = self.calls[0]
        self.assertEqual(command[:3], ["pip", "compile", "a.in"])
        self.assertEqual(command[-2:], ["--upgrade-package", "filelock"])
        # uv keeps every other pin only when the output starts as the current lock.
        self.assertEqual(seeded, self.vulnerable)

    def test_upgrade_of_names_pinned_in_different_locks_compiles_both(self) -> None:
        """Upgrading two packages pinned in separate locks seeds and compiles both."""
        self.assertEqual(self.run_write(["filelock", "nox"]), 0)
        self.assertEqual([command[2] for command, _ in self.calls], ["a.in", "b.in"])
        expected_tail = ["--upgrade-package", "filelock", "--upgrade-package", "nox"]
        for command, _ in self.calls:
            self.assertEqual(command[-4:], expected_tail)
        self.assertEqual(self.calls[0][1], self.vulnerable)
        self.assertEqual(self.calls[1][1], "nox==2026.4.10\n")

    def test_upgrade_that_no_lock_pins_is_refused(self) -> None:
        with self.assertRaisesRegex(self.checker.ContractError, "no manifest lock pins urllib3"):
            self.run_write(["urllib3"])
        self.assertEqual(self.calls, [])

    def test_upgrade_with_one_unpinned_name_is_refused_before_compile(self) -> None:
        """An unpinned package alongside a pinned one fails before uv runs."""
        with self.assertRaisesRegex(self.checker.ContractError, "no manifest lock pins typo"):
            self.run_write(["filelock", "typo"])
        self.assertEqual(self.calls, [])

    def test_full_write_compiles_every_lock_from_scratch(self) -> None:
        self.assertEqual(self.run_write([]), 0)
        self.assertEqual([command[2] for command, _ in self.calls], ["a.in", "b.in"])
        for command, seeded in self.calls:
            self.assertNotIn("--upgrade-package", command)
            self.assertIsNone(seeded)

    def test_keep_pins_compiles_every_lock_from_its_current_content(self) -> None:
        """Positive: every lock is rebuilt, each starting as the lock it replaces."""
        self.assertEqual(self.run_write([], keep_pins=True), 0)
        self.assertEqual([command[2] for command, _ in self.calls], ["a.in", "b.in"])
        self.assertEqual(
            [seeded for _, seeded in self.calls], [self.vulnerable, "nox==2026.4.10\n"]
        )
        for command, _ in self.calls:
            self.assertNotIn("--upgrade-package", command)
        self.assertNotIn("has no current lock", self.stdout.getvalue())

    def test_keep_pins_compiles_a_new_lock_from_scratch(self) -> None:
        """Boundary: a manifest entry without a lock yet has no pins to keep, and says so."""
        (self.root / "b-lock.txt").unlink()
        self.assertEqual(self.run_write([], keep_pins=True), 0)
        self.assertEqual([seeded for _, seeded in self.calls], [self.vulnerable, None])
        self.assertIn("b-lock.txt has no current lock", self.stdout.getvalue())
        self.assertNotIn("a-lock.txt has no current lock", self.stdout.getvalue())

    def test_keep_pins_names_a_lock_without_pins(self) -> None:
        """Boundary: an empty or comment-only lock keeps nothing, and says so."""
        for text in ("", "# every pin was removed\n"):
            with self.subTest(text=text):
                self.calls.clear()
                (self.root / "a-lock.txt").write_text(self.vulnerable, encoding="utf-8")
                (self.root / "b-lock.txt").write_text(text, encoding="utf-8", newline="\n")
                self.assertEqual(self.run_write([], keep_pins=True), 0)
                self.assertEqual([seeded for _, seeded in self.calls], [self.vulnerable, text])
                self.assertIn("b-lock.txt has no pin to keep", self.stdout.getvalue())
                self.assertNotIn("a-lock.txt has no pin", self.stdout.getvalue())

    def test_keep_pins_refuses_a_symlinked_lock(self) -> None:
        """Negative: a broken or working symlink never turns into a full refresh."""
        links.skip_without_symlinks(self.root)
        lock = self.root / "b-lock.txt"
        for target in ("absent.txt", "a-lock.txt"):
            with self.subTest(target=target):
                lock.unlink()
                lock.symlink_to(target)
                with self.assertRaisesRegex(self.checker.ContractError, "is a symbolic link"):
                    self.run_write([], keep_pins=True)

    def test_cli_refuses_keep_pins_with_upgrade_package(self) -> None:
        """Negative: the two modes select different locks, so naming both is an error."""
        argv = ["check_python_dependency_locks.py", "write", "--keep-pins"]
        argv += ["--upgrade-package", "nox"]
        stderr = io.StringIO()
        with mock.patch.object(sys, "argv", argv), redirect_stderr(stderr):
            with self.assertRaises(SystemExit):
                self.checker.main()
        self.assertIn("not allowed with argument --keep-pins", stderr.getvalue())

    def test_cli_passes_keep_pins(self) -> None:
        argv = ["check_python_dependency_locks.py", "--root", str(self.root), "write"]
        argv += ["--uv", "uv", "--keep-pins"]
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(self.checker, "write", return_value=0) as write,
        ):
            self.assertEqual(self.checker.main(), 0)
        write.assert_called_once_with(self.root.resolve(), "uv", [], keep_pins=True)

    def test_cli_passes_every_upgrade_package(self) -> None:
        argv = ["check_python_dependency_locks.py", "--root", str(self.root), "write"]
        argv += ["--uv", "uv", "--upgrade-package", "filelock", "--upgrade-package", "nox"]
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(self.checker, "write", return_value=0) as write,
        ):
            self.assertEqual(self.checker.main(), 0)
        write.assert_called_once_with(
            self.root.resolve(), "uv", ["filelock", "nox"], keep_pins=False
        )

    def _seed_real_locks(self) -> tuple[Path, Path, str, str]:
        """Populate a.in, b.in and hashed initial contents for both locks."""
        (self.root / "a.in").write_text("filelock\n", encoding="utf-8", newline="\n")
        (self.root / "b.in").write_text("nox\n", encoding="utf-8", newline="\n")
        lock_a = self.root / "a-lock.txt"
        lock_b = self.root / "b-lock.txt"
        initial_a = "filelock==4.2.7 --hash=sha256:" + "0" * 64 + "\n"
        initial_b = "nox==2026.4.10 --hash=sha256:" + "2" * 64 + "\n"
        lock_a.write_text(initial_a, encoding="utf-8", newline="\n")
        lock_b.write_text(initial_b, encoding="utf-8", newline="\n")
        return lock_a, lock_b, initial_a, initial_b

    def _write_with_compile(self, compile_fn: Any) -> int:
        """Run write() with the real stamper/installer and a custom compile_entry."""
        with (
            mock.patch.object(self.checker, "resolve_executable", return_value="uv"),
            mock.patch.object(self.checker, "load_manifest", return_value=self.manifest),
            mock.patch.object(self.checker, "check_uv_input_pins", return_value=[]),
            mock.patch.object(self.checker, "uv_version", return_value=self.VERSION),
            mock.patch.object(self.checker, "compile_entry", side_effect=compile_fn),
        ):
            return cast(int, self.checker.write(self.root, "uv"))

    def test_write_leaves_earlier_locks_unchanged_when_later_compile_fails(self) -> None:
        """A compile failure on the second lock leaves the first lock's bytes untouched."""
        lock_a, lock_b, _, _ = self._seed_real_locks()
        original_a = lock_a.read_bytes()
        original_b = lock_b.read_bytes()

        def compile_first_then_fail(
            _root: Path,
            _uv: str,
            entry: dict[str, Any],
            generated: Path,
            _upgrade: Sequence[str] = (),
        ) -> None:
            if entry["output"] == "a-lock.txt":
                generated.write_text(
                    "filelock==4.3.3 --hash=sha256:" + "1" * 64 + "\n",
                    encoding="utf-8",
                    newline="\n",
                )
                return
            raise self.checker.ContractError("uv failed for b-lock.txt: boom")

        with self.assertRaisesRegex(
            self.checker.ContractError,
            r"^uv failed for b-lock\.txt: boom$",
        ):
            self._write_with_compile(compile_first_then_fail)

        self.assertEqual(lock_a.read_bytes(), original_a)
        self.assertEqual(lock_b.read_bytes(), original_b)
        self.assertEqual(list(self.root.glob("*.tmp")), [])

    def test_write_aborts_and_cleans_staged_files_on_concurrent_lock_change(self) -> None:
        """Rewriting a destination mid-run raises ContractError and removes every .tmp file."""
        concurrent = b"# concurrent writer\n"
        for mutated_name in ("a-lock.txt", "b-lock.txt"):
            with self.subTest(mutated=mutated_name):
                lock_a, lock_b, initial_a, initial_b = self._seed_real_locks()

                def compile_and_clobber(
                    _root: Path,
                    _uv: str,
                    entry: dict[str, Any],
                    generated: Path,
                    _upgrade: Sequence[str] = (),
                    target_name: str = mutated_name,
                ) -> None:
                    pin = "filelock==4.3.3" if entry["output"] == "a-lock.txt" else "nox==2026.5.1"
                    generated.write_text(
                        f"{pin} --hash=sha256:" + "9" * 64 + "\n",
                        encoding="utf-8",
                        newline="\n",
                    )
                    if entry["output"] == "b-lock.txt":
                        (self.root / target_name).write_bytes(concurrent)

                with mock.patch.object(tempfile, "mkstemp", wraps=tempfile.mkstemp) as mkstemp_spy:
                    with self.assertRaisesRegex(
                        self.checker.ContractError,
                        rf"^{re.escape(mutated_name)}: changed while regenerating; rerun write$",
                    ):
                        self._write_with_compile(compile_and_clobber)

                self.assertEqual(mkstemp_spy.call_count, 2)
                for call, expected_prefix in zip(
                    mkstemp_spy.call_args_list,
                    ("a-lock.txt.", "b-lock.txt."),
                    strict=True,
                ):
                    self.assertEqual(call.kwargs["dir"], self.root)
                    self.assertEqual(call.kwargs["prefix"], expected_prefix)
                    self.assertEqual(call.kwargs["suffix"], ".tmp")
                self.assertEqual((self.root / mutated_name).read_bytes(), concurrent)
                other = lock_b if mutated_name == "a-lock.txt" else lock_a
                other_text = initial_b if mutated_name == "a-lock.txt" else initial_a
                self.assertEqual(other.read_bytes(), other_text.encode("utf-8"))
                self.assertEqual(list(self.root.glob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
