#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Positive, negative and boundary cases for scripts/ci/run_actionlint.py (ADR-2199)."""

from __future__ import annotations

import os
import re
import shlex
import signal
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import yaml  # type: ignore[import-untyped]

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from scripts.ci import run_actionlint
from scripts.lib.safe_subprocess import run as run_command

ROOT = Path(__file__).resolve().parents[3]
WRAPPER = ROOT / "scripts" / "ci" / "run_actionlint.py"
# The wrapper sends SIGQUIT at the deadline. A fake without a QUIT trap run by
# dash (/bin/sh on Debian and Ubuntu) dies of it and, where core_pattern is a
# plain name, writes a core file into the working directory. Bash ignores
# SIGQUIT, so the leak shows only under dash.
NO_CORE = "ulimit -c 0\n"
NO_UNLIMITED_CORE = 97  # exit status of the probe when the hard limit forbids cores


def core_skip_reason(pattern: str) -> str:
    """Why a core_pattern leaves no core file in the working directory, or ""."""
    value = pattern.strip()
    if value.startswith("|"):
        return f"core_pattern {value!r} pipes cores to a handler, not to a file here"
    if "/" in value:
        return f"core_pattern {value!r} writes cores to another directory"
    return "core_pattern is empty" if not value else ""


class Wrapper(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="vmafx-actionlint-test-")
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.fake("echo 'version: 0.11.0'", name="shellcheck")

    def fake(self, body: str, *, name: str = "actionlint", prologue: str = NO_CORE) -> Path:
        """Create an executable fake on the fixture PATH."""
        path = self.directory / name
        path.write_text(f"#!/bin/sh\n{prologue}{body}\n", encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return path

    def run_wrapper(
        self,
        binary: Path | None,
        *args: str,
        timeout: str = "30",
        dump_wait_s: str = "2",
        path_only: bool = False,
        shellcheck: Path | None = None,
    ) -> tuple[int, str, str, float]:
        """Run the wrapper with the fixture binaries and time limits."""
        path = str(self.directory) if path_only else f"{self.directory}{os.pathsep}{os.defpath}"
        env = {
            "PATH": path,
            "ACTIONLINT_TIMEOUT_S": timeout,
            "ACTIONLINT_DUMP_DIR": str(self.directory / "dumps"),
            "ACTIONLINT_DUMP_WAIT_S": dump_wait_s,
        }
        if binary is not None:
            env["ACTIONLINT_BIN"] = str(binary)
        if shellcheck is not None:
            env["SHELLCHECK_BIN"] = str(shellcheck)
        started = time.monotonic()
        result = run_command(
            [sys.executable, str(WRAPPER), *args],
            allowed_executables=(sys.executable,),
            env=env,
            text=True,
            capture_output=True,
            check=False,
            timeout_seconds=60,
        )
        return result.returncode, str(result.stdout), str(result.stderr), time.monotonic() - started

    def test_a_clean_run_passes_through(self) -> None:
        code, out, _err, _t = self.run_wrapper(
            self.fake('echo "args: $*"; exit 0'), "a.yml", "b.yml"
        )
        self.assertEqual(code, 0)
        self.assertTrue(out.rstrip().endswith(" a.yml b.yml"), out)

    def test_findings_keep_their_exit_status_and_output(self) -> None:
        code, out, err, _t = self.run_wrapper(
            self.fake('echo "a.yml:1:1: bad" ; echo warn >&2; exit 1')
        )
        self.assertEqual(code, 1)
        self.assertIn("a.yml:1:1: bad", out)
        self.assertIn("warn", err)

    def test_wrong_shellcheck_stops_before_actionlint(self) -> None:
        """A newer ShellCheck is rejected before actionlint can run."""
        self.fake("echo 'version: 0.12.0'", name="shellcheck")
        marker = self.directory / "actionlint-started"
        binary = self.fake(f": > {shlex.quote(str(marker))}; exit 42")
        code, _out, err, _t = self.run_wrapper(binary, path_only=True)
        self.assertEqual((code, marker.exists()), (2, False), err)
        self.assertIn(str(self.directory / "shellcheck"), err)
        self.assertIn("0.12.0", err)
        self.assertIn("0.11.0", err)

    def test_missing_shellcheck_stops_before_actionlint(self) -> None:
        """A PATH with actionlint alone cannot silently skip ShellCheck."""
        (self.directory / "shellcheck").unlink()
        self.fake("exit 42")
        code, _out, err, _t = self.run_wrapper(None, path_only=True)
        self.assertEqual(code, 127, err)
        self.assertIn("shellcheck", err)
        self.assertIn("not found", err)

    def test_pinned_shellcheck_is_first_actionlint_argument(self) -> None:
        """Actionlint receives the absolute path before workflow arguments."""
        binary = self.fake("printf '%s\\n' \"$@\"")
        code, out, err, _t = self.run_wrapper(binary, "a.yml", path_only=True)
        self.assertEqual(code, 0, err)
        self.assertEqual(
            out.splitlines(), [f"-shellcheck={self.directory / 'shellcheck'}", "a.yml"]
        )

    def test_shellcheck_override_wins_over_path(self) -> None:
        """A matching override takes precedence over a wrong PATH version."""
        self.fake("echo 'version: 0.12.0'", name="shellcheck")
        override = self.fake("echo 'version: 0.11.0'", name="shellcheck-override")
        binary = self.fake("printf '%s\\n' \"$@\"")
        code, out, err, _t = self.run_wrapper(binary, path_only=True, shellcheck=override)
        self.assertEqual(code, 0, err)
        self.assertEqual(out.splitlines(), [f"-shellcheck={override}"])

    def test_ordinary_arguments_and_override_pass_through(self) -> None:
        """Positive: ordinary actionlint flags and workflow paths pass through with SHELLCHECK_BIN."""
        override = self.fake("echo 'version: 0.11.0'", name="shellcheck-override")
        binary = self.fake("printf '%s\\n' \"$@\"")
        ordinary = ("-oneline", "-format", "{{json .}}", "a.yml", "b.yml")
        code, out, err, _t = self.run_wrapper(
            binary, *ordinary, path_only=True, shellcheck=override
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(out.splitlines(), [f"-shellcheck={override}", *ordinary])

    def test_caller_shellcheck_flags_are_refused_before_actionlint(self) -> None:
        """Negative: -shellcheck, --shellcheck, -shellcheck=... and --shellcheck=... exit 2 without starting actionlint."""
        marker = self.directory / "actionlint-started"
        binary = self.fake(f": > {shlex.quote(str(marker))}; exit 0")
        cases = (
            (("-shellcheck", "/bin/true", "a.yml"), "-shellcheck"),
            (("--shellcheck", "/bin/true", "a.yml"), "--shellcheck"),
            (("-shellcheck=", "a.yml"), "-shellcheck="),
            (("--shellcheck=/bin/true", "a.yml"), "--shellcheck=/bin/true"),
            (("-ignore", "--", "-shellcheck=", "a.yml"), "-shellcheck="),
        )
        for argv, expected_flag in cases:
            with self.subTest(argv=argv):
                marker.unlink(missing_ok=True)
                code, out, err, _t = self.run_wrapper(binary, *argv, path_only=True)
                self.assertEqual((code, out, marker.exists()), (2, "", False), err)
                self.assertIn(expected_flag, err)
                self.assertIn("SHELLCHECK_BIN", err)

    def test_shellcheck_lookalike_arguments_pass_through(self) -> None:
        """Boundary: only exact -shellcheck / --shellcheck and -shellcheck=* / --shellcheck=* tokens are refused; file paths containing the word (shellcheck.yml, ./-shellcheck) and distinct flag names in Go's flag parser (-shellcheckx, --shellcheckx, ---shellcheck=) pass through to actionlint."""
        binary = self.fake("printf '%s\\n' \"$@\"")
        pinned = f"-shellcheck={self.directory / 'shellcheck'}"
        for arg in (
            "shellcheck.yml",
            ".github/workflows/shellcheck.yml",
            "./-shellcheck",
            "-shellcheckx",
            "--shellcheckx",
            "---shellcheck=",
        ):
            with self.subTest(arg=arg):
                code, out, err, _t = self.run_wrapper(binary, arg, path_only=True)
                self.assertEqual(code, 0, err)
                self.assertEqual(out.splitlines(), [pinned, arg])

    def test_a_hang_is_a_loud_failure_within_the_deadline(self) -> None:
        """Planted hang: the fake never exits. Without the deadline this test would not return."""
        marker = self.directory / "child.pid"
        binary = self.fake(f'sleep 600 &\necho $! > "{marker}"\nwait')
        code, out, err, elapsed = self.run_wrapper(binary, "x.yml", timeout="2")
        self.assertEqual(code, run_actionlint.EXIT_TIMEOUT)
        self.assertEqual(out, "")
        self.assertIn("did not finish within 2 s", err)
        self.assertIn("FAILURE, not a pass", err)
        self.assertLess(elapsed, 20)
        child = int(marker.read_text().strip())
        time.sleep(0.5)
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)  # the whole process group was terminated

    def test_the_goroutine_dump_is_kept_and_named(self) -> None:
        """SIGQUIT at the deadline makes a Go program print its stacks; the wrapper saves them."""
        binary = self.fake(
            'trap \'echo "SIGQUIT: quit" >&2; echo "goroutine 1 [sync.WaitGroup.Wait, 5 minutes]:" >&2; '
            'echo "os.(*File).Write process.go:32" >&2; exit 2\' QUIT\n'
            # `wait` returns as soon as the trapped signal arrives (a foreground `sleep` holds
            # the trap until it ends), and the background sleep keeps no pipe open. A foreground
            # sleep plus a 2 s dump wait failed under the merge train's loaded tooling run.
            "while true; do sleep 1 >/dev/null 2>&1 & wait $!; done"
        )
        code, _out, err, _t = self.run_wrapper(binary, "x.yml", timeout="2", dump_wait_s="5")
        self.assertEqual(code, run_actionlint.EXIT_TIMEOUT)
        dumps = list((self.directory / "dumps").glob("actionlint-hang-*.txt"))
        self.assertEqual(len(dumps), 1, err)
        self.assertIn(str(dumps[0]), err)
        text = dumps[0].read_text(encoding="utf-8")
        self.assertIn("goroutine 1", text)
        self.assertIn("process.go:32", text)

    def test_the_dump_is_kept_when_started_with_sigquit_ignored(self) -> None:
        """A background job of a non-interactive shell starts with SIGQUIT ignored."""
        previous = signal.signal(signal.SIGQUIT, signal.SIG_IGN)
        self.addCleanup(signal.signal, signal.SIGQUIT, previous)
        self.test_the_goroutine_dump_is_kept_and_named()

    def test_a_hang_without_a_dump_says_so(self) -> None:
        """A program that ignores SIGQUIT is still terminated and the message admits no dump."""
        binary = self.fake("trap '' QUIT\nwhile true; do sleep 1; done")
        code, _out, err, elapsed = self.run_wrapper(binary, "x.yml", timeout="2")
        self.assertEqual(code, run_actionlint.EXIT_TIMEOUT)
        self.assertIn("No goroutine dump could be saved", err)
        self.assertLess(elapsed, 40)

    def test_a_missing_binary_is_not_a_pass(self) -> None:
        code, _out, err, _t = self.run_wrapper(None)
        self.assertEqual(code, run_actionlint.EXIT_MISSING)
        self.assertIn("not on PATH", err)

    def test_a_bad_deadline_is_refused(self) -> None:
        for value in ("0", "-3", "soon"):
            with self.subTest(value=value):
                code, _out, _err, _t = self.run_wrapper(self.fake("exit 0"), timeout=value)
                self.assertNotEqual(code, 0)


class FakeLeavesNoCore(unittest.TestCase):
    """The fakes' `ulimit -c 0`: without it a fake killed by a core signal leaves a core file."""

    def test_skip_reasons(self) -> None:
        for pattern, skip in (
            ("|/usr/lib/systemd/systemd-coredump %P %u %g %s %t %c %h", True),
            ("|/usr/share/apport/apport -p%p -s%s -c%c -d%d -P%P -u%u -g%g -- %E", True),
            ("/var/crash/core.%e.%p", True),
            ("", True),
            ("core\n", False),
            ("core.%e.%p", False),
        ):
            with self.subTest(pattern=pattern):
                self.assertEqual(bool(core_skip_reason(pattern)), skip)

    def files_left(self, prologue: str) -> list[str]:
        try:
            pattern = Path("/proc/sys/kernel/core_pattern").read_text(encoding="utf-8")
        except OSError as exc:
            self.skipTest(f"no /proc/sys/kernel/core_pattern ({exc}): cannot tell where cores go")
        reason = core_skip_reason(pattern)
        if reason:
            self.skipTest(reason)
        with tempfile.TemporaryDirectory(prefix="vmafx-actionlint-core-") as raw:
            work = Path(raw)
            script = work / "fake"
            script.write_text(f"#!/bin/sh\n{prologue}kill -SEGV $$\nsleep 5\n", encoding="utf-8")
            script.chmod(0o700)
            result = run_command(
                [
                    "/bin/sh",
                    "-c",
                    f"ulimit -c unlimited || exit {NO_UNLIMITED_CORE}; exec {script}",
                ],
                allowed_executables=("/bin/sh",),
                cwd=work,
                text=True,
                capture_output=True,
                check=False,
                timeout_seconds=60,
            )
            if result.returncode == NO_UNLIMITED_CORE:
                self.skipTest("the hard core-size limit is below unlimited on this host")
            return sorted(p.name for p in work.iterdir() if p.name != "fake")

    def test_a_fake_without_the_limit_leaves_a_core(self) -> None:
        self.assertNotEqual(self.files_left(""), [], "no core without the limit: proves nothing")

    def test_the_fake_prologue_leaves_none(self) -> None:
        self.assertEqual(self.files_left(NO_CORE), [])


class Diagnosis(unittest.TestCase):
    def test_a_shrunk_pipe_names_the_cause(self) -> None:
        text = run_actionlint.diagnosis(90, 8192)
        self.assertIn("fs.pipe-user-pages-soft", text)
        self.assertIn("8192", text)
        self.assertIn("This is the cause", text)

    def test_a_normal_pipe_asks_for_a_dump(self) -> None:
        text = run_actionlint.diagnosis(90, run_actionlint.FULL_PIPE_BYTES)
        self.assertIn("goroutine dump", text)
        self.assertNotIn("This is the cause", text)

    def test_an_unreadable_capacity_is_said(self) -> None:
        self.assertIn("could not be read", run_actionlint.diagnosis(90, None))

    def test_the_capacity_probe_reads_a_pipe(self) -> None:
        capacity = run_actionlint.pipe_capacity()
        if sys.platform.startswith("linux"):
            self.assertIsNotNone(capacity)
            assert capacity is not None
            self.assertGreaterEqual(capacity, 4096)


class Wiring(unittest.TestCase):
    @staticmethod
    def actionlint_hook(repos: list[dict[str, Any]]) -> dict[str, Any]:
        """Find the actionlint hook among local hooks."""
        return next(
            (
                hook
                for repo in repos
                if repo["repo"] == "local"
                for hook in repo["hooks"]
                if hook["id"] == "actionlint"
            ),
            {},
        )

    def assert_hook_pins(self, repos: list[dict[str, Any]]) -> None:
        """Check the local tool pins against the ShellCheck hook, Makefile and docs."""
        shellcheck_rev = next(
            repo["rev"]
            for repo in repos
            if repo["repo"] == "https://github.com/shellcheck-py/shellcheck-py"
        )
        deps = self.actionlint_hook(repos).get("additional_dependencies", [])
        self.assertIn(f"shellcheck-py=={shellcheck_rev.removeprefix('v')}", deps)
        self.assertFalse(any(dep.lower().startswith("pyyaml") for dep in deps), deps)
        actionlint_dep = next((dep for dep in deps if dep.startswith("actionlint-py==")), "")
        self.assertRegex(actionlint_dep, r"^actionlint-py==\d+\.\d+\.\d+\.\d+$")
        version = actionlint_dep.removeprefix("actionlint-py==").rsplit(".", 1)[0]
        makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
        docs = (ROOT / "docs/development/pre-commit-hooks.md").read_text(encoding="utf-8")
        self.assertRegex(
            makefile,
            rf"go install github\.com/rhysd/actionlint/cmd/actionlint@v{re.escape(version)}\)",
        )
        self.assertIn(f"It installs actionlint `v{version}`", docs)

    def test_hook_pins_match_other_install_paths(self) -> None:
        """The checked-in pins agree with the standalone tools."""
        config = (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
        self.assert_hook_pins(yaml.safe_load(config)["repos"])

    def test_mismatched_shellcheck_hook_pin_is_rejected(self) -> None:
        """A planted dependency drift fails the ShellCheck contract."""
        config = (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
        repos = yaml.safe_load(config)["repos"]
        hook = self.actionlint_hook(repos)
        dependencies = hook["additional_dependencies"]
        hook["additional_dependencies"] = [
            "shellcheck-py==0.10.0.1" if dep.startswith("shellcheck-py==") else dep
            for dep in dependencies
        ]
        self.assertNotEqual(dependencies, hook["additional_dependencies"])
        with self.assertRaisesRegex(AssertionError, r"shellcheck-py==[^']+' not found"):
            self.assert_hook_pins(repos)

    def test_the_hook_and_the_make_target_go_through_the_wrapper(self) -> None:
        """The hook and Makefile invoke the deadline wrapper."""
        config = (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
        hook = self.actionlint_hook(yaml.safe_load(config)["repos"])
        self.assertEqual(hook.get("entry"), "python scripts/ci/run_actionlint.py")
        makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
        target = makefile.split("\nlint-actions:\n", 1)[1].split("\n\n", 1)[0]
        self.assertIn("python3 scripts/ci/run_actionlint.py", target)
        self.assertNotIn("\t@actionlint\n", target)


class StopHungRefusesDoubles(unittest.TestCase):
    """A test double's pid is never a signal target; ``os.killpg`` only records here."""

    def test_mock_process_is_refused_before_any_group_signal(self) -> None:
        process = mock.MagicMock()
        with (
            mock.patch("os.killpg") as killpg,
            mock.patch.object(run_actionlint, "_drain", return_value=("", "")),
            self.assertRaises(ValueError),
        ):
            run_actionlint.stop_hung(process)
        killpg.assert_not_called()
        process.kill.assert_not_called()


if __name__ == "__main__":
    unittest.main()
