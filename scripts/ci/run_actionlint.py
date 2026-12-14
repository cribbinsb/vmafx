#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Run actionlint with a deadline, so that it fails loudly instead of hanging.

actionlint (v1.7.12, ``process.go`` ``cmdExecution.run``) feeds the script of a
``run:`` block to shellcheck by writing it to the child's stdin pipe *before* the
child is started. That works while the pipe holds the whole script, and it
deadlocks when the script is larger than the pipe: the write blocks, the child
never starts, nothing reads. A pipe holds 64 KiB, except that the kernel shrinks
the pipes of a user who holds more than ``fs.pipe-user-pages-soft`` pages (16384
by default, 64 MiB) in total to 2 pages, so on a workstation with many builds
and agents running a script of 8 KiB or more hangs the whole hook, with no
output and no exit, for as long as the pressure lasts. Measured on 2026-10-07:
a user holding 1100 pipes made ``actionlint .github/workflows/lint-and-format.yml
.github/workflows/rule-enforcement.yml`` hang; without them it takes 0.1 s.

This wrapper runs actionlint under a deadline (``ACTIONLINT_TIMEOUT_S``, default
90 s; a healthy run takes about a second). At the deadline it sends SIGQUIT, which
makes a Go program print the stack of every goroutine to stderr, saves that dump
to a file it names (``ACTIONLINT_DUMP_DIR``, default the temporary directory:
the stack is the evidence an upstream report needs and a hook's captured output
is gone after the run; ``ACTIONLINT_DUMP_WAIT_S`` bounds the wait for it, default 10 s), terminates the whole process group, says why, and exits
124. Before actionlint starts, the wrapper checks ShellCheck against the
pre-commit pin and passes its absolute path to actionlint, refusing caller
``-shellcheck`` and ``--shellcheck`` flags so a later argument cannot override
the pin. This keeps workflow diagnostics consistent across hosts. Caller
ShellCheck flags, a wrong or unverifiable ShellCheck version, or an invalid pin
exits 2. A missing actionlint or ShellCheck exits 127. Completed actionlint runs
pass through their output and exit status.

Usage: run_actionlint.py [actionlint arguments...]
"""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.lib.pinned_shellcheck import ShellCheckError, resolve_shellcheck
from scripts.lib.safe_subprocess import signal_process_group

DEFAULT_TIMEOUT_S = 90.0
DUMP_WAIT_S = 10.0
KILL_WAIT_S = 5.0
MAX_DUMP_BYTES = 4 * 1024 * 1024
PIPE_SIZE_FCNTL = 1032  # F_GETPIPE_SZ on Linux
FULL_PIPE_BYTES = 65536
EXIT_TIMEOUT = 124
EXIT_MISSING = 127
MAX_ARGS = 4096


def pipe_capacity() -> int | None:
    """Capacity in bytes of a pipe created now, or ``None`` where it cannot be read."""
    try:
        import fcntl  # noqa: PLC0415 - not available everywhere

        read_end, write_end = os.pipe()
    except ImportError, OSError:
        return None
    try:
        return int(fcntl.fcntl(write_end, PIPE_SIZE_FCNTL))
    except OSError:
        return None
    finally:
        os.close(read_end)
        os.close(write_end)


def timeout_seconds(environ: dict[str, str]) -> float:
    raw = environ.get("ACTIONLINT_TIMEOUT_S", "")
    if not raw:
        return DEFAULT_TIMEOUT_S
    value = float(raw)
    if value <= 0:
        raise ValueError("ACTIONLINT_TIMEOUT_S must be positive")
    return value


def diagnosis(limit: float, capacity: int | None, dump: Path | None = None) -> str:
    lines = [
        f"run_actionlint: actionlint did not finish within {limit:g} s and was terminated; this is a FAILURE, not a pass.",
        "  actionlint writes the script of a `run:` block to shellcheck's stdin pipe before it starts shellcheck,",
        "  so it deadlocks when the script is larger than the pipe (rhysd/actionlint, process.go cmdExecution.run).",
    ]
    if capacity is None:
        lines.append("  The capacity of a new pipe could not be read on this platform.")
    elif capacity < FULL_PIPE_BYTES:
        lines.append(
            f"  A new pipe holds {capacity} bytes here (the default is {FULL_PIPE_BYTES}): this user holds more pipe"
            " pages than fs.pipe-user-pages-soft allows, so the kernel shrank new pipes. This is the cause."
        )
        lines.append(
            "  Find the holders (`ls -l /proc/*/fd | grep -c pipe`), stop the leaking process and run again."
        )
    else:
        lines.append(
            f"  A new pipe holds {capacity} bytes now, so the pressure may have passed: run again. If it repeats,"
            " attach the goroutine dump to the upstream report."
        )
    if dump is not None:
        lines.append(f"  The goroutine dump (SIGQUIT at the deadline) is saved in {dump}")
    else:
        lines.append("  No goroutine dump could be saved.")
    return "\n".join(lines)


def save_dump(text: str) -> Path | None:
    """Write the goroutine dump where a person can find it; ``None`` when it cannot be written."""
    directory = Path(os.environ.get("ACTIONLINT_DUMP_DIR") or tempfile.gettempdir())
    try:
        directory.mkdir(parents=True, exist_ok=True)
        handle, name = tempfile.mkstemp(prefix="actionlint-hang-", suffix=".txt", dir=directory)
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write(text[:MAX_DUMP_BYTES])
        return Path(name)
    except OSError:
        return None


def _to_text(data: str | bytes | None) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", "replace")
    return data


def _drain(process: subprocess.Popen[str], wait_s: float) -> tuple[str, str]:
    try:
        out, err = process.communicate(timeout=wait_s)
        return out or "", err or ""
    except subprocess.TimeoutExpired as exc:
        return _to_text(exc.stdout), _to_text(exc.stderr)


def stop_hung(process: subprocess.Popen[str]) -> str:
    """SIGQUIT for the stack, then the whole process group; returns what stderr held."""
    dump = ""
    with contextlib.suppress(OSError):
        # SIGQUIT to the leader only: the Go runtime prints its stacks; a group-wide SIGQUIT
        # makes every child (shellcheck) dump core, and the coredump handler then holds the
        # pipes the dump is read from.
        process.send_signal(signal.SIGQUIT)
        _out, dump = _drain(process, float(os.environ.get("ACTIONLINT_DUMP_WAIT_S") or DUMP_WAIT_S))
    with contextlib.suppress(OSError, AttributeError):
        signal_process_group(process.pid, signal.SIGKILL)
    with contextlib.suppress(OSError):
        process.kill()
    try:
        _out, remaining_err = process.communicate(timeout=KILL_WAIT_S)
        if remaining_err:
            dump = (dump + remaining_err) if dump else remaining_err
    except OSError, subprocess.SubprocessError:
        pass
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        process.wait(timeout=KILL_WAIT_S)
    return dump


def run_bounded(executable: str, args: list[str], limit: float) -> tuple[int, str, str, bool]:
    """Run to completion or to the deadline: (status, stdout, stderr, timed_out)."""
    process = subprocess.Popen(  # noqa: S603 - resolved executable, arguments from the hook
        [executable, *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    deadline = time.monotonic() + limit
    try:
        out, err = process.communicate(timeout=max(0.0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        return EXIT_TIMEOUT, "", stop_hung(process), True
    return process.returncode, out, err, False


def _caller_arg_error(args: Sequence[str]) -> str | None:
    """Refuse caller arguments that set actionlint's -shellcheck option or exceed MAX_ARGS.

    Go's flag package accepts -shellcheck, --shellcheck, -shellcheck=<value> and
    --shellcheck=<value> (and a value-taking flag such as -ignore can consume a
    preceding ``--``), while leaving distinct flag names (-shellcheckx,
    ---shellcheck=) and file paths (shellcheck.yml, ./-shellcheck) untouched.
    """
    if len(args) > MAX_ARGS:
        return f"too many arguments ({len(args)} > {MAX_ARGS})"
    for arg in args[:MAX_ARGS]:
        if arg in {"-shellcheck", "--shellcheck"} or arg.startswith(
            ("-shellcheck=", "--shellcheck=")
        ):
            return (
                f"{arg!r} is not allowed; the wrapper sets -shellcheck to the pinned "
                "ShellCheck (use SHELLCHECK_BIN to point at a matching binary)"
            )
    return None


def _find_actionlint() -> str | None:
    """Return the configured or PATH actionlint binary, or None when missing."""
    return os.environ.get("ACTIONLINT_BIN") or shutil.which("actionlint")


def main(argv: Sequence[str] | None = None) -> int:
    """Validate the toolchain and run actionlint within the configured deadline."""
    args = list(sys.argv[1:] if argv is None else argv)
    arg_error = _caller_arg_error(args)
    if arg_error is not None:
        print(f"run_actionlint: {arg_error}", file=sys.stderr)
        return 2
    binary = _find_actionlint()
    if not binary:
        print("run_actionlint: actionlint is not on PATH (set ACTIONLINT_BIN)", file=sys.stderr)
        return EXIT_MISSING
    try:
        limit = timeout_seconds(dict(os.environ))
    except ValueError as exc:
        print(f"run_actionlint: {exc}", file=sys.stderr)
        return 2
    try:
        shellcheck = resolve_shellcheck()
    except ShellCheckError as exc:
        print(f"run_actionlint: {exc}", file=sys.stderr)
        return EXIT_MISSING if exc.not_found else 2
    executable = str(Path(binary).resolve(strict=True))
    # A process started as a background job of a non-interactive shell inherits SIGQUIT as
    # ignored, and an ignored signal stays ignored across exec: the hung child would then
    # never print its stacks. The merge train runs that way (2026-10-08). Hand the child the
    # default disposition.
    signal.signal(signal.SIGQUIT, signal.SIG_DFL)
    status, out, err, timed_out = run_bounded(
        executable, [f"-shellcheck={shellcheck}", *args], limit
    )
    if timed_out:
        dump = save_dump(err) if err else None
        print(diagnosis(limit, pipe_capacity(), dump), file=sys.stderr)
        return EXIT_TIMEOUT
    sys.stdout.write(out)
    sys.stderr.write(err)
    return status


if __name__ == "__main__":
    sys.exit(main())
